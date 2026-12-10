"""Offline bounded project-status observer checks."""

import json
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from test_publish_delivery import make_client


def _client(split=False):
    client, writer = make_client(split=split)
    client._loaded_slicer_settings = True
    client._device.print_update = MagicMock()
    return client, writer


def _message(*, retained=False, topic="device/20PTEST/report", **report):
    return SimpleNamespace(
        topic=topic,
        retain=retained,
        payload=json.dumps({"print": {"command": "push_status", **report}}).encode(),
    )


def test_observer_receives_frozen_allowlisted_same_report_outside_locks():
    client, _ = _client()
    seen = []

    def observer(report, at, generation):
        assert not client._signing_lock._is_owned()
        assert not client._project_ingress_lock._is_owned()
        with pytest.raises(TypeError):
            report["gcode_state"] = "changed"
        seen.append((report, at, generation))

    unsubscribe = client.subscribe_project_status(observer)
    before = time.monotonic()
    client.on_message(
        client.client,
        None,
        _message(gcode_state="RUNNING", task_id="test", secret="never returned"),
    )
    assert len(seen) == 1
    report, at, generation = seen[0]
    assert (
        dict(report) == {"gcode_state": "RUNNING", "task_id": "test"} and at >= before
    )
    assert generation == (client._connect_generation, client._drying_snapshot_epoch)
    unsubscribe()
    unsubscribe()
    client.on_message(client.client, None, _message(gcode_state="FINISH"))
    assert len(seen) == 1


def test_retained_wrong_topic_and_old_monitor_ignored():
    client, _ = _client()
    seen = []
    client.subscribe_project_status(lambda *args: seen.append(args))
    client.on_message(
        client.client, None, _message(retained=True, gcode_state="RUNNING")
    )
    client.on_message(
        client.client,
        None,
        _message(topic="device/other/report", gcode_state="RUNNING"),
    )
    client.on_message(MagicMock(), None, _message(gcode_state="RUNNING"))
    assert seen == []


def test_callback_failure_does_not_block_other_observers_or_telemetry(caplog):
    client, _ = _client()
    seen = []

    def broken(*_):
        raise ValueError("secret must never reach logs")

    client.subscribe_project_status(broken)
    client.subscribe_project_status(lambda *args: seen.append(args))
    client.on_message(client.client, None, _message(gcode_state="RUNNING"))
    assert len(seen) == 1 and client._device.print_update.call_count == 1
    assert (
        "ValueError" in caplog.text
        and "secret must never reach logs" not in caplog.text
    )


def test_split_writer_retirement_keeps_monitor_observer():
    client, writer = _client(split=True)
    seen = []
    client.subscribe_project_status(lambda *args: seen.append(args))
    info = MagicMock(rc=0)
    info.is_published.return_value = False
    writer.publish.return_value = info
    result = client.publish_with_receipt({"print": {"command": "pause"}}, timeout=0.03)
    assert result.status == "unknown"
    client.on_message(client.client, None, _message(gcode_state="FINISH"))
    assert len(seen) == 1 and seen[0][0]["gcode_state"] == "FINISH"
