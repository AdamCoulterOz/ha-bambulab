# SPDX-License-Identifier: MIT
"""Allowlisted PrinterFileSystem requests and bounded correlated replies.

Reference: Open Bamboo Networking 77de55a8, tools/bambu6000_client.py and
src/camera/tutk/TutkSession.cpp IOCtrl 0x3001.
"""

import hashlib
import json
import re

from .mutations import delete_request


class ControlError(ValueError):
    """Unexpected, malformed, or unsafe control reply."""


def request(operation, sequence=1):
    if (
        not isinstance(operation, dict)
        or type(sequence) is not int
        or not 0 <= sequence <= 0xFFFFFFFF
    ):
        raise ControlError("invalid operation")
    kind = operation.get("operation")
    if (
        kind == "list"
        and set(operation) == {"operation", "kind", "storage"}
        and operation["kind"] in ("model", "video", "timelapse")
        and operation["storage"]
        in ("", "internal", "external", "emmc", "udisk", "sdcard", "usb")
    ):
        req = {"type": operation["kind"], "api_version": 2, "notify": "DETAIL"}
        if operation["storage"]:
            req["storage"] = operation["storage"]
        command = 1
    elif kind == "delete" and set(operation) in (
        {"operation", "path", "confirm", "kind", "storage"},
        {"operation", "path", "confirm", "kind", "storage", "expected_size"},
    ):
        delete_request(operation["path"], operation["confirm"], 2)
        if "expected_size" in operation and (
            type(operation["expected_size"]) is not int
            or operation["expected_size"] < 0
        ):
            raise ControlError("invalid expected size")
        return request(
            {
                "operation": "list",
                "kind": operation["kind"],
                "storage": operation["storage"],
            },
            1,
        )
    elif kind == "download" and set(operation) == {"operation", "path"}:
        path = operation["path"]
        if (
            not isinstance(path, str)
            or not path.startswith("/")
            or len(path) > 4096
            or re.search(r"[\x00-\x1f\x7f]", path)
            or ".." in path.split("/")
        ):
            raise ControlError("invalid path")
        req = {"path": path, "offset": 0}
        command = 4
    else:
        raise ControlError("unsupported operation")
    data = json.dumps(
        {"cmdtype": command, "sequence": sequence, "req": req}, separators=(",", ":")
    ).encode()
    if len(data) > 1200:
        raise ControlError("control request too large")
    return data


class Reply:
    """One operation; continuation replies accumulate without re-sending it."""

    def __init__(self, operation, sequence=1):
        request(operation, sequence)
        self.sequence = sequence
        self.operation = operation
        self.done = False
        self.data = bytearray()
        self.files = []
        self.total = None
        self.md5 = None

    def consume(self, frame):
        if (
            self.done
            or not isinstance(frame, bytes)
            or not 1 <= len(frame) <= 16 * 1024 * 1024 + 65536
        ):
            raise ControlError("invalid reply frame")
        head, separator, body = frame.partition(b"\n\n")
        if len(head) > 65536:
            raise ControlError("reply metadata too large")

        def unique(pairs):
            result = {}
            for k, v in pairs:
                if k in result:
                    raise ControlError("duplicate JSON key")
                result[k] = v
            return result

        try:
            data = json.loads(head, object_pairs_hook=unique)
        except ValueError, UnicodeError:
            raise ControlError("invalid reply metadata") from None
        if not isinstance(data, dict):
            raise ControlError("invalid reply")
        if (
            type(data.get("cmdtype")) is not int
            or type(data.get("sequence")) is not int
        ):
            raise ControlError("invalid reply identity")
        if data.get("cmdtype") in (0x100, 0x101) or (
            data.get("cmdtype") == 0xFFFFFFFF and data.get("sequence") == 0xFFFFFFFF
        ):
            return None
        command = (
            1
            if self.operation["operation"] == "list"
            else 3
            if self.operation["operation"] == "delete"
            else 4
        )
        if command == 3:
            if (
                data.get("cmdtype") != 3
                or data.get("sequence") != self.sequence
                or type(data.get("result")) is not int
                or body
            ):
                raise ControlError("unmatched delete reply")
            self.done = True
            return {"kind": "delete", "result": data["result"]}
        if (
            data.get("cmdtype") != command
            or data.get("sequence") != self.sequence
            or type(data.get("result")) is not int
            or data["result"] not in (0, 1)
            or not isinstance(data.get("reply"), dict)
        ):
            raise ControlError("unmatched reply")
        reply = data["reply"]
        if command == 1:
            rows = reply.get("file_lists")
            if body or not isinstance(rows, list) or len(self.files) + len(rows) > 4096:
                raise ControlError("invalid listing")
            for row in rows:
                if not isinstance(row, dict):
                    raise ControlError("invalid listing row")
                item = {"type": self.operation["kind"]}
                for key in ("name", "path", "date"):
                    value = row.get(key)
                    if value is not None:
                        if (
                            not isinstance(value, str)
                            or len(value) > 4096
                            or re.search(r"[\x00-\x1f\x7f]", value)
                        ):
                            raise ControlError("invalid listing field")
                        item[key] = value
                for key in ("size", "time"):
                    value = row.get(key)
                    if value is not None:
                        if type(value) is not int or value < 0:
                            raise ControlError("invalid listing field")
                        item[key] = value
                if not item.get("name") and not item.get("path"):
                    raise ControlError("missing file identity")
                self.files.append(item)
        else:
            if "mem_dl_param_size" in reply:
                raise ControlError("memory file metadata unsupported")
            offset = reply.get("offset")
            size = reply.get("size")
            total = reply.get("total")
            digest = reply.get("file_md5")
            if (
                type(offset) is not int
                or offset != len(self.data)
                or type(size) is not int
                or size != len(body)
                or type(total) is not int
                or not 0 <= total <= 16 * 1024 * 1024
                or offset + size > total
            ):
                raise ControlError("invalid file fragment")
            if digest is not None and (
                not isinstance(digest, str)
                or not re.fullmatch(r"[a-fA-F0-9]{32}", digest)
            ):
                raise ControlError("invalid file fragment")
            if data["result"] == 0 and digest is None:
                raise ControlError("invalid file fragment")
            if self.total is not None and self.total != total:
                raise ControlError("inconsistent file metadata")
            if digest is not None:
                digest = digest.lower()
                if self.md5 is not None and self.md5 != digest:
                    raise ControlError("inconsistent file metadata")
                self.md5 = digest
            self.total = total
            self.data.extend(body)
        if data["result"] == 1:
            return None
        self.done = True
        if command == 1:
            return {"kind": "list", "files": self.files}
        if (
            len(self.data) != self.total
            or hashlib.md5(self.data).hexdigest() != self.md5
        ):
            raise ControlError("file checksum mismatch")
        return {"kind": "download", "bytes": bytes(self.data), "md5": self.md5}
