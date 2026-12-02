"""Every printer's print queue together: one to-do list and one sensor.

These are not tied to a printer. They show whatever the printer service has
published, for every printer it knows, and belong to no device. The to-do
list spells out what the person has to do next on each printer; the sensor
lists every queued job. AMS drying tasks (replace the desiccant, check a
unit that stopped) join the same list. Ticking a task asks the printer service
to check that it is really done.
"""
from __future__ import annotations

from homeassistant.components.sensor import SensorEntity
from homeassistant.components.todo import TodoItem, TodoItemStatus, TodoListEntity, TodoListEntityFeature
from homeassistant.core import Event, HomeAssistant, callback

from .const import DOMAIN
from .drying import async_drying_feed
from .drying_feed import DRYING_COMMAND_EVENT, DryingFeed, drying_tasks
from .drying_feed import verify_payload as drying_verify_payload
from .print_queue import async_queue_feed
from .print_queue_feed import QUEUE_COMMAND_EVENT, TASK_CHECK_EVENT, QueueFeed, combined_queue, parse_task_check, queue_tasks, verify_payload

_OWNER_KEY = f"{DOMAIN}_print_queue_overview_owner"


@callback
def async_claim_overview(hass: HomeAssistant, entry, platform: str) -> bool:
    """True for the one printer entry that adds a platform's all-printers entity.

    Every printer entry sets up the same platforms, and the all-printers entities must exist once.
    The first entry to ask adds them; when it unloads, the claim is released for the next (re)load.
    The owner asking again gets them again: a printer entry sets its platforms up a second time
    when the printer reports its hardware, and an entity not added again then is removed as dead.
    """
    owners = hass.data.setdefault(_OWNER_KEY, {})
    if platform in owners:
        return owners[platform] == entry.entry_id
    owners[platform] = entry.entry_id

    def release() -> None:
        if owners.get(platform) == entry.entry_id:
            owners.pop(platform)
    entry.async_on_unload(release)
    return True


class _OverviewEntity:
    _attr_should_poll = False
    _attr_has_entity_name = False
    _feed: QueueFeed | None = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._feed = async_queue_feed(self.hass)
        self.async_on_remove(self._feed.listen_all(self._changed))
        self._changed(write=False)

    @property
    def available(self) -> bool:
        return self._feed is not None and bool(self._feed.snapshots())

    @callback
    def _changed(self, write: bool = True) -> None:
        self._refresh(self._feed.snapshots() if self._feed else [])
        if write:
            self.async_write_ha_state()

    def _refresh(self, snapshots) -> None:
        raise NotImplementedError


class PrintQueueTasks(_OverviewEntity, TodoListEntity):
    """What the person has to do for the print queues and AMS drying, across every printer.

    Ticking a task asks the printer service to check it is really done: a filament step is checked
    against what is loaded, a maintenance task is marked done, and a drying task starts the check that
    the AMS dries out again. When a check finds it is not done, the task is unticked with the reason.
    Ticking every setup step for a printer counts as its Ready button, with all of that button's checks.
    """

    _attr_name = "3D printing tasks"
    _attr_icon = "mdi:printer-3d-nozzle-alert-outline"
    _attr_unique_id = f"{DOMAIN}_print_queue_tasks"
    _attr_supported_features = TodoListEntityFeature.UPDATE_TODO_ITEM

    def __init__(self) -> None:
        self._attr_todo_items = []
        self._tasks: list[dict[str, str]] = []
        self._ticked: set[str] = set()
        self._notes: dict[str, str] = {}
        self._drying: DryingFeed | None = None

    async def async_added_to_hass(self) -> None:
        self._drying = async_drying_feed(self.hass)
        self.async_on_remove(self._drying.listen_all(self._changed))
        self.async_on_remove(self.hass.bus.async_listen(TASK_CHECK_EVENT, self._checked))
        await super().async_added_to_hass()

    @property
    def available(self) -> bool:
        return super().available or (self._drying is not None and bool(self._drying.snapshots()))

    def _refresh(self, snapshots) -> None:
        self._tasks = queue_tasks(snapshots) + drying_tasks(self._drying.snapshots() if self._drying else [])
        # A tick, and a note on why a check failed, last only while the same thing is still asked for.
        uids = {task["uid"] for task in self._tasks}
        self._ticked &= uids
        self._notes = {uid: note for uid, note in self._notes.items() if uid in uids}
        self._attr_todo_items = [
            TodoItem(uid=task["uid"], summary=task["summary"],
                     description=f"Not done yet: {self._notes[task['uid']]}\n\n{task['description']}" if task["uid"] in self._notes else task["description"],
                     status=TodoItemStatus.COMPLETED if task["uid"] in self._ticked else TodoItemStatus.NEEDS_ACTION)
            for task in self._tasks
        ]

    async def async_update_todo_item(self, item: TodoItem) -> None:
        """Tick or untick a task. The wording is the service's and is not changed; a tick is sent to be checked."""
        task = next((task for task in self._tasks if task["uid"] == item.uid), None)
        if task is None:
            return
        if item.status != TodoItemStatus.COMPLETED:
            self._ticked.discard(task["uid"])
            self._changed()
            return
        if task["uid"] in self._ticked:
            return
        self._ticked.add(task["uid"])
        self._notes.pop(task["uid"], None)
        if task["kind"] == "drying":
            self.hass.bus.async_fire(DRYING_COMMAND_EVENT, drying_verify_payload(task["serial"], task["task_id"]))
        else:
            setup = [entry["uid"] for entry in self._tasks if entry["serial"] == task["serial"] and entry["kind"] == "setup"]
            all_ticked = task["kind"] == "setup" and all(uid in self._ticked for uid in setup)
            snapshot = self._feed.snapshot(task["serial"]) if self._feed else None
            self.hass.bus.async_fire(QUEUE_COMMAND_EVENT, verify_payload(snapshot, task, all_ticked))
        self._changed()

    @callback
    def _checked(self, event: Event) -> None:
        """The printer service's answer to a tick: a task it found not done is unticked, with the reason."""
        check = parse_task_check(event.data)
        if check is None or check["outcome"] != "not_done" or all(task["uid"] != check["uid"] for task in self._tasks):
            return
        self._ticked.discard(check["uid"])
        self._notes[check["uid"]] = check["detail"] or "the printer does not show it done."
        self._changed()


class PrintQueueOverviewSensor(_OverviewEntity, SensorEntity):
    """Copies still to print on every printer, with every queued job as attributes."""

    _attr_name = "3D print queue"
    _attr_icon = "mdi:tray-full"
    _attr_unique_id = f"{DOMAIN}_print_queue_overview"
    _attr_native_unit_of_measurement = "copies"

    def __init__(self) -> None:
        self._combined: dict | None = None

    def _refresh(self, snapshots) -> None:
        self._combined = combined_queue(snapshots) if snapshots else None

    @property
    def native_value(self):
        return self._combined["copies_remaining"] if self._combined else None

    @property
    def extra_state_attributes(self):
        if not self._combined:
            return {}
        return {key: self._combined[key] for key in ("jobs", "printers", "waiting_for_you")}
