# SPDX-License-Identifier: MIT
"""Source-backed mutation wire builders; never sends or retries a request."""

import hashlib
import json
import re
import secrets


def _wire(data):
    return json.dumps(data, separators=(",", ":")).encode()


def delete_request(path, confirm, sequence=1):
    if (
        confirm is not True
        or not isinstance(path, str)
        or not path.startswith("/")
        or path.endswith("/")
        or len(path.encode()) > 1024
        or re.search(r"[\x00-\x1f\x7f*?\[\]]", path)
        or any(p in (".", "..") for p in path.split("/"))
        or type(sequence) is not int
        or not 0 <= sequence <= 0xFFFFFFFF
    ):
        raise ValueError("Invalid delete request")
    data = _wire({"cmdtype": 3, "sequence": sequence, "req": {"paths": [path]}})
    if len(data) > 1020:
        raise ValueError("Delete request too long")
    return data


def correlated_mutation_reply(value, command, sequence):
    if (
        not isinstance(value, dict)
        or command not in (3, 5)
        or value.get("cmdtype") != command
        or type(value.get("sequence")) is not int
        or value.get("sequence") != sequence
        or type(value.get("result")) is not int
    ):
        raise ValueError("Unmatched mutation reply")
    return value["result"]


def prepare_upload(
    source,
    name,
    storage,
    allow_history_rotation,
    sequence=1,
    external_capability_verified=False,
):
    if (
        not isinstance(source, bytes)
        or not 0 < len(source) <= 16 * 1024 * 1024
        or storage not in ("emmc", "udisk")
        or storage == "emmc"
        and allow_history_rotation is not True
        or storage == "udisk"
        and external_capability_verified is not True
        or not isinstance(name, str)
        or not re.fullmatch(r"[-A-Za-z0-9_ .]{1,180}", name)
        or name in (".", "..")
        or type(sequence) is not int
        or not 0 <= sequence <= 0xFFFFFFFF
    ):
        raise ValueError("Invalid upload request")
    dot = name.rfind(".")
    stem, ext = (name[:dot], name[dot:]) if dot > 0 else (name, "")
    remote_name = stem + "-" + secrets.token_hex(16) + ext
    md5 = hashlib.md5(source).hexdigest()
    sha256 = hashlib.sha256(source).hexdigest()
    init = _wire(
        {
            "mtype": 12289,
            "cmdtype": 5,
            "sequence": sequence,
            "req": {
                "type": "model",
                "storage": storage,
                "path": remote_name,
                "total": len(source),
            },
        }
    )

    def chunks(chunk_kib, offset):
        if type(chunk_kib) is not int or not 1 <= chunk_kib <= 31 or offset != 0:
            raise ValueError("Invalid upload initialization")
        size = chunk_kib * 1024
        for frag_id, at in enumerate(range(0, len(source), size)):
            body = source[at : at + size]
            req = {"frag_id": frag_id, "offset": at, "size": len(body)}
            if at + len(body) == len(source):
                req["file_md5"] = md5
            yield (
                _wire({"mtype": 12289, "cmdtype": 5, "sequence": sequence, "req": req})
                + b"\n\n"
                + body
            )

    return {
        "remote_name": remote_name,
        "size": len(source),
        "md5": md5,
        "sha256": sha256,
        "init": init,
        "chunks": chunks,
    }


class UploadRejected(ValueError):
    """The printer explicitly refused upload initialization."""


class UploadReceipt:
    """One-shot upload receipt state; the caller owns handoff and never replays."""

    def __init__(self, job, sequence=1):
        self.job = job
        self.sequence = sequence
        self.stage = "init"

    def initialized(self, value):
        if self.stage != "init":
            raise ValueError("Invalid upload state")
        result = correlated_mutation_reply(value, 5, self.sequence)
        if result != 1:
            raise UploadRejected(
                "Upload target exists" if result == 19 else "Upload init rejected"
            )
        reply = value.get("reply")
        if not isinstance(reply, dict):
            raise ValueError("Invalid upload init")
        chunks = list(self.job["chunks"](reply.get("chunk_size"), reply.get("offset")))
        self.stage = "sending"
        return chunks

    def completed(self, value):
        if self.stage != "sending":
            raise ValueError("Invalid upload state")
        if correlated_mutation_reply(value, 5, self.sequence) != 0:
            raise UploadRejected("Upload completion rejected")
        self.stage = "verify"

    def verified(self, data):
        if (
            self.stage != "verify"
            or not isinstance(data, bytes)
            or len(data) != self.job["size"]
            or hashlib.sha256(data).hexdigest() != self.job["sha256"]
            or hashlib.md5(data).hexdigest() != self.job["md5"]
        ):
            raise ValueError("Upload readback mismatch")
        self.stage = "done"
        return {
            "status": "verified",
            "size": len(data),
            "sha256": self.job["sha256"],
            "md5": self.job["md5"],
        }

    def unreadable(self):
        if self.stage != "verify":
            raise ValueError("Invalid upload state")
        self.stage = "done"
        return {"status": "uploaded_unverified", "reason": "readback_unavailable"}


class MutationFailure(Exception):
    """Safe mutation receipt without the underlying network or account data."""

    def __init__(self, receipt):
        self.receipt = receipt
        super().__init__(f"Remote {receipt['operation']} {receipt['status']}")


class MutationHandoff:
    """Mark a possible handoff synchronously before effectful I/O."""

    def __init__(self, operation, path, digest=None):
        if operation not in ("upload", "delete"):
            raise ValueError("Invalid mutation")
        self.operation = operation
        self.path = path
        self.digest = digest or {}
        self.sent = False
        self.acknowledged = False
        self.authority = None

    def before_send(self):
        if self.authority:
            self.authority()
        if self.sent:
            raise ValueError("Mutation handoff already marked")
        self.sent = True

    def receipt(self, status, reason=None):
        if status not in (
            "not_sent",
            "rejected",
            "acknowledged",
            "uploaded_unverified",
            "verified",
            "unknown",
        ) or ((status == "not_sent") == self.sent):
            raise ValueError("Invalid handoff status")
        result = {
            "status": status,
            "operation": self.operation,
            "path": self.path,
            "retryable": False,
            **self.digest,
        }
        if (
            self.operation == "upload"
            and self.sent
            and self.digest.get("historyRotationAllowed")
        ):
            result["historyEffectsUncertain"] = True
        if (
            self.operation == "upload"
            and self.sent
            and status in ("unknown", "rejected")
        ):
            result["fileEffectsUncertain"] = True
        if reason:
            result["reason"] = reason
        return result

    def mark_acknowledged(self):
        if not self.sent:
            raise ValueError("Mutation not sent")
        self.acknowledged = True

    def failure(self):
        if self.acknowledged and self.operation == "upload":
            return MutationFailure(
                self.receipt("uploaded_unverified", "readback_failed")
            )
        return MutationFailure(self.receipt("unknown" if self.sent else "not_sent"))
