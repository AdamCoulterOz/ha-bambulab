"""Offline project-transfer orchestration fixtures; no network access."""

import hashlib
import threading

import pytest
from pybambu import project_transfer as transfer

clock = [0.0]


class FakeSession:
    mode = "success"
    last = None

    def __init__(self, client, timeout, cancelled):
        type(self).last = self
        self.stage, self.upload_may_exist = "local", False
        self.sent = bytearray()
        self.ready = threading.Event()
        self.cancelled = cancelled
        self.name = None
        self.initial_read = False
        self.read_offset = 0
        self.calls = []

    def fail(self, why):
        return transfer.ProjectTransferError(self.stage, why, self.upload_may_exist)

    def remaining(self):
        if self.cancelled and self.cancelled():
            raise self.fail("cancelled")
        return 1

    def close(self):
        self.ready.set()

    def _connect(self):
        if self.mode == "tls":
            raise self.fail("tls")

    def request(self, command, body):
        self.calls.append(command)
        if command == 7:
            return {
                "result": False if self.mode == "bool-ability" else 0,
                "reply": {
                    "storage": ["emmc"],
                    "upload_storage": [] if self.mode == "unsupported" else ["emmc"],
                    "allow_internal_model_download": True,
                },
            }
        if self.mode == "bool-list":
            return {"result": False, "reply": {"file_lists": []}}
        if self.mode == "collision":
            return {
                "result": 0,
                "reply": {
                    "file_lists": [
                        {
                            "name": "checked-00000000-0000-0000-0000-000000000000.gcode.3mf"
                        }
                    ]
                },
            }
        return {"result": 0, "reply": {"file_lists": []}}

    def _send_ctrl_request(self, cmd, body):
        self.calls.append(cmd)
        if cmd == 5:
            self.name = body["path"]
        return cmd

    def _read_matching_reply(self, command, seq, timeout):
        if command == 5 and not self.initial_read:
            self.initial_read = True
            return {
                "result": True if self.mode == "bool-init" else 1,
                "reply": {
                    "chunk_size": 1,
                    "offset": False if self.mode == "bool-init-offset" else 0,
                },
            }, b""
        if command == 5:
            if self.mode == "bool-terminal":
                return {"result": False}, b""
            if self.mode == "early-ack":
                return {"result": 0}, b""
            self.ready.wait(timeout)
            if self.mode == "ack-drip":
                clock[0] += 6
                return {"result": 1}, b""
            if self.mode == "bad-ack":
                return {"result": 0, "reply": {"file_md5": "bad"}}, b""
            return {"result": 0}, b""
        if self.mode == "empty-drip":
            clock[0] += 6
            return {"result": 1, "reply": {}}, b""
        if self.mode == "slow-bytes":
            clock[0] += 6
        content = bytes(self.sent)
        if self.mode == "bad-readback":
            content = content[:-1] + b"X"
        start = self.read_offset
        chunk = content[start : start + 512]
        self.read_offset += len(chunk)
        return {
            "result": 0 if self.read_offset == len(content) else 1,
            "reply": {
                "offset": False if self.mode == "bool-readback-offset" else start,
                "size": len(chunk),
                "total": len(content),
            },
        }, chunk

    def send_chunk(self, seq, request, data):
        if self.mode == "short-write":
            raise self.fail("closed")
        self.sent.extend(data)
        if "file_md5" in request:
            self.ready.set()


@pytest.fixture
def fake(monkeypatch):
    FakeSession.mode = "success"
    monkeypatch.setattr(transfer, "_Transfer", FakeSession)
    monkeypatch.setattr(
        transfer.uuid, "uuid4", lambda: "00000000-0000-0000-0000-000000000000"
    )
    return FakeSession


def test_full_verified_upload_and_readback(tmp_path, fake):
    data = b"a" * 2500
    source = tmp_path / "input.3mf"
    source.write_bytes(data)
    result = transfer.upload_verified_project(
        None, source, expected_sha256=hashlib.sha256(source.read_bytes()).hexdigest()
    )
    assert (
        result.size == len(data) and result.sha256 == hashlib.sha256(data).hexdigest()
    )
    assert result.md5 == hashlib.md5(data).hexdigest() and result.url.startswith(
        "brtc://emmc/checked-"
    )
    assert fake.last.calls == [7, 1, 1, 1, 5, 4]


@pytest.mark.parametrize(
    "mode,stage,reason,may_exist",
    [
        ("tls", "local", "tls", False),
        ("bool-ability", "capability", "unsupported", False),
        ("bool-list", "list", "protocol", False),
        ("bool-init", "upload", "protocol", True),
        ("bool-init-offset", "upload", "protocol", True),
        ("bool-terminal", "upload", "protocol", True),
        ("bool-readback-offset", "readback", "protocol", True),
        ("unsupported", "capability", "unsupported", False),
        ("collision", "list", "collision", False),
        ("early-ack", "upload", "protocol", True),
        ("bad-ack", "upload", "integrity", True),
        ("bad-readback", "readback", "integrity", True),
        ("short-write", "upload", "closed", True),
    ],
)
def test_transfer_fails_closed(tmp_path, fake, mode, stage, reason, may_exist):
    fake.mode = mode
    source = tmp_path / "input.3mf"
    source.write_bytes(b"content")
    with pytest.raises(transfer.ProjectTransferError) as caught:
        transfer.upload_verified_project(
            None,
            source,
            expected_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
        )
    assert (caught.value.stage, caught.value.reason, caught.value.upload_may_exist) == (
        stage,
        reason,
        may_exist,
    )
    assert fake.last.calls.count(5) <= 1


def test_size_and_cancellation_fail_before_network(tmp_path, fake):
    source = tmp_path / "input.3mf"
    source.write_bytes(b"content")
    with pytest.raises(transfer.ProjectTransferError) as caught:
        transfer.upload_verified_project(
            None,
            source,
            expected_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
            cancelled=lambda: True,
        )
    assert caught.value.reason == "cancelled" and fake.last.calls == []
    with pytest.raises(transfer.ProjectTransferError):
        transfer.upload_verified_project(
            None,
            source,
            expected_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
            timeout=241,
        )


def test_invalid_types_symlinks_and_size_refused(tmp_path, fake):
    source = tmp_path / "input.3mf"
    source.write_bytes(b"content")
    with pytest.raises(transfer.ProjectTransferError):
        transfer.upload_verified_project(
            None, tmp_path / "input.gcode", expected_sha256="0" * 64
        )
    link = tmp_path / "link.3mf"
    link.symlink_to(source)
    with pytest.raises(transfer.ProjectTransferError):
        transfer.upload_verified_project(None, link, expected_sha256="0" * 64)
    source.write_bytes(b"")
    with pytest.raises(transfer.ProjectTransferError):
        transfer.upload_verified_project(
            None,
            source,
            expected_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
        )
    assert fake.last.calls == []


def test_upload_rejects_insecure_tls_before_connection(tmp_path, monkeypatch):
    source = tmp_path / "input.3mf"
    source.write_bytes(b"content")

    class Client:
        _disable_ssl_verify = True

    monkeypatch.setattr(
        transfer.socket,
        "create_connection",
        lambda *a, **kw: pytest.fail("unexpected connection"),
    )
    with pytest.raises(transfer.ProjectTransferError) as caught:
        transfer.upload_verified_project(
            Client(),
            source,
            expected_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
        )
    assert caught.value.stage == "tls" and caught.value.reason == "invalid-options"
    assert not caught.value.upload_may_exist


def test_wrong_printer_identity_fails_closed(tmp_path, monkeypatch):
    import ssl

    source = tmp_path / "input.3mf"
    source.write_bytes(b"content")

    class Info:
        ip_address = "not-contacted"

    class Device:
        info = Info()

    class Client:
        _disable_ssl_verify = False
        ftp_enabled = True
        _access_code = "dummy"
        _serial = "expected-serial"
        _device = Device()

    class Raw:
        def close(self):
            pass

    class Context:
        def wrap_socket(self, raw, server_hostname):
            assert server_hostname == "expected-serial"
            raise ssl.SSLCertVerificationError("mismatch")

    monkeypatch.setattr(transfer.socket, "create_connection", lambda *a, **kw: Raw())
    monkeypatch.setattr(transfer, "_strict_storage_context", lambda client: Context())
    with pytest.raises(transfer.ProjectTransferError) as caught:
        transfer.upload_verified_project(
            Client(),
            source,
            expected_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
        )
    assert caught.value.stage == "tls" and caught.value.reason == "tls"
    assert not caught.value.upload_may_exist


def test_mutated_snapshot_rejected_before_connection(tmp_path, fake):
    source = tmp_path / "input.3mf"
    source.write_bytes(b"inspected")
    expected = hashlib.sha256(source.read_bytes()).hexdigest()
    source.write_bytes(b"changed!!")
    with pytest.raises(transfer.ProjectTransferError) as caught:
        transfer.upload_verified_project(None, source, expected_sha256=expected)
    assert (caught.value.stage, caught.value.reason, caught.value.upload_may_exist) == (
        "local",
        "snapshot_mismatch",
        False,
    )
    assert fake.last.calls == []


def test_readback_metadata_does_not_extend_byte_idle(tmp_path, fake, monkeypatch):
    from types import SimpleNamespace

    clock[0] = 0
    monkeypatch.setattr(transfer, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    fake.mode = "empty-drip"
    source = tmp_path / "input.3mf"
    source.write_bytes(b"content")
    with pytest.raises(transfer.ProjectTransferError) as caught:
        transfer.upload_verified_project(
            None,
            source,
            expected_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
        )
    assert (caught.value.stage, caught.value.reason, caught.value.upload_may_exist) == (
        "readback",
        "timeout",
        True,
    )
    assert clock[0] == 12


def test_readback_actual_bytes_reset_idle(tmp_path, fake, monkeypatch):
    from types import SimpleNamespace

    clock[0] = 0
    monkeypatch.setattr(transfer, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    fake.mode = "slow-bytes"
    source = tmp_path / "input.3mf"
    source.write_bytes(b"a" * 1024)
    receipt = transfer.upload_verified_project(
        None, source, expected_sha256=hashlib.sha256(source.read_bytes()).hexdigest()
    )
    assert receipt.size == 1024 and clock[0] == 12


def test_progress_wait_never_exceeds_overall_deadline(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(transfer, "time", SimpleNamespace(monotonic=lambda: 5.0))

    class Session:
        def remaining(self):
            return 2.0

    assert transfer._progress_remaining(Session(), 15.0) == 2.0


def test_upload_ack_drip_does_not_extend_write_idle(tmp_path, fake, monkeypatch):
    from types import SimpleNamespace

    clock[0] = 0
    monkeypatch.setattr(transfer, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    fake.mode = "ack-drip"
    source = tmp_path / "input.3mf"
    source.write_bytes(b"content")
    with pytest.raises(transfer.ProjectTransferError) as caught:
        transfer.upload_verified_project(
            None,
            source,
            expected_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
        )
    assert (caught.value.stage, caught.value.reason, caught.value.upload_may_exist) == (
        "upload",
        "timeout",
        True,
    )
    assert clock[0] == 12
