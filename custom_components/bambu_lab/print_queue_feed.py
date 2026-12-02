"""Print queue snapshots published by the printer service, kept per printer.

The printer service (bambu-printer-mcp) owns the queue. It publishes each
printer's queue as a Home Assistant event and listens for command events; this
module only remembers the latest snapshot and shapes commands. It has no Home
Assistant imports so it can be tested alone.

A command asks the queue to carry on. It never starts a print by itself: the
printer service still runs its own fresh printer checks.

Every snapshot carries a `revision` that names that view of the queue, and
every command sends back the revision it answers. The printer service refuses
a command whose revision is missing or is not the current view, so a press on
something out of date does nothing.
"""
from __future__ import annotations

import hashlib
import re
from typing import Any, Callable

QUEUE_EVENT = "bambu_lab_print_queue"
QUEUE_COMMAND_EVENT = "bambu_lab_print_queue_command"

STATUSES = ("empty", "printer_busy", "paused", "waiting_for_printer", "waiting_for_you", "starting", "printing", "needs_attention")
COMMANDS = ("confirm_ready", "use_loaded", "pause", "resume", "skip", "retry", "mark_started", "mark_printed", "maintenance_done")

_REVISION = re.compile(r"[0-9a-f]{16,64}")
_TEXT_LIMIT = 500
_LIST_LIMIT = 20
_JOB_LIMIT = 50
JOB_STATES = ("queued", "awaiting_setup", "starting", "printing", "needs_attention")


def _text(value: Any) -> str | None:
    return value[:_TEXT_LIMIT] if isinstance(value, str) and value else None


def _texts(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item[:_TEXT_LIMIT] for item in value[:_LIST_LIMIT] if isinstance(item, str)]


def _state(value: Any) -> str | None:
    """The printer's own reported state (RUNNING, IDLE, ...), lower case, or None."""
    return value.lower() if isinstance(value, str) and 0 < len(value) <= 32 and value.replace("_", "").isalpha() else None


def _revision(value: Any) -> str | None:
    """The printer service's name for one view of the queue, or None when absent or malformed."""
    return value if isinstance(value, str) and _REVISION.fullmatch(value) else None


def _count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 100000 else 0


def _jobs(value: Any) -> list[dict[str, Any]]:
    """Every queued job in order: name, project, copies wanted and printed, and state."""
    if not isinstance(value, list):
        return []
    jobs = []
    for item in value[:_JOB_LIMIT]:
        if not isinstance(item, dict) or _text(item.get("name")) is None:
            continue
        quantity, completed = _count(item.get("quantity")), _count(item.get("completed"))
        jobs.append({
            "name": _text(item.get("name")),
            "project": _text(item.get("project")),
            "quantity": quantity,
            "completed": completed,
            "copies_remaining": max(0, quantity - completed),
            "state": item.get("state") if item.get("state") in JOB_STATES else None,
        })
    return jobs


def parse_snapshot(data: Any) -> dict[str, Any] | None:
    """Keep only the fields the entities show; anything malformed is dropped."""
    if not isinstance(data, dict) or not isinstance(data.get("serial"), str) or data.get("status") not in STATUSES:
        return None
    current = data.get("current") if isinstance(data.get("current"), dict) else None
    return {
        "serial": data["serial"].upper(),
        "printer": _text(data.get("printer")) or data["serial"].upper()[:_TEXT_LIMIT],
        "status": data["status"],
        "revision": _revision(data.get("revision")),
        "printer_state": _state(data.get("printer_state")),
        "paused": data.get("paused") is True,
        "jobs": _count(data.get("jobs")),
        "copies_remaining": _count(data.get("copies_remaining")),
        "current": None if current is None else {
            "id": _text(current.get("id")),
            "name": _text(current.get("name")),
            "project": _text(current.get("project")),
            "copy": _count(current.get("copy")),
            "quantity": _count(current.get("quantity")),
            "detail": _text(current.get("detail")),
        },
        "steps": _texts(data.get("steps")),
        "job_list": _jobs(data.get("job_list")),
        "next": _texts(data.get("next")),
        "maintenance_due": _texts(data.get("maintenance_due")),
    }


def command_payload(serial: str, action: str, revision: Any) -> dict[str, str]:
    """A command bound to the queue view it answers. There is no command without one."""
    if action not in COMMANDS:
        raise ValueError(f"Unknown print queue command: {action}")
    if _revision(revision) is None:
        raise ValueError("A print queue command needs the revision of the queue snapshot it answers")
    return {"serial": serial.upper(), "action": action, "revision": revision}


def command_for(snapshot: dict[str, Any] | None, serial: str, action: str) -> dict[str, str]:
    """The command for the snapshot currently held, or a ValueError saying why none can be sent."""
    if snapshot is None:
        raise ValueError("The printer service has not published this printer's queue yet")
    if snapshot["revision"] is None:
        raise ValueError("The printer service did not say which view of the queue this is; update it before using the queue buttons")
    return command_payload(serial, action, snapshot["revision"])


def _task_uid(serial: str, kind: str, text: str, job: str = "") -> str:
    return hashlib.sha256(f"{serial}\n{kind}\n{text}\n{job}".encode()).hexdigest()[:16]


def queue_tasks(snapshots: list[dict[str, Any]]) -> list[dict[str, str]]:
    """What the person has to do across every printer's queue, in printer order.

    A printer waiting for the person gives one task per setup step, a queue that stopped gives one
    task saying why, and maintenance that is due gives one task each (while a printer is waiting for
    the person, due maintenance is already among its setup steps). Each task's uid stays the same
    for as long as that printer asks for exactly that thing. A setup step's uid also names the job and
    copy it is for, so a tick made for one job never counts towards the next, even when the step reads
    the same.
    """
    tasks: list[dict[str, str]] = []

    def add(snapshot: dict[str, Any], kind: str, text: str, description: str) -> None:
        current = snapshot["current"] or {}
        uid = _task_uid(snapshot["serial"], kind, text, f"{current.get('id')}/{current.get('copy')}" if kind == "setup" else "")
        if all(task["uid"] != uid for task in tasks):
            tasks.append({"uid": uid, "serial": snapshot["serial"], "printer": snapshot["printer"], "kind": kind, "text": text,
                          "summary": f"{snapshot['printer']}: {text}"[:_TEXT_LIMIT], "description": description[:_TEXT_LIMIT]})

    for snapshot in sorted(snapshots, key=lambda entry: (entry["printer"].lower(), entry["serial"])):
        current = snapshot["current"] or {}
        job = current.get("name") or "the next print"
        if (current.get("quantity") or 0) > 1:
            job = f"{job} (copy {current.get('copy')} of {current.get('quantity')})"
        if snapshot["status"] == "waiting_for_you":
            for step in snapshot["steps"]:
                add(snapshot, "setup", step, f"To print {job}. When every step for {snapshot['printer']} is done, press its Print queue ready button.")
        elif snapshot["status"] == "needs_attention":
            add(snapshot, "attention", current.get("detail") or "The queue stopped and needs a decision.",
                f"About {job}. Check the printer, then use retry job or skip job for {snapshot['printer']}.")
        if snapshot["status"] != "waiting_for_you":
            for title in snapshot["maintenance_due"]:
                add(snapshot, "maintenance", title, f"Maintenance due on {snapshot['printer']}. Press its Print queue maintenance done button afterwards.")
    return tasks


TASK_CHECK_EVENT = "bambu_lab_print_queue_task_check"
TASK_OUTCOMES = ("done", "not_done", "person", "gone")


def verify_payload(snapshot: dict[str, Any] | None, task: dict[str, str], all_ticked: bool) -> dict[str, Any]:
    """The person ticked a queue task: the printer service checks it against the printer.

    When that tick completes every setup step for the printer, `all_ticked` asks the service to treat it
    as the Ready button, bound to the view of the queue the ticks were made on.
    """
    return {"serial": task["serial"], "action": "verify_task", "kind": task["kind"], "text": task["text"], "uid": task["uid"],
            "revision": snapshot["revision"] if snapshot else None, "all_ticked": all_ticked}


def parse_task_check(data: Any) -> dict[str, Any] | None:
    """What the printer service found when it checked a ticked task."""
    if not isinstance(data, dict) or not isinstance(data.get("uid"), str) or data.get("outcome") not in TASK_OUTCOMES:
        return None
    return {"uid": data["uid"], "outcome": data["outcome"], "detail": _text(data.get("detail"))}


def combined_queue(snapshots: list[dict[str, Any]]) -> dict[str, Any]:
    """Every printer's queue as one list: printers in name order, each printer's jobs in its own order."""
    ordered = sorted(snapshots, key=lambda entry: (entry["printer"].lower(), entry["serial"]))
    jobs = [{"printer": snapshot["printer"], "position": position, "name": job["name"], "project": job["project"],
             "copies_remaining": job["copies_remaining"], "quantity": job["quantity"], "state": job["state"]}
            for snapshot in ordered for position, job in enumerate(snapshot["job_list"], start=1)]
    return {
        "copies_remaining": sum(snapshot["copies_remaining"] for snapshot in ordered),
        "jobs": jobs,
        "printers": [{"printer": snapshot["printer"], "serial": snapshot["serial"], "status": snapshot["status"],
                      "printer_state": snapshot["printer_state"], "jobs": snapshot["jobs"], "copies_remaining": snapshot["copies_remaining"],
                      "current_job": (snapshot["current"] or {}).get("name")} for snapshot in ordered],
        "waiting_for_you": [snapshot["printer"] for snapshot in ordered if snapshot["status"] in ("waiting_for_you", "needs_attention")],
    }


class QueueFeed:
    """Latest queue snapshot for each printer serial, with change listeners."""

    def __init__(self) -> None:
        self._snapshots: dict[str, dict[str, Any]] = {}
        self._listeners: dict[str, list[Callable[[], None]]] = {}
        self._all: list[Callable[[], None]] = []

    def snapshot(self, serial: str) -> dict[str, Any] | None:
        return self._snapshots.get(serial.upper())

    def snapshots(self) -> list[dict[str, Any]]:
        """Every printer the service has published, whether or not Home Assistant has that printer set up."""
        return list(self._snapshots.values())

    def listen_all(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Called after any printer's snapshot changes."""
        self._all.append(listener)

        def remove() -> None:
            if listener in self._all:
                self._all.remove(listener)
        return remove

    def receive(self, data: Any) -> bool:
        snapshot = parse_snapshot(data)
        if snapshot is None:
            return False
        self._snapshots[snapshot["serial"]] = snapshot
        for listener in [*self._listeners.get(snapshot["serial"], []), *self._all]:
            listener()
        return True

    def listen(self, serial: str, listener: Callable[[], None]) -> Callable[[], None]:
        listeners = self._listeners.setdefault(serial.upper(), [])
        listeners.append(listener)

        def remove() -> None:
            if listener in listeners:
                listeners.remove(listener)
        return remove
