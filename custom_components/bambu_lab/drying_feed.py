"""AMS drying snapshots published by the printer service, kept per printer.

The printer service (bambu-printer-mcp) runs automatic drying for each AMS 2 Pro
and AMS HT. It publishes what each unit is doing as a Home Assistant event and
listens for command events; this module only remembers the latest snapshot and
shapes commands. It has no Home Assistant imports so it can be tested alone.

A setting changed here is a request: the printer service checks it against its
own limits and against the loaded filaments before it heats anything.
"""
from __future__ import annotations

import time
from typing import Any, Callable

DRYING_EVENT = "bambu_lab_ams_drying"
DRYING_COMMAND_EVENT = "bambu_lab_ams_drying_command"

MODES = ("off", "full", "keep_dry")
PHASES = ("idle", "heating", "cooling", "manual", "suspended")
DESICCANT_STATES = ("ok", "replace", "verifying")

# The printer service's own limits for each setting.
SETTINGS = {
    "setpoint_gm3": (1.0, 15.0),
    "hysteresis_gm3": (0.1, 3.0),
    "keep_dry_temp_c": (45, 85),
    "keep_dry_max_hours": (1, 12),
}

# The printer service publishes at least every five minutes while it runs. A snapshot older than this is
# from a service that has stopped, so its units are shown as unavailable rather than as current.
STALE_AFTER = 15 * 60

_TEXT_LIMIT = 500
_UNIT_LIMIT = 8
_TASK_ID_CHARS = set("abcdefghijklmnopqrstuvwxyz0123456789-")


def _text(value: Any) -> str | None:
    return value[:_TEXT_LIMIT] if isinstance(value, str) and value else None


def _number(value: Any, low: float = -100.0, high: float = 1000.0) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if low <= value <= high else None


def _ams_id(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and (0 <= value <= 3 or 128 <= value <= 135) else None


def _config(value: Any) -> dict[str, Any]:
    config = value if isinstance(value, dict) else {}
    parsed: dict[str, Any] = {"mode": config.get("mode") if config.get("mode") in MODES else None}
    for key, (low, high) in SETTINGS.items():
        parsed[key] = _number(config.get(key), low, high)
    return parsed


def _dict(value: Any, keys: tuple[str, ...]) -> dict[str, Any] | None:
    """A small nested record, keeping only plain values for the named keys."""
    if not isinstance(value, dict):
        return None
    return {key: value.get(key) for key in keys if isinstance(value.get(key), (str, int, float, bool)) or value.get(key) is None}


def _unit(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict) or _ams_id(value.get("ams_id")) is None:
        return None
    materials = value.get("materials") if isinstance(value.get("materials"), list) else []
    return {
        "ams_id": value["ams_id"],
        "name": _text(value.get("name")) or f"AMS {value['ams_id']}",
        "model": _text(value.get("model")),
        "humidity": _number(value.get("humidity"), 0, 100),
        "temperature": _number(value.get("temperature"), -40, 120),
        "absolute_humidity": _number(value.get("absolute_humidity"), 0, 200),
        "remaining_minutes": _number(value.get("remaining_minutes"), 0, 100000),
        "config": _config(value.get("config")),
        "phase": value.get("phase") if value.get("phase") in PHASES else "idle",
        "reason": _text(value.get("reason")),
        "heating": _dict(value.get("heating"), ("kind", "temp", "hours", "started_at")),
        "materials": [item[:_TEXT_LIMIT] for item in materials[:8] if isinstance(item, str)],
        "keep_dry_max_temp": _number(value.get("keep_dry_max_temp"), 0, 120),
        "full_dry": _dict(value.get("full_dry"), ("temp", "hours")),
        "last_run": _dict(value.get("last_run"), ("kind", "started_at", "ended_at", "cooled_at", "ah_before", "ah_after", "held_hours")),
        "runs": int(_number(value.get("runs"), 0, 100000) or 0),
        "typical_dry_hours": _number(value.get("typical_dry_hours"), 0, 100000),
        "desiccant": value.get("desiccant") if value.get("desiccant") in DESICCANT_STATES else "ok",
        "desiccant_note": _text(value.get("desiccant_note")),
    }


def _task(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    task_id, summary = value.get("id"), _text(value.get("summary"))
    if not isinstance(task_id, str) or not 0 < len(task_id) <= 32 or not set(task_id) <= _TASK_ID_CHARS or summary is None:
        return None
    return {"id": task_id, "ams_id": _ams_id(value.get("ams_id")), "kind": _text(value.get("kind")), "summary": summary,
            "description": _text(value.get("description")) or ""}


def parse_snapshot(data: Any) -> dict[str, Any] | None:
    """Keep only the fields the entities show; anything malformed is dropped."""
    if not isinstance(data, dict) or not isinstance(data.get("serial"), str) or not data["serial"]:
        return None
    units = [unit for unit in map(_unit, data.get("units") if isinstance(data.get("units"), list) else []) if unit][:_UNIT_LIMIT]
    tasks = [task for task in map(_task, data.get("tasks") if isinstance(data.get("tasks"), list) else []) if task]
    serial = data["serial"].upper()
    return {"serial": serial, "printer": _text(data.get("printer")) or serial, "units": units, "tasks": tasks}


def configure_payload(serial: str, ams_id: int, **changes: Any) -> dict[str, Any]:
    """A request to change one AMS's drying settings. Values outside the service's limits are refused here."""
    config: dict[str, Any] = {}
    for key, value in changes.items():
        if key == "mode":
            if value not in MODES:
                raise ValueError(f"Unknown drying mode: {value}")
        elif key in SETTINGS:
            low, high = SETTINGS[key]
            if _number(value, low, high) is None:
                raise ValueError(f"{key} must be between {low} and {high}")
            value = int(value) if isinstance(low, int) else round(float(value), 1)
        else:
            raise ValueError(f"Unknown drying setting: {key}")
        config[key] = value
    if not config:
        raise ValueError("Nothing to change")
    return {"serial": serial.upper(), "ams_id": ams_id, "action": "configure", "config": config}


def verify_payload(serial: str, task_id: str) -> dict[str, str]:
    """The person ticked a drying task: the printer service checks it is really done."""
    return {"serial": serial.upper(), "action": "verify_task", "task_id": task_id}


def drying_tasks(snapshots: list[dict[str, Any]]) -> list[dict[str, str]]:
    """The drying tasks of every printer, in printer order. A task's uid stays the same while it is asked for."""
    tasks = []
    for snapshot in sorted(snapshots, key=lambda entry: (entry["printer"].lower(), entry["serial"])):
        for task in snapshot["tasks"]:
            tasks.append({"uid": f"drying-{snapshot['serial'].lower()}-{task['id']}", "serial": snapshot["serial"], "printer": snapshot["printer"],
                          "kind": "drying", "task_id": task["id"], "summary": task["summary"], "description": task["description"]})
    return tasks


class DryingFeed:
    """Latest drying snapshot for each printer serial, with change listeners."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._snapshots: dict[str, dict[str, Any]] = {}
        self._received: dict[str, float] = {}
        self._listeners: dict[str, list[Callable[[], None]]] = {}
        self._all: list[Callable[[], None]] = []
        self._clock = clock

    def snapshot(self, serial: str) -> dict[str, Any] | None:
        return self._snapshots.get(serial.upper())

    def expire(self) -> None:
        """Forget snapshots the service has not renewed in time, and tell listeners so entities go unavailable."""
        now = self._clock()
        for serial in [serial for serial, at in self._received.items() if now - at > STALE_AFTER]:
            del self._snapshots[serial], self._received[serial]
            for listener in [*self._listeners.get(serial, []), *self._all]:
                listener()

    def snapshots(self) -> list[dict[str, Any]]:
        return list(self._snapshots.values())

    def unit(self, serial: str, ams_id: int) -> dict[str, Any] | None:
        snapshot = self.snapshot(serial)
        return next((unit for unit in snapshot["units"] if unit["ams_id"] == ams_id), None) if snapshot else None

    def receive(self, data: Any) -> bool:
        snapshot = parse_snapshot(data)
        if snapshot is None:
            return False
        self._snapshots[snapshot["serial"]] = snapshot
        self._received[snapshot["serial"]] = self._clock()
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

    def listen_all(self, listener: Callable[[], None]) -> Callable[[], None]:
        self._all.append(listener)

        def remove() -> None:
            if listener in self._all:
                self._all.remove(listener)
        return remove
