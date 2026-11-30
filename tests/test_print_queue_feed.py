"""The print queue feed keeps the printer service's latest snapshot per printer."""
import pytest

from print_queue_feed import COMMANDS, QUEUE_COMMAND_EVENT, QUEUE_EVENT, QueueFeed, combined_queue, command_for, command_payload, parse_snapshot, queue_tasks

REVISION = "0123456789abcdef0123456789abcdef"


def snapshot(**changes):
    data = {
        "printer": "A1", "serial": "039test", "model": "a1", "status": "waiting_for_you", "paused": False, "revision": REVISION,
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
    assert parsed["revision"] == REVISION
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
    assert command_payload("039test", "confirm_ready", REVISION) == {"serial": "039TEST", "action": "confirm_ready", "revision": REVISION}
    assert "use_loaded" in COMMANDS and "maintenance_done" in COMMANDS
    with pytest.raises(ValueError):
        command_payload("039TEST", "print_now", REVISION)


@pytest.mark.parametrize("revision", [None, "", 5, True, "abc", "0123456789ABCDEF", "g" * 32, "0" * 65, ["0" * 32], REVISION + "\n"])
def test_a_missing_or_malformed_revision_is_dropped_and_no_command_can_be_built(revision):
    parsed = parse_snapshot(snapshot(revision=revision))
    assert parsed["revision"] is None
    with pytest.raises(ValueError, match="needs the revision"):
        command_payload("039TEST", "confirm_ready", revision)
    for action in COMMANDS:
        with pytest.raises(ValueError, match="did not say which view"):
            command_for(parsed, "039TEST", action)


def test_a_snapshot_from_a_printer_service_without_revisions_cannot_be_answered():
    data = snapshot()
    del data["revision"]
    parsed = parse_snapshot(data)
    assert parsed["status"] == "waiting_for_you" and parsed["revision"] is None
    with pytest.raises(ValueError):
        command_for(parsed, "039TEST", "confirm_ready")
    with pytest.raises(ValueError, match="not published"):
        command_for(None, "039TEST", "pause")


def test_a_command_names_the_snapshot_held_when_it_is_sent():
    feed = QueueFeed()
    feed.receive(snapshot())
    assert command_for(feed.snapshot("039TEST"), "039test", "confirm_ready")["revision"] == REVISION
    newer = "f" * 32
    feed.receive(snapshot(revision=newer, status="needs_attention"))
    assert command_for(feed.snapshot("039TEST"), "039test", "retry") == {"serial": "039TEST", "action": "retry", "revision": newer}
    # A later snapshot without a revision replaces the answerable one; the old revision is not reused.
    feed.receive(snapshot(revision=None))
    with pytest.raises(ValueError):
        command_for(feed.snapshot("039TEST"), "039test", "confirm_ready")


def parsed(**changes):
    return parse_snapshot(snapshot(**changes))


def test_the_job_list_and_printer_name_are_kept_bounded():
    jobs = [{"id": "a", "name": "Bracket", "project": "Shelf", "quantity": 3, "completed": 1, "state": "awaiting_setup", "secret": "x"},
            {"id": "b", "name": "Hook", "project": None, "quantity": 1, "completed": 0, "state": "made_up"}, {"name": 5}, "junk"]
    result = parsed(job_list=jobs)
    assert result["printer"] == "A1"
    assert result["job_list"] == [
        {"name": "Bracket", "project": "Shelf", "quantity": 3, "completed": 1, "copies_remaining": 2, "state": "awaiting_setup"},
        {"name": "Hook", "project": None, "quantity": 1, "completed": 0, "copies_remaining": 1, "state": None}]
    assert len(parsed(job_list=[{"name": f"J{n}", "quantity": 1, "completed": 0} for n in range(80)])["job_list"]) == 50
    assert parsed(job_list="none")["job_list"] == []
    # A service that does not name the printer falls back to the serial.
    assert parsed(printer=None)["printer"] == "039TEST"


def test_tasks_spell_out_what_each_printer_is_waiting_for():
    a1 = parsed()
    x2d = parsed(serial="20ptest", printer="X2D", status="needs_attention", steps=[], maintenance_due=["Clean the nozzle area"],
                 current={"id": "z", "name": "Box", "copy": 1, "quantity": 1, "detail": "The print may or may not have started."})
    idle = parsed(serial="ZZZ", printer="Mini", status="empty", current=None, steps=[], maintenance_due=[])
    tasks = queue_tasks([x2d, idle, a1])
    assert [task["summary"] for task in tasks] == [
        "A1: Clear the bed.", "A1: Load White PETG HF.",
        "X2D: The print may or may not have started.", "X2D: Clean the nozzle area"]
    assert [task["kind"] for task in tasks] == ["setup", "setup", "attention", "maintenance"]
    assert "Bracket (copy 1 of 3)" in tasks[0]["description"] and "Print queue ready" in tasks[0]["description"]
    assert "retry job or skip job" in tasks[2]["description"]
    # While a printer waits for the person its due maintenance is already a setup step, so it is not listed twice.
    assert all(task["kind"] != "maintenance" for task in tasks if task["printer"] == "A1")
    assert len({task["uid"] for task in tasks}) == 4


def test_a_task_keeps_its_uid_until_the_queue_asks_for_something_else():
    first = queue_tasks([parsed()])
    again = queue_tasks([parsed(revision="f" * 32, jobs=9)])
    assert [task["uid"] for task in first] == [task["uid"] for task in again]
    other_printer = queue_tasks([parsed(serial="OTHER")])
    assert {task["uid"] for task in first}.isdisjoint(task["uid"] for task in other_printer)
    assert queue_tasks([parsed(steps=["Clear the bed.", "Clear the bed."])])[0]["summary"] == "A1: Clear the bed."
    assert len(queue_tasks([parsed(steps=["Clear the bed.", "Clear the bed."])])) == 1
    assert queue_tasks([]) == []
    assert [(task["kind"], task["summary"]) for task in queue_tasks([parsed(status="printing")])] == [("maintenance", "A1: Wash the build plate")]


def test_the_combined_queue_lists_every_printers_jobs_in_order():
    a1 = parsed(job_list=[{"name": "Bracket", "project": "Shelf", "quantity": 3, "completed": 0, "state": "awaiting_setup"}, {"name": "Hook", "quantity": 1, "completed": 0, "state": "queued"}])
    x2d = parsed(serial="20ptest", printer="X2D", status="printing", jobs=1, copies_remaining=2, printer_state="RUNNING",
                 job_list=[{"name": "Box", "quantity": 2, "completed": 0, "state": "printing"}], current={"name": "Box", "copy": 1, "quantity": 2})
    combined = combined_queue([x2d, a1])
    assert combined["copies_remaining"] == 6
    assert [(job["printer"], job["position"], job["name"], job["copies_remaining"], job["state"]) for job in combined["jobs"]] == [
        ("A1", 1, "Bracket", 3, "awaiting_setup"), ("A1", 2, "Hook", 1, "queued"), ("X2D", 1, "Box", 2, "printing")]
    assert [(row["printer"], row["status"], row["printer_state"], row["current_job"]) for row in combined["printers"]] == [
        ("A1", "waiting_for_you", None, "Bracket"), ("X2D", "printing", "running", "Box")]
    assert combined["waiting_for_you"] == ["A1"]
    assert combined_queue([]) == {"copies_remaining": 0, "jobs": [], "printers": [], "waiting_for_you": []}


def test_the_feed_lists_every_printer_and_tells_all_printer_listeners():
    feed = QueueFeed()
    calls = []
    remove = feed.listen_all(lambda: calls.append(len(feed.snapshots())))
    feed.receive(snapshot())
    feed.receive(snapshot(serial="OTHER"))
    feed.receive({"serial": "BAD"})
    assert calls == [1, 2]
    assert sorted(entry["serial"] for entry in feed.snapshots()) == ["039TEST", "OTHER"]
    remove()
    feed.receive(snapshot(status="printing"))
    assert calls == [1, 2]
