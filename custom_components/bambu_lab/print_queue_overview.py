"""Every printer's print queue together: one to-do list and one sensor.

These are not tied to a printer. They show whatever the printer service has
published, for every printer it knows, and belong to no device. The to-do
list spells out what the person has to do next on each printer; the sensor
lists every queued job. Neither sends anything: ticking a task only records
it here, and the queue still waits for its Ready button.
"""
from __future__ import annotations

from homeassistant.components.sensor import SensorEntity
from homeassistant.components.todo import TodoItem, TodoItemStatus, TodoListEntity, TodoListEntityFeature
from homeassistant.core import HomeAssistant, callback

from .const import DOMAIN
from .print_queue import async_queue_feed
from .print_queue_feed import QueueFeed, combined_queue, queue_tasks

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
    """What the person has to do for the print queues, across every printer."""

    _attr_name = "3D printing tasks"
    _attr_icon = "mdi:printer-3d-nozzle-alert-outline"
    _attr_unique_id = f"{DOMAIN}_print_queue_tasks"
    _attr_supported_features = TodoListEntityFeature.UPDATE_TODO_ITEM

    def __init__(self) -> None:
        self._attr_todo_items = []
        self._tasks: list[dict[str, str]] = []
        self._ticked: set[str] = set()

    def _refresh(self, snapshots) -> None:
        self._tasks = queue_tasks(snapshots)
        # A tick lasts only while the queue still asks for that same thing.
        self._ticked &= {task["uid"] for task in self._tasks}
        self._attr_todo_items = [
            TodoItem(uid=task["uid"], summary=task["summary"], description=task["description"],
                     status=TodoItemStatus.COMPLETED if task["uid"] in self._ticked else TodoItemStatus.NEEDS_ACTION)
            for task in self._tasks
        ]

    async def async_update_todo_item(self, item: TodoItem) -> None:
        """Tick or untick a task. The wording is the queue's and is not changed, and nothing is sent to it."""
        if item.uid is None or all(task["uid"] != item.uid for task in self._tasks):
            return
        if item.status == TodoItemStatus.COMPLETED:
            self._ticked.add(item.uid)
        else:
            self._ticked.discard(item.uid)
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
