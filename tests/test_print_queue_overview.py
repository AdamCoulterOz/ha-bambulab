"""The all-printers to-do list and queue sensor, fed by the printer service's events."""
import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

pytest.importorskip("homeassistant")

from homeassistant.components.todo import TodoItem, TodoItemStatus, TodoListEntityFeature

from custom_components.bambu_lab.const import PLATFORMS
from custom_components.bambu_lab.print_queue_feed import QUEUE_COMMAND_EVENT, QUEUE_EVENT
from custom_components.bambu_lab.print_queue_overview import PrintQueueOverviewSensor, PrintQueueTasks, async_claim_overview
from custom_components.bambu_lab import todo as todo_platform


class FakeBus:
    def __init__(self):
        self.listeners = {}
        self.fired = []

    def async_listen(self, event_type, listener):
        self.listeners.setdefault(event_type, []).append(listener)

    def async_fire(self, event_type, data):
        self.fired.append((event_type, data))

    def publish(self, data):
        for listener in self.listeners.get(QUEUE_EVENT, []):
            listener(SimpleNamespace(data=data))


def snapshot(**changes):
    data = {"printer": "A1", "serial": "039TEST", "status": "waiting_for_you", "paused": False, "jobs": 2, "copies_remaining": 4,
            "revision": "0123456789abcdef0123456789abcdef",
            "current": {"id": "abc", "name": "Bracket", "project": "Shelf", "copy": 1, "quantity": 3, "detail": None},
            "job_list": [{"name": "Bracket", "project": "Shelf", "quantity": 3, "completed": 0, "state": "awaiting_setup"},
                         {"name": "Hook", "project": None, "quantity": 1, "completed": 0, "state": "queued"}],
            "steps": ["Clear the bed.", "Load White PETG HF."], "next": ["Hook"], "maintenance_due": []}
    data.update(changes)
    return data


def x2d(**changes):
    return snapshot(**{"printer": "X2D", "serial": "20PTEST", "status": "printing", "jobs": 1, "copies_remaining": 2, "steps": [],
                       "current": {"name": "Box", "copy": 1, "quantity": 2},
                       "job_list": [{"name": "Box", "quantity": 2, "completed": 0, "state": "printing"}], **changes})


class Entry:
    def __init__(self, entry_id):
        self.entry_id = entry_id
        self.unloads = []

    def async_on_unload(self, callback):
        self.unloads.append(callback)

    def unload(self):
        for callback in self.unloads:
            callback()


def add(entity, hass):
    entity.hass = hass
    entity.async_write_ha_state = MagicMock()
    asyncio.run(entity.async_added_to_hass())
    return entity


@pytest.fixture
def hass():
    return SimpleNamespace(data={}, bus=FakeBus())


def test_the_todo_platform_is_loaded_and_the_all_printers_entities_exist_once(hass):
    assert "todo" in [getattr(platform, "value", platform) for platform in PLATFORMS]
    first, second = Entry("one"), Entry("two")
    added = []
    asyncio.run(todo_platform.async_setup_entry(hass, first, added.extend))
    asyncio.run(todo_platform.async_setup_entry(hass, second, added.extend))
    assert len(added) == 1 and isinstance(added[0], PrintQueueTasks)
    # The owning entry sets its platforms up again once the printer reports its hardware. The list
    # must be added again then, or the integration's dead entity sweep removes it.
    asyncio.run(todo_platform.async_setup_entry(hass, first, added.extend))
    asyncio.run(todo_platform.async_setup_entry(hass, second, added.extend))
    assert len(added) == 2 and isinstance(added[1], PrintQueueTasks)
    # Sensors are claimed separately from the to-do list.
    assert async_claim_overview(hass, second, "sensor") is True
    assert async_claim_overview(hass, first, "sensor") is False
    # When the owning printer entry unloads, the next entry to load adds the list again.
    second.unload()
    assert async_claim_overview(hass, second, "todo") is False
    first.unload()
    assert async_claim_overview(hass, second, "todo") is True


def test_tasks_from_every_printer_are_listed_and_follow_the_queue(hass):
    tasks = add(PrintQueueTasks(), hass)
    assert tasks.unique_id == "bambu_lab_print_queue_tasks" and tasks.name == "3D printing tasks"
    assert tasks.supported_features == TodoListEntityFeature.UPDATE_TODO_ITEM
    assert not tasks.available and tasks.todo_items == []
    hass.bus.publish(snapshot())
    hass.bus.publish(x2d(status="needs_attention", current={"name": "Box", "copy": 1, "quantity": 2, "detail": "Check the printer."}))
    assert tasks.available
    assert [item.summary for item in tasks.todo_items] == ["A1: Clear the bed.", "A1: Load White PETG HF.", "X2D: Check the printer."]
    assert all(item.status == TodoItemStatus.NEEDS_ACTION for item in tasks.todo_items)
    assert "Print queue ready" in tasks.todo_items[0].description
    assert tasks.async_write_ha_state.call_count == 2
    # The printer starts: its setup tasks go away, the other printer's stay.
    hass.bus.publish(snapshot(status="printing", steps=[]))
    assert [item.summary for item in tasks.todo_items] == ["X2D: Check the printer."]
    # A printer Home Assistant has no entry for is still listed.
    hass.bus.publish(snapshot(serial="UNKNOWN9", printer="Mini", steps=["Clear the bed."]))
    assert "Mini: Clear the bed." in [item.summary for item in tasks.todo_items]


def test_ticking_a_task_is_remembered_here_and_sends_nothing(hass):
    tasks = add(PrintQueueTasks(), hass)
    hass.bus.publish(snapshot())
    bed = tasks.todo_items[0]
    asyncio.run(tasks.async_update_todo_item(TodoItem(uid=bed.uid, summary="Renamed by the person", status=TodoItemStatus.COMPLETED)))
    assert [(item.summary, item.status) for item in tasks.todo_items] == [
        ("A1: Clear the bed.", TodoItemStatus.COMPLETED), ("A1: Load White PETG HF.", TodoItemStatus.NEEDS_ACTION)]
    # Ticking every step is not a Ready: no command event is fired.
    asyncio.run(tasks.async_update_todo_item(TodoItem(uid=tasks.todo_items[1].uid, summary="x", status=TodoItemStatus.COMPLETED)))
    assert hass.bus.fired == [] and QUEUE_COMMAND_EVENT not in [name for name, _ in hass.bus.fired]
    # The tick survives a new snapshot that still asks for the same thing, and can be undone.
    hass.bus.publish(snapshot(revision="f" * 32))
    assert tasks.todo_items[0].status == TodoItemStatus.COMPLETED
    asyncio.run(tasks.async_update_todo_item(TodoItem(uid=bed.uid, summary="x", status=TodoItemStatus.NEEDS_ACTION)))
    assert tasks.todo_items[0].status == TodoItemStatus.NEEDS_ACTION
    # Once the queue stops asking, the tick is forgotten: the same step for the next copy starts unticked.
    asyncio.run(tasks.async_update_todo_item(TodoItem(uid=bed.uid, summary="x", status=TodoItemStatus.COMPLETED)))
    hass.bus.publish(snapshot(status="printing", steps=[]))
    hass.bus.publish(snapshot())
    assert tasks.todo_items[0].status == TodoItemStatus.NEEDS_ACTION
    # An item the list does not hold is ignored.
    asyncio.run(tasks.async_update_todo_item(TodoItem(uid="nope", summary="x", status=TodoItemStatus.COMPLETED)))
    assert len(tasks.todo_items) == 2


def test_the_overview_sensor_counts_copies_and_lists_every_job(hass):
    sensor = add(PrintQueueOverviewSensor(), hass)
    assert sensor.unique_id == "bambu_lab_print_queue_overview" and sensor.name == "3D print queue"
    assert not sensor.available and sensor.native_value is None and sensor.extra_state_attributes == {}
    hass.bus.publish(snapshot())
    hass.bus.publish(x2d())
    assert sensor.available and sensor.native_value == 6
    attributes = sensor.extra_state_attributes
    assert [(job["printer"], job["position"], job["name"]) for job in attributes["jobs"]] == [("A1", 1, "Bracket"), ("A1", 2, "Hook"), ("X2D", 1, "Box")]
    assert [row["status"] for row in attributes["printers"]] == ["waiting_for_you", "printing"]
    assert attributes["waiting_for_you"] == ["A1"]


def test_entities_added_after_snapshots_arrived_show_them_at_once(hass):
    early = add(PrintQueueOverviewSensor(), hass)
    hass.bus.publish(snapshot())
    late = add(PrintQueueTasks(), hass)
    assert early.native_value == 4
    assert [item.summary for item in late.todo_items] == ["A1: Clear the bed.", "A1: Load White PETG HF."]
    late.async_write_ha_state.assert_not_called()
