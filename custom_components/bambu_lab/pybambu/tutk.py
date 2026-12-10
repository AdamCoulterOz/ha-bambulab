# SPDX-License-Identifier: MIT
"""Isolated, explicit Handy TUTK reads; no printing or command replay.

Protocol facts: Handy 4.4.1 APK SHA256 88548d4d993741e95727d1675e8d997bb92586f732f1ef72ada0281921f76506,
IotLiveviewApi and FetchTTCodeRequest; Open Bamboo Networking 77de55a8c696c53125ca297bdf3fdf1258772335.
"""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import os
import re
import stat
import threading
import time
from pathlib import Path

import requests

from .cloud_print import API_HOSTS, handy_headers, http_proof


class RemoteMediaError(ValueError):
    """Sanitized remote read failure."""


def _fail():
    raise RemoteMediaError("Remote camera or file operation failed")


def _bounded_json(response, limit, check=lambda: None):
    if response.status_code != 200:
        _fail()
    chunks, size = [], 0
    # read1 returns currently available bytes rather than waiting for a full
    # buffer, so a slow stream cannot avoid deadline/cancellation checks.
    raw = getattr(response, "raw", None)
    chunks_iter = (
        iter(lambda: raw.read1(65536), b"")
        if raw is not None and hasattr(raw, "read1")
        else response.iter_content(1)
    )
    for chunk in chunks_iter:
        check()
        size += len(chunk)
        if size > limit:
            _fail()
        chunks.append(chunk)
    check()
    try:
        result = json.loads(b"".join(chunks))
    except ValueError, UnicodeError:
        _fail()
    if not isinstance(result, dict):
        _fail()
    return result


def _text(value, max_length=256):
    return (
        isinstance(value, str)
        and 0 < len(value) <= max_length
        and not re.search(r"[\x00-\x20\x7f]", value)
    )


def _response(operation, result, job=None):
    if not isinstance(result, dict) or result.get("kind") != operation["operation"]:
        _fail()
    kind = operation["operation"]
    if kind == "upload":
        receipt = result.get("receipt")
        path = result.get("actual_path")
        if (
            not job
            or not isinstance(receipt, dict)
            or receipt.get("status") not in ("verified", "uploaded_unverified")
            or receipt.get("operation") != "upload"
            or receipt.get("retryable") is not False
            or receipt.get("path") != job["remote_name"]
            or any(receipt.get(k) != job[k] for k in ("md5", "sha256", "size"))
            or path is not None
            and (
                not isinstance(path, str)
                or not path.startswith("/")
                or path.rsplit("/", 1)[-1] != job["remote_name"]
            )
            or receipt.get("status") == "verified"
            and path is None
        ):
            _fail()
        safe = {
            "status": receipt["status"],
            "operation": "upload",
            "path": job["remote_name"],
            "retryable": False,
            "historyRotationAllowed": operation["storage"] == "emmc",
            **(
                {"historyEffectsUncertain": True}
                if operation["storage"] == "emmc"
                else {}
            ),
            **{k: job[k] for k in ("sha256", "md5", "size")},
        }
        if receipt["status"] == "uploaded_unverified":
            safe["reason"] = "readback_unavailable"
        return {"kind": "upload", "receipt": safe, "actual_path": path}
    if kind == "delete":
        receipt = result.get("receipt")
        if (
            not isinstance(receipt, dict)
            or receipt.get("status") not in ("acknowledged", "rejected")
            or receipt.get("operation") != "delete"
            or receipt.get("path") != operation["path"]
            or receipt.get("retryable") is not False
        ):
            _fail()
        return {
            "kind": "delete",
            "receipt": {
                "status": receipt["status"],
                "operation": "delete",
                "path": operation["path"],
                "retryable": False,
            },
        }
    if kind == "list":
        rows = result.get("files")
        if not isinstance(rows, list) or len(rows) > 4096:
            _fail()
        files = []
        for row in rows:
            if not isinstance(row, dict) or row.get("type") != operation["kind"]:
                _fail()
            entry = {"type": operation["kind"]}
            for key in ("name", "path", "date"):
                value = row.get(key)
                if value is not None:
                    if (
                        not isinstance(value, str)
                        or len(value) > 4096
                        or re.search(r"[\x00-\x1f\x7f]", value)
                    ):
                        _fail()
                    entry[key] = value
            for key in ("size", "time"):
                value = row.get(key)
                if value is not None:
                    if type(value) is not int or value < 0:
                        _fail()
                    entry[key] = value
            if not entry.get("name") and not entry.get("path"):
                _fail()
            files.append(entry)
        return {"kind": "list", "files": files}
    data = result.get("bytes")
    if not isinstance(data, bytes):
        _fail()
    if kind == "camera":
        if (
            not 4 <= len(data) <= 4 * 1024 * 1024
            or not data.startswith(b"\xff\xd8")
            or not data.endswith(b"\xff\xd9")
        ):
            _fail()
        return {"kind": "camera", "bytes": data}
    digest = result.get("md5")
    if (
        len(data) > 16 * 1024 * 1024
        or result.get("size") != len(data)
        or not isinstance(digest, str)
        or not re.fullmatch(r"[a-f0-9]{32}", digest)
        or hashlib.md5(data).hexdigest() != digest
    ):
        _fail()
    return {"kind": "download", "bytes": data, "size": len(data), "md5": digest}


def _validate_operation(operation):
    if not isinstance(operation, dict):
        _fail()
    kind = operation.get("operation")
    if kind == "camera" and set(operation) == {"operation"}:
        return
    if (
        kind == "list"
        and set(operation) == {"operation", "kind", "storage"}
        and operation["kind"] in ("model", "video", "timelapse")
        and operation["storage"]
        in ("", "internal", "external", "emmc", "udisk", "sdcard", "usb")
    ):
        return
    if kind == "upload" and set(operation) in (
        {"operation", "bytes", "name", "storage", "allow_history_rotation"},
        {
            "operation",
            "bytes",
            "name",
            "storage",
            "allow_history_rotation",
            "external_capability_verified",
        },
    ):
        if isinstance(operation.get("bytes"), bytes):
            return
    if kind == "delete":
        from .tutk_direct.control import request

        try:
            request(operation)
        except ValueError, TypeError, KeyError:
            _fail()
        return
    if kind == "download" and set(operation) == {"operation", "path"}:
        path = operation["path"]
        if (
            isinstance(path, str)
            and 1 <= len(path) <= 4096
            and path.startswith("/")
            and not re.search(r"[\x00-\x1f\x7f]", path)
            and ".." not in path.split("/")
        ):
            return
    _fail()


def _bounded_call(function, check, *, settle_on_abort=False):
    """A stalled socket cannot extend the operation deadline or publish later steps."""
    finished = threading.Event()
    result = []

    def run():
        try:
            result.append((True, function()))
        except BaseException as error:
            result.append((False, error))
        finally:
            finished.set()

    threading.Thread(target=run, daemon=True).start()
    while not finished.wait(0.1):
        try:
            check()
        except BaseException:
            if settle_on_abort:
                finished.wait()
            raise
    check()
    if not result[0][0]:
        raise result[0][1]
    return result[0][1]


def run_remote(
    *,
    serial,
    cloud,
    directory,
    os_version,
    lock_file,
    operation,
    cancelled,
    current,
    execute=None,
    session_factory=requests.Session,
):
    """Mint once and perform one direct read while holding the shared lock."""
    from .tutk_direct.mutations import MutationFailure, MutationHandoff, prepare_upload

    try:
        _validate_operation(operation)
    except Exception:
        if isinstance(operation, dict) and operation.get("operation") in (
            "upload",
            "delete",
        ):
            raise MutationFailure(
                {
                    "status": "not_sent",
                    "operation": operation["operation"],
                    "path": str(operation.get("path", operation.get("name", ""))),
                    "retryable": False,
                }
            ) from None
        raise
    job = None
    if operation["operation"] == "upload":
        try:
            job = prepare_upload(
                operation["bytes"],
                operation["name"],
                operation["storage"],
                operation["allow_history_rotation"],
                external_capability_verified=operation.get(
                    "external_capability_verified", False
                ),
            )
        except ValueError, TypeError:
            raise MutationFailure(
                {
                    "status": "not_sent",
                    "operation": "upload",
                    "path": str(operation.get("name", "")),
                    "retryable": False,
                }
            ) from None
    mutation = (
        MutationHandoff("delete", operation["path"])
        if operation["operation"] == "delete"
        else MutationHandoff(
            "upload",
            job["remote_name"],
            {
                **{k: job[k] for k in ("sha256", "md5", "size")},
                "historyRotationAllowed": operation["storage"] == "emmc",
            },
        )
        if job
        else None
    )
    direct_operation = (
        {"operation": "upload", "job": job, "storage": operation["storage"]}
        if job
        else operation
    )
    deadline = time.monotonic() + 90

    def check():
        if cancelled.is_set() or time.monotonic() >= deadline or not current():
            _fail()

    fd = None
    try:
        if (
            not _text(serial, 128)
            or not re.fullmatch(r"[A-Za-z0-9_-]+", serial)
            or cloud._region not in API_HOSTS
            or not re.fullmatch(r"u_\d{1,20}", cloud.username or "")
            or not cloud.auth_token
        ):
            _fail()
        if not isinstance(lock_file, str) or not os.path.isabs(lock_file):
            _fail()
        initial = os.lstat(lock_file)
        if (
            not stat.S_ISREG(initial.st_mode)
            or initial.st_nlink != 1
            or initial.st_mode & 0o007
        ):
            _fail()
        fd = os.open(lock_file, os.O_RDWR | os.O_NOFOLLOW)
        opened = os.fstat(fd)
        if (opened.st_dev, opened.st_ino) != (initial.st_dev, initial.st_ino):
            _fail()
        while True:
            check()
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                cancelled.wait(0.1)

        def check_lock():
            check()
            current_file = os.lstat(lock_file)
            if (
                (current_file.st_dev, current_file.st_ino)
                != (opened.st_dev, opened.st_ino)
                or not stat.S_ISREG(current_file.st_mode)
                or current_file.st_nlink != 1
                or current_file.st_mode & 0o007
            ):
                _fail()

        check_lock()
        username, token, region = cloud.username, cloud.auth_token, cloud._region
        devices = _bounded_call(cloud.get_device_list, check_lock)
        check_lock()
        if (
            not isinstance(devices, list)
            or sum(isinstance(d, dict) and d.get("dev_id") == serial for d in devices)
            != 1
        ):
            _fail()

        def authority():
            check_lock()
            if (cloud.username, cloud.auth_token, cloud._region) != (
                username,
                token,
                region,
            ):
                _fail()

        if mutation is not None:
            mutation.authority = authority
        headers = handy_headers(Path(directory), os_version)
        proof = http_proof(Path(directory))
        authority()
        with session_factory() as session:
            session.trust_env = False
            session.cookies.clear()

            def mint():
                authority()
                with session.post(
                    API_HOSTS[region] + "/v1/iot-service/api/user/ttcode",
                    json={"dev_id": serial, "protocols": ["tutk"]},
                    headers={
                        **headers,
                        **proof,
                        "Authorization": f"Bearer {token}",
                        "Content-Type": "application/json",
                        "Accept-Encoding": "identity",
                    },
                    timeout=(5, 15),
                    allow_redirects=False,
                    stream=True,
                ) as response:
                    return _bounded_json(response, 64 * 1024, authority)

            minted = _bounded_call(mint, authority, settle_on_abort=True)
        uid = minted.get("ttcode", minted.get("uid"))
        authkey, passwd, region_key = (
            minted.get("authkey"),
            minted.get("passwd"),
            minted.get("region"),
        )
        if (
            minted.get("code") is not None
            or minted.get("error") not in (None, "")
            or minted.get("type", "tutk") not in ("tutk", "")
            or not all(_text(v) for v in (uid, authkey, passwd, region_key))
        ):
            _fail()
        authority()
        if execute is None:
            from .tutk_direct import async_run_direct

            execute = async_run_direct
        session_info = {
            "uid": uid,
            "authkey": authkey,
            "passwd": passwd,
            "region": region_key,
            "device": serial,
        }
        # The direct task owns socket cleanup and must settle before releasing flock.
        guard_done = threading.Event()

        def guard():
            while not guard_done.wait(0.2):
                try:
                    authority()
                except Exception:
                    cancelled.set()
                    return

        guard_thread = threading.Thread(target=guard, daemon=True)
        guard_thread.start()
        try:
            result = asyncio.run(
                execute(
                    session_info,
                    direct_operation,
                    cancelled=cancelled,
                    deadline=deadline,
                    **({"mutation": mutation} if mutation else {}),
                )
            )
        finally:
            guard_done.set()
            guard_thread.join()
        authority()
        return _response(operation, result, job)
    except MutationFailure:
        raise
    except Exception:
        if mutation is not None:
            raise mutation.failure() from None
        raise RemoteMediaError("Remote camera or file operation failed") from None
    finally:
        if fd is not None:
            os.close(fd)


def run_remote_archive(*, path, member=None, **options):
    """Inspect one immutable, checksum-verified direct download locally."""
    result = run_remote(operation={"operation": "download", "path": path}, **options)
    if result.get("kind") != "download":
        _fail()
    from .tutk_direct.archive import inspect_remote_archive

    return inspect_remote_archive(result["bytes"], member)
