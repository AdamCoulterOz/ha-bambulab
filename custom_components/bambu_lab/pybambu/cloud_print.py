# SPDX-License-Identifier: MIT
"""Bounded cloud project transfer and exactly one task dispatch.

Protocol reference: Open Bamboo Networking 77de55a8c696c53125ca297bdf3fdf1258772335,
cloud_print.cpp and research/10.05-http-pop.md; Handy 4.4.1 CreatePrintRequestBody.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import stat
import time
import uuid
from pathlib import Path
from urllib.parse import quote, urlsplit

import requests
from cryptography import x509

from .cloud_project_media import CloudProjectMediaError, build_cloud_project_media
from .native_rsa import NativeRsaError, raw_pkcs1_sign
from .signing import CommandSigner

API_HOSTS = {
    "China": "https://api.bambulab.cn",
    "AsiaPacific": "https://api.bambulab.com",
    "Europe": "https://api.bambulab.com",
    "NorthAmerica": "https://api.bambulab.com",
    "Other": "https://api.bambulab.com",
}
MAX_RESPONSE = 1024 * 1024
MAX_FILE = 64 * 1024 * 1024


class CloudPrintError(ValueError):
    """Sanitized transport error; never expose URLs, auth or response payloads."""


def _short_id(value):
    if type(value) is int:
        value = str(value)
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
        raise CloudPrintError("invalid_cloud_response")
    return value


def _upload_url(value):
    if not isinstance(value, str) or len(value) > 8192:
        raise CloudPrintError("invalid_upload_url")
    try:
        url = urlsplit(value)
        host = url.hostname or ""
        if (
            url.scheme != "https"
            or url.username
            or url.password
            or url.port
            or url.fragment
            or not re.fullmatch(
                r"(?:[a-z0-9-]+\.)*(?:amazonaws\.com|aliyuncs\.com)", host
            )
        ):
            raise ValueError
    except ValueError:
        raise CloudPrintError("invalid_upload_url") from None
    return value


def handy_headers(directory: Path, os_version: str):
    """Create/load an opaque stable private app UUID, independent of printer IDs."""
    if not isinstance(os_version, str) or not re.fullmatch(
        r"[A-Za-z0-9 ._-]{1,64}", os_version
    ):
        raise CloudPrintError("invalid_handy_os_version")
    info = directory.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o077
    ):
        raise CloudPrintError("invalid_identity_storage")
    path = directory / "handy-device-id"
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        pass
    else:
        with os.fdopen(fd, "w") as stream:
            stream.write(str(uuid.uuid4()) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    try:
        value = CommandSigner._read_private(path).decode("ascii").strip()
        parsed = uuid.UUID(value)
        if str(parsed) != value or parsed.version != 4:
            raise ValueError
    except OSError, ValueError, UnicodeError:
        raise CloudPrintError("invalid_identity_storage") from None
    return {
        "User-Agent": "Handy/4.4.1",
        "X-BBL-Client-Type": "app",
        "X-BBL-Client-Name": "BambuHandy",
        "X-BBL-Client-Version": "4.4.1",
        "X-BBL-Client-Release-Code": "40401",
        "X-BBL-OS-Type": "android",
        "X-BBL-OS-Version": os_version,
        "X-BBL-Device-Brand": "headless-runtime",
        "X-BBL-Device-Model": "headless-runtime",
        "X-BBL-Language": "en-US",
        "X-BBL-Device-ID": value,
    }


def http_proof(directory: Path, now_ms=None):
    """Validate the pinned leaf/CRL and make a short-lived native RSA proof."""
    signer = CommandSigner(directory)
    if not signer.configured:
        raise CloudPrintError("signing_credentials_invalid")
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    if type(now_ms) is not int or not 10**12 <= now_ms < 10**13:
        raise CloudPrintError("invalid_clock")
    try:
        signature = raw_pkcs1_sign(signer._private_key, str(now_ms).encode("ascii"))
    except NativeRsaError:
        raise CloudPrintError("native_signing_unavailable") from None
    leaf = x509.load_pem_x509_certificates(signer._app_certificate_pem.encode("ascii"))[
        0
    ]
    serial = format(leaf.serial_number, "x")
    issuer = leaf.issuer.rfc4514_string()
    return {
        "X-BBL-App-Certification-Id": f"{issuer}:{serial}",
        "X-BBL-Device-Security-Sign": base64.b64encode(signature).decode("ascii"),
    }


def submit_cloud_print(
    *,
    config,
    directory,
    snapshot,
    plan,
    filename,
    task,
    authority,
    before_dispatch,
    dispatch_guard,
    settle_dispatch,
    session_factory=requests.Session,
):
    """Transfer project and POST a task once. No response or exception triggers retry."""
    region = config.get("region", "Other")
    username, token = config.get("username"), config.get("auth_token")
    if (
        region not in API_HOSTS
        or not isinstance(username, str)
        or not re.fullmatch(r"u_\d{1,20}", username)
        or not isinstance(token, str)
        or not token
    ):
        raise CloudPrintError("cloud_account_required")
    base = API_HOSTS[region]
    headers = handy_headers(directory, config.get("handy_os_version"))
    headers.update(
        {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
    )
    authority.check()
    data = snapshot.read_bytes()
    if (
        not data
        or len(data) > MAX_FILE
        or len(data) != plan.size
        or hashlib.sha256(data).hexdigest() != plan.sha256
    ):
        raise CloudPrintError("snapshot_changed")
    try:
        media = build_cloud_project_media(data, plan.plate, plan.sha256)
    except CloudProjectMediaError:
        raise CloudPrintError("selected_plate_config_invalid") from None
    authority.check()
    md5 = hashlib.md5(data).hexdigest().upper()
    http_proof(directory)  # Validate signing identity before creating any cloud state.
    with session_factory() as session:
        session.trust_env = False
        session.auth = None
        session.cookies.clear()

        def call(method, path, body=None, proof=None):
            authority.check()
            response = None
            try:
                response = session.request(
                    method,
                    base + path,
                    json=body,
                    headers={**headers, **(proof or {})},
                    timeout=(5, min(30, max(0.1, authority.remaining()))),
                    allow_redirects=False,
                    stream=True,
                )
                if not 200 <= response.status_code < 300:
                    raise CloudPrintError("cloud_http_error")
                raw = bytearray()
                for chunk in response.iter_content(16384):
                    authority.check()
                    raw.extend(chunk)
                    if len(raw) > MAX_RESPONSE:
                        raise CloudPrintError("cloud_response_too_large")
                payload = json.loads(raw)
                if (
                    not isinstance(payload, dict)
                    or payload.get("code", 0) not in (0, "0", None)
                    or payload.get("error") not in (None, "", False)
                ):
                    raise CloudPrintError("invalid_cloud_response")
                return payload
            except requests.RequestException, ValueError, OSError:
                raise CloudPrintError("cloud_request_failed") from None
            finally:
                if response is not None:
                    response.close()

        def put(url, content):
            authority.check()
            response = None
            try:
                session.cookies.clear()
                response = session.put(
                    _upload_url(url),
                    data=content,
                    headers={},
                    timeout=(5, min(120, max(0.1, authority.remaining()))),
                    allow_redirects=False,
                    stream=True,
                )
                if not 200 <= response.status_code < 300:
                    raise CloudPrintError("cloud_upload_failed")
            except requests.RequestException, OSError:
                raise CloudPrintError("cloud_upload_failed") from None
            finally:
                if response is not None:
                    response.close()

        authority.mark_upload_started()
        project = call("POST", "/v1/iot-service/api/user/project", {"name": filename})
        project_id, model_id, profile_id, ticket = (
            _short_id(project.get(k))
            for k in ("project_id", "model_id", "profile_id", "upload_ticket")
        )
        if not profile_id.isdigit() or int(profile_id) > 2**53 - 1:
            raise CloudPrintError("invalid_cloud_response")
        put(project.get("upload_url"), media["config3mf"])
        call(
            "PUT",
            "/v1/iot-service/api/user/notification",
            {"upload": {"origin_file_name": filename, "ticket": ticket}},
        )
        for _ in range(20):
            status = call(
                "GET",
                f"/v1/iot-service/api/user/notification?action=upload&ticket={quote(ticket, safe='')}",
            )
            if status.get("message") == "success":
                break
            if status.get("message") != "running":
                raise CloudPrintError("cloud_processing_failed")
            if authority.cancel_event.wait(min(0.5, authority.remaining())):
                authority.check()
        else:
            raise CloudPrintError("cloud_processing_timeout")
        slot = f"{model_id}_{profile_id}_{plan.plate}.3mf"
        result = call(
            "GET", f"/v1/iot-service/api/user/upload?models={quote(slot, safe='')}"
        )
        urls = result.get("urls")
        if (
            not isinstance(urls, list)
            or len(urls) != 1
            or not isinstance(urls[0], dict)
        ):
            raise CloudPrintError("invalid_cloud_response")
        url = _upload_url(urls[0].get("url"))
        put(url, data)
        call(
            "PATCH",
            f"/v1/iot-service/api/user/project/{project_id}",
            {
                "profile_id": profile_id,
                "profile_print_3mf": [
                    {"md5": md5, "plate_idx": plan.plate, "url": url}
                ],
            },
        )
        final = before_dispatch()
        payload = {
            **task,
            "modelId": model_id,
            "profileId": int(profile_id),
            "plateIndex": plan.plate,
            "mode": "cloud_file",
        }
        started = False
        try:
            with dispatch_guard(final) as proof:
                started = True
            result = call("POST", "/v1/user-service/my/task", payload, proof)
        finally:
            if started:
                settle_dispatch()
        return {
            "project_id": project_id,
            "task_id": _short_id(result.get("id")),
            "dispatch": "unconfirmed",
            "cover_source": "selected_plate_config",
            "cover_processing": "unconfirmed",
        }
