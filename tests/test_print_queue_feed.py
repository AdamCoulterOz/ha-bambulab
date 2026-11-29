"""The print queue feed keeps the printer service's latest snapshot per printer."""
import pytest

from print_queue_feed import COMMANDS, QUEUE_COMMAND_EVENT, QUEUE_EVENT, QueueFeed, command_payload, parse_snapshot


def snapshot(**changes):
    data = {
        "printer": "A1", "serial": "039test", "model": "a1", "status": "waiting_for_you", "paused": False,
        "jobs": 2, "copies_remaining": 4,
        "current": {"id": "abc", "name": "Bracket", "project": "Shelf", "plate_index": 0, "copy": 1, "quantity": 3, "state": "awaiting_setup", "detail": None},
        "steps": ["Clear the bed.", "Load White PETG HF."], "next": ["Hook x1"], "maintenance_due": ["Wash the build plate"],
    }
    data.update(changes)
    return data


def test_event_names_match_the_printer_service():
    assert QUEUE_EVENT == "bambu_lab_print_queue"
    assert QUEUE_COMMAND_EVENT == "bambu_lab_print_queue_command"


def test_snapshot_is_kept_by_upper_case_serial_and_trimmed_to_known_fields():
    parsed = parse_snapshot(snapshot(extra="ignored"))
    assert parsed["serial"] == "039TEST"
    assert parsed["status"] == "waiting_for_you"
    assert parsed["current"] == {"id": "abc", "name": "Bracket", "project": "Shelf", "copy": 1, "quantity": 3, "detail": None}
    assert parsed["steps"] == ["Clear the bed.", "Load White PETG HF."]
    assert "extra" not in parsed and "model" not in parsed


def test_a_print_started_elsewhere_is_reported_with_the_printer_state():
    parsed = parse_snapshot(snapshot(status="printer_busy", printer_state="RUNNING", jobs=0, current=None))
    assert parsed["status"] == "printer_busy" and parsed["printer_state"] == "running"
    assert parse_snapshot(snapshot())["printer_state"] is None
    assert parse_snapshot(snapshot(printer_state="<b>x</b>"))["printer_state"] is None


@pytest.mark.parametrize("data", [None, {}, {"serial": 5, "status": "empty"}, snapshot(status="made_up")])
def test_malformed_snapshots_are_dropped(data):
    assert parse_snapshot(data) is None
    feed = QueueFeed()
    assert feed.receive(data) is False


def test_malformed_fields_fall_back_instead_of_reaching_entities():
    parsed = parse_snapshot(snapshot(jobs="many", copies_remaining=True, steps=["ok", 5, "x" * 900], current="none", next=None))
    assert parsed["jobs"] == 0 and parsed["copies_remaining"] == 0
    assert parsed["steps"] == ["ok", "x" * 500]
    assert parsed["current"] is None and parsed["next"] == []


def test_feed_notifies_only_the_printer_that_changed_and_stops_after_removal():
    feed = QueueFeed()
    calls = []
    remove = feed.listen("039TEST", lambda: calls.append("a1"))
    feed.listen("20PTEST", lambda: calls.append("x2d"))
    assert feed.snapshot("039test") is None
    assert feed.receive(snapshot()) is True
    assert calls == ["a1"]
    assert feed.snapshot("039test")["jobs"] == 2
    remove()
    feed.receive(snapshot(status="printing"))
    assert calls == ["a1"]
    assert feed.snapshot("039TEST")["status"] == "printing"


def test_commands_are_limited_to_the_ones_the_queue_knows():
    assert command_payload("039test", "confirm_ready") == {"serial": "039TEST", "action": "confirm_ready"}
    assert "use_loaded" in COMMANDS and "maintenance_done" in COMMANDS
    with pytest.raises(ValueError):
        command_payload("039TEST", "print_now")
