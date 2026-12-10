# SPDX-License-Identifier: MIT
"""Checked, bounded project storage transfer; never starts a print."""

from __future__ import annotations

import hashlib
import io
import os
import socket
import ssl
import stat
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from .media_sources import (
    MAGIC_CTRL,
    RemoteMediaError,
    Tcp6000MediaSource,
    _strict_storage_context,
    _wrap_ctrl_json,
)

_MAX_FILE = 64 * 1024 * 1024
_MAX_CHUNK = 255 * 1024


@dataclass(frozen=True)
class VerifiedProjectReceipt:
    url: str
    name: str
    storage: str
    size: int
    sha256: str
    md5: str


class ProjectTransferError(Exception):
    """Sanitized error; remote data and credentials are deliberately excluded."""

    def __init__(self, stage: str, reason: str, upload_may_exist: bool = False):
        self.stage, self.reason, self.upload_may_exist = stage, reason, upload_may_exist
        super().__init__(f"Project transfer failed ({stage}: {reason})")


class _Transfer(Tcp6000MediaSource):
    def __init__(self, client, timeout, cancelled):
        super().__init__(client, connect_timeout=min(10, timeout), command_timeout=10)
        self.deadline = time.monotonic() + timeout
        self.cancelled = cancelled
        self.stage = "local"
        self.upload_may_exist = False

    def fail(self, reason):
        return ProjectTransferError(self.stage, reason, self.upload_may_exist)

    def remaining(self):
        if self.cancelled and self.cancelled():
            raise self.fail("cancelled")
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise self.fail("timeout")
        return left

    def _connect(self):
        if self._ssl is not None:
            return
        self.stage = "tls"
        if (
            self._client._disable_ssl_verify
            or not self._client.ftp_enabled
            or not self._client._access_code
            or not self._client._serial
        ):
            raise self.fail("invalid-options")
        # Build a distinct context from the configured trust anchors; never modify
        # the cached legacy context shared by MQTT, FTPS and read-only media.
        context = _strict_storage_context(self._client)
        raw = socket.create_connection(
            (self._client._device.info.ip_address, 6000),
            timeout=min(10, self.remaining()),
        )
        try:
            self._ssl = context.wrap_socket(raw, server_hostname=self._client._serial)
            self._ssl.settimeout(min(10, self.remaining()))
            self.stage = "login"
            self._handshake()
        except BaseException:
            raw.close()
            if self._ssl is not None:
                self._ssl.close()
                self._ssl = None
            raise

    def _read_frame(self, timeout=None):
        return super()._read_frame(
            min(self.remaining(), timeout if timeout is not None else 10)
        )

    def _send_frame(self, magic, payload):
        self.remaining()
        if len(payload) > 1024 * 1024:
            raise self.fail("bounds")
        if self._ssl is not None:
            self._ssl.settimeout(min(10, self.remaining()))
        return super()._send_frame(magic, payload)

    def request(self, command, body):
        seq = self._send_ctrl_request(command, body)
        reply, binary = self._read_matching_reply(command, seq, self.remaining())
        if binary or type(reply.get("result")) is not int:
            raise self.fail("protocol")
        return reply

    def send_chunk(self, seq, body, data):
        message = _wrap_ctrl_json({"cmdtype": 5, "sequence": seq, "req": body})
        if len(message) > 65536:
            raise self.fail("bounds")
        self._send_frame(MAGIC_CTRL, message + b"\n\n" + data)


def _progress_remaining(session, deadline):
    idle = deadline - time.monotonic()
    if idle <= 0:
        raise session.fail("timeout")
    return min(session.remaining(), idle)


def upload_verified_project(
    client, snapshot_path, *, expected_sha256: str, timeout=120.0, cancelled=None
):
    """Upload a previously checked immutable 3MF; return only after full readback.

    The caller owns file/model/plate and print-safety validation. No automatic
    fallback, retry, resume, delete or printer command occurs here.
    """
    if (
        not isinstance(expected_sha256, str)
        or len(expected_sha256) != 64
        or any(ch not in "0123456789abcdef" for ch in expected_sha256)
    ):
        raise ProjectTransferError("local", "invalid-options")
    if (
        not isinstance(timeout, (int, float))
        or isinstance(timeout, bool)
        or not 0 < timeout <= 240
    ):
        raise ProjectTransferError("local", "invalid-options")
    session = _Transfer(client, timeout, cancelled)
    path = Path(snapshot_path)
    name = f"checked-{uuid.uuid4()}.gcode.3mf"
    try:
        if not path.name.lower().endswith(".3mf"):
            raise session.fail("invalid-options")
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "rb") as stream:
            file_stat = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(file_stat.st_mode)
                or file_stat.st_size <= 0
                or file_stat.st_size > _MAX_FILE
            ):
                raise session.fail("bounds")
            size = file_stat.st_size
            data = bytearray()
            while len(data) < size:
                session.remaining()
                part = stream.read(min(256 * 1024, size - len(data)))
                if not part:
                    raise session.fail("snapshot_mismatch")
                data.extend(part)
            if os.fstat(stream.fileno()).st_size != size:
                raise session.fail("snapshot_mismatch")
            snapshot = bytes(data)
            del data
            sha = hashlib.sha256(snapshot).hexdigest()
            if sha != expected_sha256:
                raise session.fail("snapshot_mismatch")
            md5 = hashlib.md5(snapshot).hexdigest()
            stream = io.BytesIO(snapshot)
            session._connect()
            session.stage = "capability"
            ability = session.request(7, {"peer": "studio", "api_version": 2})
            info = ability.get("reply")
            if (
                type(ability.get("result")) is not int
                or ability["result"] != 0
                or not isinstance(info, dict)
                or not isinstance(info.get("storage"), list)
                or "emmc" not in info["storage"]
                or (
                    not isinstance(info.get("upload_storage"), list)
                    or "emmc" not in info["upload_storage"]
                )
                or info.get("allow_internal_model_download") is not True
            ):
                raise session.fail("unsupported")
            session.stage = "list"
            for storage in ("internal", "emmc", "external"):
                reply = session.request(
                    1,
                    {
                        "type": "model",
                        "api_version": 2,
                        "notify": "DETAIL",
                        "storage": storage,
                    },
                )
                if type(reply.get("result")) is not int:
                    raise session.fail("protocol")
                if storage == "external" and reply["result"] == 17:
                    continue
                rows = (
                    reply.get("reply", {}).get("file_lists")
                    if isinstance(reply.get("reply"), dict)
                    else None
                )
                if (
                    reply["result"] != 0
                    or not isinstance(rows, list)
                    or len(rows) > 10000
                ):
                    raise session.fail("protocol")
                for row in rows:
                    values = [
                        row.get(k)
                        for k in ("name", "path", "file", "filename")
                        if isinstance(row, dict) and isinstance(row.get(k), str)
                    ]
                    if not values:
                        raise session.fail("protocol")
                    if any(
                        v.replace("\\", "/").split("/")[-1].lower() == name.lower()
                        for v in values
                    ):
                        raise session.fail("collision")
            session.stage = "upload"
            session.upload_may_exist = True
            seq = session._send_ctrl_request(
                5, {"type": "model", "storage": "emmc", "path": name, "total": size}
            )
            initial, binary = session._read_matching_reply(5, seq, session.remaining())
            data = initial.get("reply")
            if (
                binary
                or type(initial.get("result")) is not int
                or initial["result"] != 1
                or not isinstance(data, dict)
                or type(data.get("chunk_size")) is not int
                or not 1 <= data["chunk_size"] <= 255
                or type(data.get("offset")) is not int
                or data["offset"] != 0
            ):
                raise session.fail("protocol")
            chunk_size = data["chunk_size"] * 1024
            terminal = []
            finished_writes = threading.Event()
            upload_progress = [time.monotonic()]

            def drain():
                try:
                    for _ in range(((size + chunk_size - 1) // chunk_size) * 2 + 128):
                        msg, extra = session._read_matching_reply(
                            5,
                            seq,
                            _progress_remaining(session, upload_progress[0] + 10.0),
                        )
                        _progress_remaining(session, upload_progress[0] + 10.0)
                        if extra:
                            raise session.fail("protocol")
                        if type(msg.get("result")) is not int:
                            raise session.fail("protocol")
                        if msg["result"] == 1:
                            continue
                        if msg.get("result") != 0 or not finished_writes.is_set():
                            raise session.fail("protocol")
                        terminal.append(msg)
                        return
                    raise session.fail("bounds")
                except BaseException as exc:
                    terminal.append(exc)

            reader = threading.Thread(target=drain, daemon=True)
            reader.start()
            stream.seek(0)
            sent = 0
            m2, s2 = hashlib.md5(), hashlib.sha256()
            try:
                for fragment in range((size + chunk_size - 1) // chunk_size):
                    session.remaining()
                    if terminal and isinstance(terminal[0], BaseException):
                        raise terminal[0]
                    chunk = stream.read(min(chunk_size, size - sent))
                    if not chunk:
                        raise session.fail("local-changed")
                    m2.update(chunk)
                    s2.update(chunk)
                    request = {"frag_id": fragment, "offset": sent, "size": len(chunk)}
                    if sent + len(chunk) == size:
                        if m2.hexdigest() != md5 or s2.hexdigest() != sha:
                            raise session.fail("local-changed")
                        request["file_md5"] = md5
                        finished_writes.set()
                    session.send_chunk(seq, request, chunk)
                    sent += len(chunk)
                    upload_progress[0] = time.monotonic()
                reader.join(session.remaining())
                if reader.is_alive():
                    raise session.fail("timeout")
                if not terminal or isinstance(terminal[0], BaseException):
                    raise terminal[0] if terminal else session.fail("protocol")
            finally:
                if reader.is_alive():
                    session.close()
                    reader.join(1)
            echo = terminal[0].get("reply", {})
            if (
                not isinstance(echo, dict)
                or (
                    "total" in echo
                    and (type(echo["total"]) is not int or echo["total"] != size)
                )
                or ("file_md5" in echo and echo["file_md5"] != md5)
            ):
                raise session.fail("integrity")
            session.stage = "readback"
            seq = session._send_ctrl_request(
                4, {"path": f"/userdata/model/history/{name}", "offset": 0}
            )
            m3, s3 = hashlib.md5(), hashlib.sha256()
            offset = fragment = empty = 0
            read_progress_deadline = time.monotonic() + 10.0
            while True:
                msg, chunk = session._read_matching_reply(
                    4, seq, _progress_remaining(session, read_progress_deadline)
                )
                _progress_remaining(session, read_progress_deadline)
                meta = msg.get("reply", {})
                if (
                    not isinstance(meta, dict)
                    or type(msg.get("result")) is not int
                    or msg["result"] not in (0, 1)
                    or "mem_dl_param_size" in meta
                ):
                    raise session.fail("protocol")
                if any(
                    k in meta and type(meta[k]) is not int
                    for k in ("offset", "size", "total", "frag_id")
                ):
                    raise session.fail("protocol")
                if (
                    ("offset" in meta and meta["offset"] != offset)
                    or ("size" in meta and meta["size"] != len(chunk))
                    or ("total" in meta and meta["total"] != size)
                    or ("frag_id" in meta and meta["frag_id"] != fragment)
                    or ("file_md5" in meta and meta["file_md5"] != md5)
                    or offset + len(chunk) > size
                ):
                    raise session.fail("integrity")
                m3.update(chunk)
                s3.update(chunk)
                offset += len(chunk)
                if chunk:
                    fragment += 1
                    empty = 0
                    read_progress_deadline = time.monotonic() + 10.0
                elif msg["result"] == 1:
                    empty += 1
                    if empty > 16:
                        raise session.fail("bounds")
                if msg["result"] == 0:
                    if offset != size or m3.hexdigest() != md5 or s3.hexdigest() != sha:
                        raise session.fail("integrity")
                    return VerifiedProjectReceipt(
                        f"brtc://emmc/{name}", name, "emmc", size, sha, md5
                    )
    except ProjectTransferError:
        raise
    except TimeoutError:
        raise session.fail("timeout") from None
    except ssl.SSLError, ssl.CertificateError:
        raise session.fail("tls") from None
    except OSError, RemoteMediaError, ValueError, TypeError:
        raise session.fail("protocol") from None
    finally:
        session.close()
