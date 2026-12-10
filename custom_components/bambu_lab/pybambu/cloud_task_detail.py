# SPDX-License-Identifier: MIT
"""Resolve one account-owned task with an exact printer identity.

Protocol: Handy 4.4.1 defpackage.sfn#getPrintTaskInfo and
common.device.data.api.DeviceTaskDetailApi#getProfileInfo.
"""

import asyncio
import io
import ipaddress
import json
import re
import ssl
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import certifi
import requests
import urllib3
from PIL import Image

from .const import BambuUrl
from .tutk_direct import dns
from .utils import get_Url


class TaskDetailError(ValueError):
    """Sanitized error without response contents or URLs."""


@dataclass(frozen=True)
class OwnedTask:
    task_id: int
    model_id: str | int | None
    profile_id: int | None
    plate: int | None
    _cover: str | None = field(repr=False, default=None)


def fetch_owned_task(cloud, serial, task_id, *, get=None):
    if (
        type(task_id) is not int
        or not 0 < task_id < 2**63
        or not isinstance(serial, str)
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", serial)
    ):
        raise TaskDetailError("invalid task selection")
    if not cloud._auth_token:
        raise TaskDetailError("account login required")
    base = get_Url(BambuUrl.TASKS, cloud._region).removesuffix("/tasks")
    response = None
    session = None
    try:
        if get is None:
            session = requests.Session()
            session.trust_env = False
            get = session.get
        response = get(
            base + "/task/" + str(task_id),
            headers=cloud._get_headers_with_auth_token(),
            timeout=(5, 10),
            allow_redirects=False,
            stream=True,
        )
        if not 200 <= response.status_code < 300:
            raise TaskDetailError("task unavailable")
        raw = bytearray()
        for chunk in response.iter_content(8192):
            raw.extend(chunk)
            if len(raw) > 1024 * 1024:
                raise TaskDetailError("invalid task response")
        data = json.loads(raw)
        if (
            not isinstance(data, dict)
            or data.get("id") != task_id
            or data.get("deviceId") != serial
        ):
            raise TaskDetailError("task unavailable")
        model = data.get("modelId")
        profile = data.get("profileId")
        plate = data.get("plateIndex")
        cover = data.get("cover")
        if model is not None and (
            isinstance(model, bool)
            or not isinstance(model, (str, int))
            or len(str(model)) > 128
        ):
            raise TaskDetailError("invalid task response")
        if profile is not None and (
            type(profile) is not int or not 0 < profile < 2**63
        ):
            raise TaskDetailError("invalid task response")
        if plate is not None and (type(plate) is not int or not 1 <= plate <= 100):
            raise TaskDetailError("invalid task response")
        if cover is not None and (not isinstance(cover, str) or len(cover) > 8192):
            raise TaskDetailError("invalid task response")
        return OwnedTask(task_id, model, profile, plate, cover)
    except Exception:
        raise TaskDetailError("task unavailable") from None
    finally:
        if response is not None:
            response.close()
        if session is not None:
            session.close()


def _profile_thumbnail_url(cloud, task, *, get=None):
    """Resolve the exact selected plate from the owned task's profile."""
    if task.profile_id is None or task.model_id is None or task.plate is None:
        raise TaskDetailError("thumbnail unavailable")
    base = get_Url(BambuUrl.TASKS, cloud._region).split("/user-service/", 1)[0]
    response = None
    session = None
    try:
        if get is None:
            session = requests.Session()
            session.trust_env = False
            get = session.get
        response = get(
            base + "/iot-service/api/user/profile/" + str(task.profile_id),
            params={"model_id": str(task.model_id)},
            headers=cloud._get_headers_with_auth_token(),
            timeout=(5, 10),
            allow_redirects=False,
            stream=True,
        )
        if response.status_code != 200:
            raise TaskDetailError("thumbnail unavailable")
        raw = bytearray()
        for chunk in response.iter_content(8192):
            raw.extend(chunk)
            if len(raw) > 2 * 1024 * 1024:
                raise TaskDetailError("thumbnail unavailable")
        data = json.loads(raw)
        if (
            not isinstance(data, dict)
            or str(data.get("profile_id")) != str(task.profile_id)
            or str(data.get("model_id")) != str(task.model_id)
        ):
            raise TaskDetailError("thumbnail unavailable")
        plates = data.get("context", {}).get("plates")
        if not isinstance(plates, list) or len(plates) > 100:
            raise TaskDetailError("thumbnail unavailable")
        matches = [
            p
            for p in plates
            if isinstance(p, dict)
            and type(p.get("index")) is int
            and p["index"] == task.plate
        ]
        if len(matches) != 1 or not isinstance(matches[0].get("thumbnail"), dict):
            raise TaskDetailError("thumbnail unavailable")
        url = matches[0]["thumbnail"].get("url")
        if not isinstance(url, str) or not 1 <= len(url) <= 8192:
            raise TaskDetailError("thumbnail unavailable")
        return url
    except Exception:
        raise TaskDetailError("thumbnail unavailable") from None
    finally:
        if response is not None:
            response.close()
        if session is not None:
            session.close()


def fetch_owned_thumbnail(cloud, serial, task_id):
    """Fetch an owned task image, pinning a public DNS result through TLS.

    Signed URLs remain internal and redirects/proxies are never followed.
    """
    token = cloud._auth_token
    task = fetch_owned_task(cloud, serial, task_id)
    try:
        if cloud._auth_token != token:
            raise TaskDetailError("thumbnail unavailable")
        cover = task._cover or _profile_thumbnail_url(cloud, task)
        if cloud._auth_token != token:
            raise TaskDetailError("thumbnail unavailable")
        url = urlsplit(cover)
        host = url.hostname or ""
        if (
            url.scheme != "https"
            or url.username
            or url.password
            or url.port
            or url.fragment
            or not re.fullmatch(
                r"(?:[a-z0-9-]+\.)+(?:bambulab\.(?:com|cn)|amazonaws\.com|aliyuncs\.com)",
                host,
            )
        ):
            raise TaskDetailError("thumbnail unavailable")
        addresses = asyncio.run(
            dns.resolve(
                host, 443, cancelled=lambda: False, deadline=time.monotonic() + 4
            )
        )
        ips = {address for address, _port in addresses}
        if not ips or any(
            not ipaddress.ip_address(ip).is_global
            or ipaddress.ip_address(ip).is_multicast
            or ipaddress.ip_address(ip).is_reserved
            for ip in ips
        ):
            raise TaskDetailError("thumbnail unavailable")
        ip = sorted(ips)[0]
        pool = urllib3.HTTPSConnectionPool(
            ip,
            port=443,
            server_hostname=host,
            assert_hostname=host,
            cert_reqs=ssl.CERT_REQUIRED,
            ca_certs=certifi.where(),
            timeout=urllib3.Timeout(connect=5, read=10),
            retries=False,
        )
        try:
            response = (
                pool.request(
                    "GET",
                    url.path or "/",
                    fields=None,
                    headers={"Host": host},
                    redirect=False,
                    preload_content=False,
                    retries=False,
                )
                if not url.query
                else pool.request(
                    "GET",
                    (url.path or "/") + "?" + url.query,
                    headers={"Host": host},
                    redirect=False,
                    preload_content=False,
                    retries=False,
                )
            )
            try:
                if response.status != 200:
                    raise TaskDetailError("thumbnail unavailable")
                data = bytearray()
                while chunk := response.read(65536):
                    data.extend(chunk)
                    if len(data) > 4 * 1024 * 1024:
                        raise TaskDetailError("thumbnail unavailable")
            finally:
                response.close()
        finally:
            pool.close()
        with Image.open(io.BytesIO(data)) as image:
            if (
                image.format not in ("PNG", "JPEG", "WEBP")
                or image.width * image.height > 16000000
            ):
                raise TaskDetailError("thumbnail unavailable")
            fmt = image.format
            image.verify()
        return {
            "bytes": bytes(data),
            "content_type": {
                "PNG": "image/png",
                "JPEG": "image/jpeg",
                "WEBP": "image/webp",
            }[fmt],
        }
    except Exception:
        raise TaskDetailError("thumbnail unavailable") from None
