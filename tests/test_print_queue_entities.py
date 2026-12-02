"""Print queue entities: fed by the printer service's events, answered with command events."""
import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

pytest.importorskip("homeassistant")

from homeassistant.exceptions import HomeAssistantError

from custom_components.bambu_lab.print_queue import PrintQueueSensor, async_queue_feed, queue_buttons
from custom_components.bambu_lab.print_queue_feed import QUEUE_COMMAND_EVENT, QUEUE_EVENT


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


REVISION = "0123456789abcdef0123456789abcdef"


def snapshot(**changes):
    data = {"serial": "039TEST", "status": "waiting_for_you", "paused": False, "jobs": 2, "copies_remaining": 4, "revision": REVISION,
            "current": {"id": "abc", "name": "Bracket", "project": "Shelf", "copy": 1, "quantity": 3, "detail": None},
            "steps": ["Clear the bed."], "next": ["Hook"], "maintenance_due": []}
    data.update(changes)
    return data


def add(entity, hass):
    entity.hass = hass
    entity.async_write_ha_state = MagicMock()
    asyncio.run(entity.async_added_to_hass())
    return entity


@pytest.fixture
def hass():
    return SimpleNamespace(data={}, bus=FakeBus())


@pytest.fixture
def entry():
    return SimpleNamespace(data={"serial": "039test"})


def test_one_feed_listens_once_for_every_printer(hass):
    assert async_queue_feed(hass) is async_queue_feed(hass)
    assert len(hass.bus.listeners[QUEUE_EVENT]) == 1


def test_sensor_is_unavailable_until_the_service_publishes_then_shows_the_queue(hass, entry):
    sensor = add(PrintQueueSensor(MagicMock(), entry), hass)
    assert sensor.unique_id == "039test_print_queue_status"
    assert not sensor.available and sensor.native_value is None and sensor.extra_state_attributes == {}
    hass.bus.publish(snapshot(serial="OTHER"))
    assert not sensor.available
    sensor.async_write_ha_state.assert_not_called()
    hass.bus.publish(snapshot())
    sensor.async_write_ha_state.assert_called_once()
    assert sensor.available and sensor.native_value == "waiting_for_you"
    attributes = sensor.extra_state_attributes
    assert (attributes["current_job"], attributes["current_copy"], attributes["current_quantity"]) == ("Bracket", 1, 3)
    assert attributes["steps"] == ["Clear the bed."] and attributes["copies_remaining"] == 4
    assert attributes["revision"] == REVISION
    assert "waiting_for_you" in sensor.options


def test_buttons_follow_the_queue_state_and_only_fire_command_events(hass, entry):
    buttons = {button._action: add(button, hass) for button in queue_buttons(MagicMock(), entry)}
    assert all(not button.available for button in buttons.values())
    hass.bus.publish(snapshot())
    available = {action for action, button in buttons.items() if button.available}
    assert available == {"confirm_ready", "use_loaded", "pause", "skip"}
    asyncio.run(buttons["confirm_ready"].async_press())
    assert hass.bus.fired == [(QUEUE_COMMAND_EVENT, {"serial": "039TEST", "action": "confirm_ready", "revision": REVISION})]
    hass.bus.publish(snapshot(status="needs_attention", paused=True, maintenance_due=["Wash the build plate"]))
    available = {action for action, button in buttons.items() if button.available}
    assert available == {"resume", "skip", "retry", "maintenance_done"}
    hass.bus.publish(snapshot(status="printing"))
    assert not buttons["confirm_ready"].available and not buttons["retry"].available


def test_each_press_names_the_queue_view_held_at_that_moment(hass, entry):
    buttons = {button._action: add(button, hass) for button in queue_buttons(MagicMock(), entry)}
    hass.bus.publish(snapshot())
    asyncio.run(buttons["confirm_ready"].async_press())
    newer = "f" * 32
    hass.bus.publish(snapshot(revision=newer, paused=True))
    asyncio.run(buttons["resume"].async_press())
    assert [data["revision"] for _, data in hass.bus.fired] == [REVISION, newer]
    assert all(set(data) == {"serial", "action", "revision"} for _, data in hass.bus.fired)


@pytest.mark.parametrize("revision", [None, "", "not-a-revision", 7])
def test_without_a_usable_revision_no_button_is_available_and_a_press_sends_nothing(hass, entry, revision):
    buttons = {button._action: add(button, hass) for button in queue_buttons(MagicMock(), entry)}
    hass.bus.publish(snapshot(revision=revision, maintenance_due=["Wash the build plate"]))
    assert all(not button.available for button in buttons.values())
    # A press that arrives anyway (a script or an already open dialog) is refused here, not passed on.
    for button in buttons.values():
        with pytest.raises(HomeAssistantError):
            asyncio.run(button.async_press())
    assert hass.bus.fired == []


def test_a_press_before_any_snapshot_sends_nothing(hass, entry):
    button = add(queue_buttons(MagicMock(), entry)[0], hass)
    with pytest.raises(HomeAssistantError):
        asyncio.run(button.async_press())
    assert hass.bus.fired == []


def test_a_snapshot_that_loses_its_revision_stops_the_buttons(hass, entry):
    buttons = {button._action: add(button, hass) for button in queue_buttons(MagicMock(), entry)}
    hass.bus.publish(snapshot())
    assert buttons["confirm_ready"].available
    data = snapshot()
    del data["revision"]
    hass.bus.publish(data)
    assert not buttons["confirm_ready"].available and not buttons["pause"].available
    with pytest.raises(HomeAssistantError):
        asyncio.run(buttons["confirm_ready"].async_press())
    assert hass.bus.fired == []
