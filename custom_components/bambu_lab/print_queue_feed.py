"""Print queue snapshots published by the printer service, kept per printer.

The printer service (bambu-printer-mcp) owns the queue. It publishes each
printer's queue as a Home Assistant event and listens for command events; this
module only remembers the latest snapshot and shapes commands. It has no Home
Assistant imports so it can be tested alone.

A command asks the queue to carry on. It never starts a print by itself: the
printer service still runs its own fresh printer checks.
"""
from __future__ import annotations

from typing import Any, Callable

QUEUE_EVENT = "bambu_lab_print_queue"
QUEUE_COMMAND_EVENT = "bambu_lab_print_queue_command"

STATUSES = ("empty", "printer_busy", "paused", "waiting_for_printer", "waiting_for_you", "starting", "printing", "needs_attention")
COMMANDS = ("confirm_ready", "use_loaded", "pause", "resume", "skip", "retry", "mark_started", "mark_printed", "maintenance_done")

_TEXT_LIMIT = 500
_LIST_LIMIT = 20


def _text(value: Any) -> str | None:
    return value[:_TEXT_LIMIT] if isinstance(value, str) and value else None


def _texts(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item[:_TEXT_LIMIT] for item in value[:_LIST_LIMIT] if isinstance(item, str)]


def _state(value: Any) -> str | None:
    """The printer's own reported state (RUNNING, IDLE, ...), lower case, or None."""
    return value.lower() if isinstance(value, str) and 0 < len(value) <= 32 and value.replace("_", "").isalpha() else None


def _count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 100000 else 0


def parse_snapshot(data: Any) -> dict[str, Any] | None:
    """Keep only the fields the entities show; anything malformed is dropped."""
    if not isinstance(data, dict) or not isinstance(data.get("serial"), str) or data.get("status") not in STATUSES:
        return None
    current = data.get("current") if isinstance(data.get("current"), dict) else None
    return {
        "serial": data["serial"].upper(),
        "status": data["status"],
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
        "next": _texts(data.get("next")),
        "maintenance_due": _texts(data.get("maintenance_due")),
    }


def command_payload(serial: str, action: str) -> dict[str, str]:
    if action not in COMMANDS:
        raise ValueError(f"Unknown print queue command: {action}")
    return {"serial": serial.upper(), "action": action}


class QueueFeed:
    """Latest queue snapshot for each printer serial, with change listeners."""

    def __init__(self) -> None:
        self._snapshots: dict[str, dict[str, Any]] = {}
        self._listeners: dict[str, list[Callable[[], None]]] = {}

    def snapshot(self, serial: str) -> dict[str, Any] | None:
        return self._snapshots.get(serial.upper())

    def receive(self, data: Any) -> bool:
        snapshot = parse_snapshot(data)
        if snapshot is None:
            return False
        self._snapshots[snapshot["serial"]] = snapshot
        for listener in list(self._listeners.get(snapshot["serial"], [])):
            listener()
        return True

    def listen(self, serial: str, listener: Callable[[], None]) -> Callable[[], None]:
        listeners = self._listeners.setdefault(serial.upper(), [])
        listeners.append(listener)

        def remove() -> None:
            if listener in listeners:
                listeners.remove(listener)
        return remove
