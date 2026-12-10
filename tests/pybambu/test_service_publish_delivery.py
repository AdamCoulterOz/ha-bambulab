"""Offline service enqueue boundaries; no network."""

import json
import threading
import time
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from pybambu.delivery import PublishReceipt
from test_publish_delivery import make_client


def test_unsigned_payload_and_monitor_with_split_writer():
    client, writer = make_client(split=True)
    info = MagicMock(rc=0)
    info.is_published.return_value = True
    client.client.publish.return_value = info
    msg = {"system": {"command": "ledctrl", "led_mode": "on"}}
    result = client.publish_service_with_receipt(msg)
    assert result.status == "locally_written"
    assert json.loads(client.client.publish.call_args.args[1]) == msg
    writer.publish.assert_not_called()


def test_signed_print_delegates():
    client, _ = make_client()
    client.publish_with_receipt = MagicMock(
        return_value=PublishReceipt("locally_written")
    )
    result = client.publish_service_with_receipt({"print": {"command": "pause"}})
    assert result.status == "locally_written"
    client.publish_with_receipt.assert_called_once()


def test_cancelled_guard_cannot_enqueue():
    client, _ = make_client()
    event = threading.Event()
    event.set()
    result = client.publish_service_with_receipt(
        {"system": {"command": "x"}}, cancel_event=event
    )
    assert result.status == "not_sent"
    client.client.publish.assert_not_called()


def test_revoked_guard_after_slow_serialization_fails_before_enqueue(monkeypatch):
    client, _ = make_client()
    permitted = threading.Event()
    permitted.set()
    original = json.dumps

    def slow_dumps(obj):
        permitted.clear()
        return original(obj)

    @contextmanager
    def guard():
        if not permitted.is_set():
            raise RuntimeError("revoked")
        yield

    monkeypatch.setattr("pybambu.bambu_client.json.dumps", slow_dumps)
    result = client.publish_service_with_receipt(
        {"system": {"command": "x"}}, publication_guard=guard
    )
    assert result.status == "not_sent"
    client.client.publish.assert_not_called()


def test_ambiguous_monitor_write_retires_monitor_not_split_writer():
    client, writer = make_client(split=True)
    monitor = client.client
    info = MagicMock(rc=0)
    info.is_published.return_value = False
    monitor.publish.return_value = info
    result = client.publish_service_with_receipt(
        {"system": {"command": "x"}}, timeout=0.03
    )
    assert result.status == "unknown" and result.reload_required
    monitor.socket.return_value.shutdown.assert_called_once()
    monitor.socket.return_value.close.assert_called_once()
    assert monitor.publish.call_count == 1 and client.client is None
    writer.publish.assert_not_called()
    assert (
        client.publish_service_with_receipt({"system": {"command": "x"}}).status
        == "not_sent"
    )


def test_callback_thread_never_waits():
    client, _ = make_client()
    monitor = client.client
    monitor._thread = threading.current_thread()
    assert (
        client.publish_service_with_receipt({"system": {"command": "x"}}).status
        == "not_sent"
    )
    monitor.publish.assert_not_called()


def test_busy_lock_has_bounded_wait():
    client, _ = make_client()
    held = threading.Event()
    release = threading.Event()

    def holder():
        with client._signing_lock:
            held.set()
            release.wait(1)

    thread = threading.Thread(target=holder)
    thread.start()
    assert held.wait(1)
    start = time.monotonic()
    result = client.publish_service_with_receipt(
        {"system": {"command": "x"}}, timeout=0.03
    )
    assert result.status == "not_sent" and time.monotonic() - start < 0.3
    release.set()
    thread.join(1)


@__import__("pytest").mark.parametrize(
    "signed,split", [(False, False), (False, True), (True, False), (True, True)]
)
def test_held_signing_lock_after_handoff_retires_bounded(signed, split):
    client, writer = make_client(split=split)
    monitor = client.client
    selected = writer if signed else monitor
    info = MagicMock(rc=0)
    first_check = threading.Event()

    def checked():
        first_check.set()
        return False

    info.is_published.side_effect = checked
    selected.publish.return_value = info
    msg = {"print": {"command": "pause"}} if signed else {"system": {"command": "x"}}
    result = []
    worker = threading.Thread(
        target=lambda: result.append(
            client.publish_service_with_receipt(msg, timeout=0.08)
        )
    )
    worker.start()
    assert first_check.wait(1)
    locked = threading.Event()
    release = threading.Event()

    def holder():
        with client._signing_lock:
            locked.set()
            release.wait(1)

    holder_thread = threading.Thread(target=holder)
    holder_thread.start()
    assert locked.wait(1)
    worker.join(0.4)
    assert (
        not worker.is_alive()
        and result[0].status == "unknown"
        and result[0].reload_required
    )
    assert (
        client._writer_retired_event if signed else client._monitor_retired_event
    ).is_set()
    selected.socket.return_value.shutdown.assert_called_once()
    selected.socket.return_value.close.assert_called_once()
    selected.disconnect.assert_called_once()
    release.set()
    holder_thread.join(1)
    if signed or not split:
        assert not client._writer_available()
    else:
        assert client._writer_available()
    assert client.publish_service_with_receipt(msg).status == "not_sent"
    assert selected.publish.call_count == 1


def _capture_fresh_snapshot(client):
    client._publish_payload = MagicMock(return_value=True)
    output, errors = [], []

    def collect():
        try:
            output.append(client.collect_project_preflight(timeout=1))
        except RuntimeError as exc:
            errors.append(str(exc))

    worker = threading.Thread(target=collect)
    worker.start()
    while client._publish_payload.call_count < 2:
        time.sleep(0.001)
    info = {
        "info": {
            "command": "get_version",
            "module": [
                {"name": "ota", "sn": "20PTEST", "product_name": "Bambu Lab X2D"}
            ],
        }
    }
    report = {
        "print": {
            "command": "push_status",
            "gcode_state": "IDLE",
            "print_error": 0,
            "hms": [],
            "nozzle_diameter": "0.4",
            "vt_tray": {"id": "254"},
        }
    }
    for packet in (report, info):
        client._collect_project_report(
            client.client,
            client._connect_generation,
            client._drying_snapshot_epoch,
            packet,
            time.monotonic(),
        )
    worker.join(1)
    assert not worker.is_alive() and not errors
    return output[0]


def test_delayed_version_cannot_refresh_old_status():
    client, _ = make_client()
    client._publish_payload = MagicMock(return_value=True)
    output, errors = [], []

    def collect():
        try:
            output.append(client.collect_project_preflight(timeout=1))
        except RuntimeError as exc:
            errors.append(str(exc))

    worker = threading.Thread(target=collect)
    worker.start()
    while client._publish_payload.call_count < 2:
        time.sleep(0.001)
    report = {
        "print": {
            "command": "push_status",
            "gcode_state": "IDLE",
            "print_error": 0,
            "hms": [],
            "nozzle_diameter": "0.4",
            "vt_tray": {},
        }
    }
    client._collect_project_report(
        client.client,
        client._connect_generation,
        client._drying_snapshot_epoch,
        report,
        time.monotonic(),
    )
    with client._signing_lock:
        client._project_collectors[0]["status_received_at"] = time.monotonic() - 6
    info = {
        "info": {
            "command": "get_version",
            "module": [{"name": "ota", "sn": "20PTEST", "product_name": "X2D"}],
        }
    }
    client._collect_project_report(
        client.client,
        client._connect_generation,
        client._drying_snapshot_epoch,
        info,
        time.monotonic(),
    )
    worker.join(1)
    assert not output and errors == ["Fresh printer preflight evidence expired."]


def test_busy_ingress_waiting_for_auth_lock_revokes_snapshot_before_enqueue():
    client, _ = make_client()
    client._loaded_slicer_settings = True
    client._device.print_update = MagicMock()
    snapshot = _capture_fresh_snapshot(client)
    message = SimpleNamespace(
        topic="device/20PTEST/report",
        retain=False,
        payload=json.dumps(
            {"print": {"command": "push_status", "gcode_state": "RUNNING"}}
        ).encode(),
    )
    with client._signing_lock:
        worker = threading.Thread(
            target=client.on_message, args=(client.client, None, message)
        )
        worker.start()
        deadline = time.monotonic() + 1
        while (
            client._project_status_sequence == snapshot.status_ingress_sequence
            and time.monotonic() < deadline
        ):
            time.sleep(0.001)
        assert client._project_status_sequence > snapshot.status_ingress_sequence
        with pytest.raises(RuntimeError, match="status changed"):
            with client.project_preflight_guard(snapshot):
                pytest.fail("stale snapshot must not enqueue")
    worker.join(1)


def test_independent_status_and_version_age_limits():
    from dataclasses import replace

    import pytest

    client, _ = make_client()
    snapshot = _capture_fresh_snapshot(client)
    for changes in (
        {"status_received_at": time.monotonic() - 5.01},
        {"version_received_at": time.monotonic() - 15.01},
    ):
        with pytest.raises(RuntimeError, match="evidence expired"):
            client.assert_project_preflight_current(replace(snapshot, **changes))


def test_split_writer_retirement_keeps_actual_monitor_ingress_and_refresh():
    import asyncio

    client, writer = make_client(split=True)
    monitor = client.client
    client._loaded_slicer_settings = True
    client._device.print_update = MagicMock()
    info = MagicMock(rc=0)
    info.is_published.return_value = False
    writer.publish.return_value = info
    result = client.publish_service_with_receipt(
        {"print": {"command": "pause"}}, timeout=0.03
    )
    assert result.status == "unknown" and result.reload_required
    assert (
        client._writer_retired_event.is_set()
        and not client._monitor_retired_event.is_set()
    )
    message = SimpleNamespace(
        topic="device/20PTEST/report",
        retain=False,
        payload=json.dumps(
            {"print": {"command": "push_status", "gcode_state": "IDLE"}}
        ).encode(),
    )
    before = client._project_status_sequence
    client.on_message(monitor, None, message)
    assert client._project_status_sequence == before + 1
    client._device.print_update.assert_called_once()
    monitor.publish.return_value = SimpleNamespace(rc=0)
    asyncio.run(client.refresh())
    assert monitor.publish.call_count == 2


def test_split_monitor_retirement_keeps_signed_writer_session():
    client, writer = make_client(split=True)
    monitor = client.client
    info = MagicMock(rc=0)
    info.is_published.return_value = False
    monitor.publish.return_value = info
    result = client.publish_service_with_receipt(
        {"system": {"command": "x"}}, timeout=0.03
    )
    assert result.status == "unknown" and result.reload_required
    assert (
        client._monitor_retired_event.is_set()
        and not client._writer_retired_event.is_set()
    )
    assert client._writer_available()
    signed_info = MagicMock(rc=0)
    signed_info.is_published.return_value = True
    writer.publish.return_value = signed_info
    assert (
        client.publish_with_receipt({"print": {"command": "pause"}}).status
        == "locally_written"
    )
