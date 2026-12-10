"""Offline QoS 0 delivery and fresh preflight lifecycle checks."""

import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from pybambu.bambu_client import BambuClient


def make_client(split=False):
    c = BambuClient(
        {
            "host": "printer.invalid",
            "serial": "20PTEST",
            "device_type": "X2D",
            "local_mqtt": True,
            "signed_write_transport": "cloud" if split else "local",
            "username": "user",
            "auth_token": "token",
            "region": "Other",
            "access_code": "12345678",
            "enable_signed_controls": True,
        }
    )
    c.client = MagicMock()
    c._connected = True
    c._device_confirmed = True
    c.command_signer = MagicMock()
    c.command_signer.ready = True
    c.command_signer.configured = True
    c.command_signer.sign_print_command.return_value = "signed"
    c._writer_ready = True
    c._writer_generation = 7
    writer = MagicMock()
    if split:
        c._writer_channel = SimpleNamespace(client=writer)
    else:
        writer = c.client
    writer._thread = None
    return c, writer


def test_receipt_waits_for_local_socket_write_outside_signing_lock():
    c, w = make_client()
    info = MagicMock()
    info.rc = 0
    done = threading.Event()
    info.is_published.side_effect = done.is_set
    w.publish.return_value = info
    result = []
    t = threading.Thread(
        target=lambda: result.append(
            c.publish_with_receipt({"print": {"command": "pause"}}, timeout=1)
        )
    )
    t.start()
    while not w.publish.called:
        time.sleep(0.001)
    assert c._signing_lock.acquire(timeout=0.2)
    c._signing_lock.release()
    done.set()
    t.join(1)
    assert result[0].status == "locally_written" and not result[0].reload_required


@pytest.mark.parametrize("split", [False, True])
def test_ambiguous_timeout_retires_actual_writer_without_replay(split):
    c, w = make_client(split)
    monitor = c.client
    info = MagicMock()
    info.rc = 0
    info.is_published.return_value = False
    w.publish.return_value = info
    result = c.publish_with_receipt({"print": {"command": "pause"}}, timeout=0.03)
    assert result.status == "unknown" and result.reload_required
    w.socket.return_value.shutdown.assert_called_once()
    w.socket.return_value.close.assert_called_once()
    assert w.publish.call_count == 1
    assert c.signing_status()["reason"] == "transport_retired"
    assert (c.client is monitor) == split
    assert not c.publish({"print": {"command": "pause"}})


def test_generation_change_after_handoff_cannot_promote_stale_completion():
    c, w = make_client()
    info = MagicMock()
    info.rc = 0
    ready = threading.Event()
    info.is_published.side_effect = ready.is_set
    w.publish.return_value = info
    result = []
    t = threading.Thread(
        target=lambda: result.append(
            c.publish_with_receipt({"print": {"command": "pause"}}, timeout=1)
        )
    )
    t.start()
    while not w.publish.called:
        time.sleep(0.001)
    with c._signing_lock:
        c._writer_generation += 1
    ready.set()
    t.join(1)
    assert result[0].status == "unknown" and result[0].reload_required


def test_publication_guard_and_generation_fail_before_enqueue():
    c, w = make_client()
    assert (
        c.publish_with_receipt(
            {"print": {"command": "pause"}}, expected_generation=6
        ).status
        == "not_sent"
    )
    assert not w.publish.called


def test_fresh_preflight_requires_nonretained_observed_identity_and_current_generation():
    c, w = make_client()
    c._publish_payload = MagicMock(return_value=True)
    result = []
    t = threading.Thread(
        target=lambda: result.append(c.collect_project_preflight(timeout=1))
    )
    t.start()
    while c._publish_payload.call_count < 2:
        time.sleep(0.001)
    info = {
        "info": {
            "command": "get_version",
            "module": [
                {"name": "ota", "sn": "20PTEST", "product_name": "Bambu Lab X2D"}
            ],
        }
    }
    raw = {
        "print": {
            "command": "push_status",
            "gcode_state": "IDLE",
            "print_error": 0,
            "hms": [],
            "nozzle_diameter": ["0.4", "0.4"],
            "ams": {"ams": []},
        }
    }
    for packet in (info, raw):
        c._collect_project_report(
            c.client,
            c._connect_generation,
            c._drying_snapshot_epoch,
            packet,
            time.monotonic(),
        )
    t.join(1)
    snap = result[0]
    assert (
        snap.serial == "20PTEST" and snap.model == "X2D" and snap.writer_generation == 7
    )
    with pytest.raises(TypeError):
        snap.raw["gcode_state"] = "RUNNING"
    c.assert_project_preflight_current(snap)
    c._drying_snapshot_epoch += 1
    with pytest.raises(RuntimeError):
        c.assert_project_preflight_current(snap)


def test_preflight_rejects_reports_that_arrived_before_request():
    c, w = make_client()
    c._publish_payload = MagicMock(return_value=True)
    old = time.monotonic() - 1
    result = []
    errors = []

    def collect():
        try:
            result.append(c.collect_project_preflight(timeout=0.1))
        except RuntimeError as e:
            errors.append(str(e))

    t = threading.Thread(target=collect)
    t.start()
    while c._publish_payload.call_count < 2:
        time.sleep(0.001)
    info = {
        "info": {
            "command": "get_version",
            "module": [
                {"name": "ota", "sn": "20PTEST", "product_name": "Bambu Lab X2D"}
            ],
        }
    }
    raw = {
        "print": {
            "command": "push_status",
            "gcode_state": "IDLE",
            "print_error": 0,
            "hms": [],
            "nozzle_diameter": ["0.4", "0.4"],
            "ams": {"ams": []},
        }
    }
    for packet in (info, raw):
        c._collect_project_report(
            c.client, c._connect_generation, c._drying_snapshot_epoch, packet, old
        )
    t.join(1)
    assert not result and errors and "timed out" in errors[0]


def test_revocation_during_pending_write_cannot_promote_stale_completion():
    c, w = make_client()
    info = MagicMock()
    info.rc = 0
    complete = threading.Event()
    info.is_published.side_effect = complete.is_set
    w.publish.return_value = info
    results = []
    t = threading.Thread(
        target=lambda: results.append(
            c.publish_with_receipt({"print": {"command": "pause"}}, timeout=1)
        )
    )
    t.start()
    while not w.publish.called:
        time.sleep(0.001)
    c.disable_signing()
    complete.set()
    t.join(1)
    assert results[0].status == "unknown" and results[0].reload_required


def test_synchronous_local_completion_and_guard_are_reentrant():
    from contextlib import contextmanager

    c, w = make_client()
    events = []

    @contextmanager
    def guard():
        events.append("enter")
        yield
        events.append("exit")

    def publish(*_):
        events.append("publish")
        info = MagicMock()
        info.rc = 0
        info.is_published.return_value = True
        return info

    w.publish.side_effect = publish
    receipt = c.publish_with_receipt(
        {"print": {"command": "pause"}}, publication_guard=guard
    )
    assert receipt.status == "locally_written" and events == [
        "enter",
        "publish",
        "exit",
    ]


def test_report_waiting_on_lock_with_old_ingress_time_is_not_fresh():
    c, _ = make_client()
    c._publish_payload = MagicMock(return_value=True)
    old = time.monotonic() - 1
    results = []
    errors = []

    def collect():
        try:
            results.append(c.collect_project_preflight(timeout=0.15))
        except RuntimeError as exc:
            errors.append(str(exc))

    worker = threading.Thread(target=collect)
    worker.start()
    while c._publish_payload.call_count < 2:
        time.sleep(0.001)
    packet = {
        "info": {
            "command": "get_version",
            "module": [
                {"name": "ota", "sn": "20PTEST", "product_name": "Bambu Lab X2D"}
            ],
        }
    }
    with c._signing_lock:
        report = threading.Thread(
            target=c._collect_project_report,
            args=(
                c.client,
                c._connect_generation,
                c._drying_snapshot_epoch,
                packet,
                old,
            ),
        )
        report.start()
        time.sleep(0.01)
    report.join(1)
    worker.join(1)
    assert not results and errors and "timed out" in errors[0]


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("Bambu Lab X1 Carbon", "X1C"),
        ("X1C", "X1C"),
        ("Bambu Lab A1 mini", "A1MINI"),
        ("A1 Mini", "A1MINI"),
        ("Bambu Lab X2D", "X2D"),
        ("H2D Pro", "H2DPRO"),
        ("X1 Carbon Plus", None),
        ("X1", "X1"),
        ("unknown", None),
        (None, None),
    ],
)
def test_project_model_normalization_is_explicit(raw, expected):
    from pybambu.bambu_client import _normalize_project_model

    assert _normalize_project_model(raw) == expected


def _collect_with_reports(model, product, tray):
    c, _ = make_client()
    c._device_type = model
    c._publish_payload = MagicMock(return_value=True)
    results, errors = [], []

    def collect():
        try:
            results.append(c.collect_project_preflight(timeout=1))
        except RuntimeError as error:
            errors.append(str(error))

    thread = threading.Thread(target=collect)
    thread.start()
    while c._publish_payload.call_count < 2:
        time.sleep(0.001)
    packets = [
        {
            "info": {
                "command": "get_version",
                "module": [{"name": "ota", "sn": "20PTEST", "product_name": product}],
            }
        },
        {
            "print": {
                "command": "push_status",
                "gcode_state": "IDLE",
                "print_error": 0,
                "hms": [],
                "nozzle_diameter": "0.4",
                **tray,
            }
        },
    ]
    for packet in packets:
        c._collect_project_report(
            c.client,
            c._connect_generation,
            c._drying_snapshot_epoch,
            packet,
            time.monotonic(),
        )
    thread.join(2)
    assert not thread.is_alive()
    return results, errors


def test_x1_carbon_observed_alias_matches_x1c_and_preserves_virtual_slots():
    slots = [{"id": "254", "tray_type": "PLA"}, {"id": "255", "tray_type": "PETG"}]
    results, errors = _collect_with_reports(
        "X1C", "Bambu Lab X1 Carbon", {"vir_slot": slots}
    )
    assert not errors and results[0].model == "X1C"
    assert results[0].raw["vir_slot"][0]["tray_type"] == "PLA"
    assert results[0].raw["vir_slot"][1]["tray_type"] == "PETG"
    assert "ams" not in results[0].raw and "vt_tray" not in results[0].raw


@pytest.mark.parametrize(
    "model,product", [("X1C", "X1"), ("X1C", "X1 Carbon Plus"), ("A1", "A1 mini")]
)
def test_project_model_alias_does_not_downgrade_mismatch(model, product):
    results, errors = _collect_with_reports(
        model, product, {"vir_slot": [{"id": "254"}]}
    )
    assert not results and errors == ["Fresh printer model did not match."]


@pytest.mark.parametrize(
    "slots",
    [[], {}, [{"id": True}], [{"id": "1"}], [{"id": "254"}, {"id": 254}], [None]],
)
def test_project_preflight_rejects_invalid_virtual_slot_reports(slots):
    results, errors = _collect_with_reports("X2D", "Bambu Lab X2D", {"vir_slot": slots})
    assert not results and errors == ["Fresh printer preflight report is incomplete."]


def test_retained_report_is_not_collected_for_project_preflight():
    c, _ = make_client()
    c._loaded_slicer_settings = True
    c._collect_project_report = MagicMock()
    message = SimpleNamespace(topic="device/20PTEST/report", payload=b"{}", retain=True)
    c.on_message(c.client, None, message)
    c._collect_project_report.assert_not_called()
