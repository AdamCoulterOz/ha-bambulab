"""Direct TUTK producer: one mint, account binding and lock-safe closure."""

import hashlib
import json
import os
from threading import Event, Thread
from types import SimpleNamespace

import pytest

from custom_components.bambu_lab.pybambu import tutk


class Response:
    def __init__(self, body, status=200):
        self.body = body
        self.status_code = status

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def iter_content(self, _):
        yield json.dumps(self.body).encode()


class Session:
    def __init__(self):
        self.calls = []
        self.cookies = SimpleNamespace(clear=lambda: None)
        self.trust_env = True

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def post(self, url, **kw):
        self.calls.append((url, kw))
        return Response(
            {
                "ttcode": "TESTUID",
                "authkey": "key",
                "passwd": "password",
                "region": "us",
            }
        )


@pytest.fixture
def setup(tmp_path, monkeypatch):
    session = Session()
    lock = tmp_path / "lock"
    lock.touch(mode=0o600)
    cloud = SimpleNamespace(
        _region="Other",
        username="u_123",
        auth_token="private",
        get_device_list=lambda: [{"dev_id": "SERIAL"}],
    )
    monkeypatch.setattr(tutk, "handy_headers", lambda *_: {"X-BBL-OS-Type": "android"})
    monkeypatch.setattr(
        tutk, "http_proof", lambda *_: {"X-BBL-App-Certification-Id": "proof"}
    )
    calls = []

    async def execute(session_info, operation, *, cancelled, deadline):
        calls.append((session_info, operation))
        return {"kind": "camera", "bytes": b"\xff\xd8\xff\xd9"}

    opts = dict(
        serial="SERIAL",
        cloud=cloud,
        directory=tmp_path,
        os_version="14",
        lock_file=str(lock),
        operation={"operation": "camera"},
        cancelled=Event(),
        current=lambda: True,
        execute=execute,
        session_factory=lambda: session,
    )
    return opts, session, cloud, calls


def test_one_ticket_then_direct_without_mqtt_or_helper(setup):
    opts, session, _, calls = setup
    result = tutk.run_remote(**opts)
    assert (
        result == {"kind": "camera", "bytes": b"\xff\xd8\xff\xd9"}
        and len(session.calls) == 1
        and len(calls) == 1
    )
    assert session.calls[0][1]["json"] == {"dev_id": "SERIAL", "protocols": ["tutk"]}
    assert calls[0][0] == {
        "uid": "TESTUID",
        "authkey": "key",
        "passwd": "password",
        "region": "us",
        "device": "SERIAL",
    }


def test_unbound_or_changed_account_cannot_mint(setup):
    opts, session, cloud, calls = setup
    cloud.get_device_list = lambda: []
    with pytest.raises(tutk.RemoteMediaError):
        tutk.run_remote(**opts)
    assert session.calls == [] and calls == []


def test_invalid_ticket_is_not_replayed(setup):
    opts, session, _, calls = setup

    def reject(url, **kwargs):
        session.calls.append((url, kwargs))
        return Response({}, 403)

    session.post = reject
    with pytest.raises(tutk.RemoteMediaError):
        tutk.run_remote(**opts)
    assert len(session.calls) == 1 and calls == []


def test_allowlisted_results_and_checksums():
    assert tutk._response(
        {"operation": "list", "kind": "model"},
        {
            "kind": "list",
            "files": [{"type": "model", "name": "example.3mf", "secret": "hidden"}],
        },
    ) == {"kind": "list", "files": [{"type": "model", "name": "example.3mf"}]}
    with pytest.raises(tutk.RemoteMediaError):
        tutk._response({"operation": "camera"}, {"kind": "camera", "bytes": b"bad"})
    data = b"abc"
    assert (
        tutk._response(
            {"operation": "download"},
            {
                "kind": "download",
                "bytes": data,
                "size": 3,
                "md5": hashlib.md5(data).hexdigest(),
            },
        )["bytes"]
        == data
    )
    with pytest.raises(tutk.RemoteMediaError):
        tutk._response(
            {"operation": "download"},
            {"kind": "download", "bytes": data, "size": 3, "md5": "0" * 32},
        )


def test_stream_deadline_is_checked_per_read():
    cancelled = Event()

    class Drip:
        status_code = 200

        def iter_content(self, _):
            yield b"{"
            cancelled.set()
            yield b"}"

    def check():
        if cancelled.is_set():
            raise tutk.RemoteMediaError("cancelled")

    with pytest.raises(tutk.RemoteMediaError):
        tutk._bounded_json(Drip(), 100, check)


def test_cancellation_keeps_lock_until_direct_cleanup_finishes(setup):
    import asyncio
    import fcntl

    opts, session, _, calls = setup
    started = Event()
    closed = Event()
    allow_close = Event()
    outcomes = []

    async def execute(session_info, operation, *, cancelled, deadline):
        calls.append((session_info, operation))
        started.set()
        while not cancelled.is_set():
            await asyncio.sleep(0.01)
        while not allow_close.is_set():
            await asyncio.sleep(0.01)
        closed.set()
        return {"kind": "camera", "bytes": b"\xff\xd8\xff\xd9"}

    opts["execute"] = execute

    def run():
        try:
            tutk.run_remote(**opts)
        except Exception as exc:
            outcomes.append(exc)

    thread = Thread(target=run)
    thread.start()
    assert started.wait(3)
    opts["cancelled"].set()
    fd = os.open(opts["lock_file"], os.O_RDWR)
    try:
        with pytest.raises(BlockingIOError):
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert not closed.is_set()
        allow_close.set()
        thread.join(3)
        assert closed.is_set() and not thread.is_alive()
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        allow_close.set()
        thread.join(3)
        os.close(fd)
    assert (
        len(session.calls) == 1
        and len(calls) == 1
        and isinstance(outcomes[0], tutk.RemoteMediaError)
    )


def test_account_change_aborts_direct_transport_and_suppresses_result(setup):
    import asyncio

    opts, _, cloud, calls = setup
    started = Event()
    stopped = Event()
    outcomes = []

    async def execute(info, operation, *, cancelled, deadline):
        calls.append((info, operation))
        started.set()
        while not cancelled.is_set():
            await asyncio.sleep(0.01)
        stopped.set()
        return {"kind": "camera", "bytes": b"\xff\xd8\xff\xd9"}

    opts["execute"] = execute

    def run():
        try:
            tutk.run_remote(**opts)
        except Exception as exc:
            outcomes.append(exc)

    thread = Thread(target=run)
    thread.start()
    assert started.wait(3)
    cloud.auth_token = "different"
    thread.join(3)
    assert (
        stopped.is_set()
        and not thread.is_alive()
        and isinstance(outcomes[0], tutk.RemoteMediaError)
    )


def test_logical_ticket_error_stops_direct_execution(setup):
    opts, session, _, calls = setup
    session.post = lambda *_args, **_kw: Response(
        {
            "code": 8,
            "ttcode": "TESTUID",
            "authkey": "key",
            "passwd": "password",
            "region": "us",
        }
    )
    with pytest.raises(tutk.RemoteMediaError):
        tutk.run_remote(**opts)
    assert not calls


def test_archive_producer_downloads_once_and_checks_digest(setup):
    import io
    import zipfile

    opts, session, _, _ = setup
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("Metadata/plate_1.png", b"preview")
    data = buf.getvalue()

    async def execute(_session, operation, *, cancelled, deadline):
        assert operation == {"operation": "download", "path": "/example.3mf"}
        return {
            "kind": "download",
            "bytes": data,
            "size": len(data),
            "md5": hashlib.md5(data).hexdigest(),
        }

    opts.pop("operation")
    opts["execute"] = execute
    out = tutk.run_remote_archive(
        path="/example.3mf", member="Metadata/plate_1.png", **opts
    )
    assert out["bytes"] == b"preview" and len(session.calls) == 1


def test_delete_producer_preserves_unknown_after_handoff(setup):
    from custom_components.bambu_lab.pybambu.tutk_direct.mutations import (
        MutationFailure,
    )

    opts, session, _, _ = setup
    opts["operation"] = {
        "operation": "delete",
        "path": "/userdata/model/a.3mf",
        "confirm": True,
        "kind": "model",
        "storage": "emmc",
    }
    calls = []

    async def execute(_session, operation, *, cancelled, deadline, mutation):
        calls.append(operation)
        mutation.before_send()
        raise OSError("send outcome unknown")

    opts["execute"] = execute
    with pytest.raises(MutationFailure) as error:
        tutk.run_remote(**opts)
    assert (
        error.value.receipt["status"] == "unknown"
        and error.value.receipt["retryable"] is False
    )
    assert len(calls) == 1 and len(session.calls) == 1


def test_delete_cancel_keeps_lock_and_reports_unknown(setup):
    import asyncio
    import fcntl

    from custom_components.bambu_lab.pybambu.tutk_direct.mutations import (
        MutationFailure,
    )

    opts, _, _, _ = setup
    opts["operation"] = {
        "operation": "delete",
        "path": "/userdata/model/a.3mf",
        "confirm": True,
        "kind": "model",
        "storage": "emmc",
    }
    started = Event()
    allow = Event()
    outcomes = []

    async def execute(_session, operation, *, cancelled, deadline, mutation):
        mutation.before_send()
        started.set()
        while not cancelled.is_set():
            await asyncio.sleep(0.01)
        while not allow.is_set():
            await asyncio.sleep(0.01)
        raise OSError("closed")

    opts["execute"] = execute

    def run():
        try:
            tutk.run_remote(**opts)
        except Exception as exc:
            outcomes.append(exc)

    thread = Thread(target=run)
    thread.start()
    assert started.wait(3)
    opts["cancelled"].set()
    fd = os.open(opts["lock_file"], os.O_RDWR)
    try:
        with pytest.raises(BlockingIOError):
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        allow.set()
        thread.join(3)
        assert not thread.is_alive()
        assert (
            isinstance(outcomes[0], MutationFailure)
            and outcomes[0].receipt["status"] == "unknown"
        )
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        allow.set()
        thread.join(3)
        os.close(fd)


def test_upload_producer_binds_snapshot_and_validates_receipt(setup):
    opts, _, _, _ = setup
    opts["operation"] = {
        "operation": "upload",
        "bytes": b"abc",
        "name": "fixture.3mf",
        "storage": "emmc",
        "allow_history_rotation": True,
    }

    async def execute(_session, operation, *, cancelled, deadline, mutation):
        job = operation["job"]
        mutation.before_send()
        mutation.mark_acknowledged()
        return {
            "kind": "upload",
            "receipt": mutation.receipt("verified"),
            "actual_path": "/userdata/model/history/" + job["remote_name"],
        }

    opts["execute"] = execute
    result = tutk.run_remote(**opts)
    assert (
        result["receipt"]["status"] == "verified"
        and result["receipt"]["sha256"] == hashlib.sha256(b"abc").hexdigest()
    )


def test_upload_producer_classifies_outcomes_without_replay(setup):
    from custom_components.bambu_lab.pybambu.tutk_direct.mutations import (
        MutationFailure,
    )

    opts, session, _, _ = setup
    opts["operation"] = {
        "operation": "upload",
        "bytes": b"abc",
        "name": "fixture.3mf",
        "storage": "emmc",
        "allow_history_rotation": False,
    }
    with pytest.raises(MutationFailure) as error:
        tutk.run_remote(**opts)
    assert error.value.receipt["status"] == "not_sent" and not session.calls
    opts["operation"]["allow_history_rotation"] = True
    calls = []

    async def execute(_session, operation, *, cancelled, deadline, mutation):
        calls.append(1)
        mutation.before_send()
        raise OSError("unknown")

    opts["execute"] = execute
    with pytest.raises(MutationFailure) as error:
        tutk.run_remote(**opts)
    assert error.value.receipt["status"] == "unknown" and len(calls) == 1

    async def post_ack(_session, operation, *, cancelled, deadline, mutation):
        mutation.before_send()
        mutation.mark_acknowledged()
        raise OSError("readback failed")

    opts["execute"] = post_ack
    with pytest.raises(MutationFailure) as error:
        tutk.run_remote(**opts)
    assert (
        error.value.receipt["status"] == "uploaded_unverified"
        and error.value.receipt["reason"] == "readback_failed"
    )


def test_mutation_rechecks_authority_before_handoff(setup):
    from custom_components.bambu_lab.pybambu.tutk_direct.mutations import (
        MutationFailure,
    )

    opts, _, cloud, _ = setup
    opts["operation"] = {
        "operation": "delete",
        "path": "/userdata/model/a.3mf",
        "confirm": True,
        "kind": "model",
        "storage": "emmc",
    }

    async def execute(_session, operation, *, cancelled, deadline, mutation):
        cloud.auth_token = "changed"
        mutation.before_send()

    opts["execute"] = execute
    with pytest.raises(MutationFailure) as error:
        tutk.run_remote(**opts)
    assert error.value.receipt["status"] == "not_sent"


def test_cancel_during_blocked_ticket_keeps_lock_until_http_worker_settles(setup):
    import fcntl

    opts, session, _, calls = setup
    started = Event()
    release = Event()
    outcomes = []

    def blocked(*_args, **_kw):
        started.set()
        assert release.wait(3)
        return Response(
            {
                "ttcode": "TESTUID",
                "authkey": "key",
                "passwd": "password",
                "region": "us",
            }
        )

    session.post = blocked

    def run():
        try:
            tutk.run_remote(**opts)
        except Exception as exc:
            outcomes.append(exc)

    thread = Thread(target=run)
    thread.start()
    assert started.wait(3)
    opts["cancelled"].set()
    fd = os.open(opts["lock_file"], os.O_RDWR)
    try:
        with pytest.raises(BlockingIOError):
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert thread.is_alive()
        release.set()
        thread.join(3)
        assert not thread.is_alive() and outcomes and not calls
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        release.set()
        thread.join(3)
        os.close(fd)
