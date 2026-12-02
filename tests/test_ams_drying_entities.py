"""AMS drying entities: fed by the printer service's drying events, answered with command events."""
import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

pytest.importorskip("homeassistant")

from homeassistant.exceptions import HomeAssistantError

from custom_components.bambu_lab.drying import (
    AbsoluteHumiditySensor, DesiccantSensor, DryingModeSelect, DryingStatusSensor, async_add_drying_entities, async_drying_feed,
    drying_numbers, drying_selects, drying_sensors)
from custom_components.bambu_lab.drying_feed import DRYING_COMMAND_EVENT, DRYING_EVENT, configure_payload, drying_tasks, parse_snapshot


@pytest.fixture(autouse=True)
def no_drying_timer(monkeypatch):
    """The fake hass has no event loop timers; expiry is tested by calling the feed directly."""
    timers = []
    monkeypatch.setattr("custom_components.bambu_lab.drying.async_track_time_interval", lambda hass, action, interval: timers.append(action))
    return timers


class FakeBus:
    def __init__(self):
        self.listeners = {}
        self.fired = []

    def async_listen(self, event_type, listener):
        self.listeners.setdefault(event_type, []).append(listener)

    def async_fire(self, event_type, data):
        self.fired.append((event_type, data))

    def publish(self, data):
        for listener in self.listeners.get(DRYING_EVENT, []):
            listener(SimpleNamespace(data=data))


def unit(ams_id=0, **changes):
    data = {"ams_id": ams_id, "name": "AMS 1" if ams_id == 0 else "AMS HT", "model": "ams2pro", "humidity": 30, "temperature": 25,
            "absolute_humidity": 6.9, "remaining_minutes": 0,
            "config": {"mode": "keep_dry", "setpoint_gm3": 5, "hysteresis_gm3": 0.5, "keep_dry_temp_c": 45, "keep_dry_max_hours": 2},
            "phase": "heating", "reason": "Keeping it below 5 g/m³.", "heating": {"kind": "keep_dry", "temp": 45, "hours": 2, "started_at": "2026-12-02T01:00:00Z"},
            "materials": ["Bambu PLA Basic"], "keep_dry_max_temp": 50, "full_dry": {"temp": 50, "hours": 8}, "last_run": None, "runs": 3,
            "typical_dry_hours": 30.5, "desiccant": "ok", "desiccant_note": None}
    data.update(changes)
    return data


def snapshot(**changes):
    data = {"printer": "X2D", "serial": "20ptest", "units": [unit(), unit(128, name="AMS HT", phase="idle", heating=None)], "tasks": []}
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
    unloads = []
    return SimpleNamespace(entry_id="one", data={"serial": "20PTEST"}, async_on_unload=unloads.append, unloads=unloads)


def test_snapshots_keep_only_well_formed_fields():
    parsed = parse_snapshot(snapshot(units=[unit(), unit(ams_id=99), "junk", unit(129, config={"mode": "boil", "setpoint_gm3": 99})],
                                     tasks=[{"id": "desiccant-0", "summary": "X2D: replace"}, {"id": "../x", "summary": "bad"}]))
    assert parsed["serial"] == "20PTEST"
    assert [entry["ams_id"] for entry in parsed["units"]] == [0, 129]
    assert parsed["units"][1]["config"] == {"mode": None, "setpoint_gm3": None, "hysteresis_gm3": None, "keep_dry_temp_c": None, "keep_dry_max_hours": None}
    assert [task["id"] for task in parsed["tasks"]] == ["desiccant-0"]
    assert parse_snapshot({"units": []}) is None and parse_snapshot("x") is None


def test_configure_payloads_are_checked_against_the_service_limits():
    assert configure_payload("20ptest", 0, mode="keep_dry", setpoint_gm3=4.25) == {
        "serial": "20PTEST", "ams_id": 0, "action": "configure", "config": {"mode": "keep_dry", "setpoint_gm3": 4.2}}
    assert configure_payload("x", 128, keep_dry_temp_c=60.0)["config"] == {"keep_dry_temp_c": 60}
    for bad in ({"mode": "boil"}, {"setpoint_gm3": 0.5}, {"keep_dry_temp_c": 90}, {"keep_dry_max_hours": 13}, {"colour": 1}, {}):
        with pytest.raises(ValueError):
            configure_payload("x", 0, **bad)


def test_drying_tasks_have_stable_uids_in_printer_order():
    feed_snapshots = [parse_snapshot(snapshot(printer="X2D", tasks=[{"id": "attention-128", "summary": "X2D: check AMS HT drying"}])),
                      parse_snapshot(snapshot(printer="A1", serial="039", tasks=[{"id": "desiccant-0", "summary": "A1: replace"}]))]
    tasks = drying_tasks(feed_snapshots)
    assert [(task["uid"], task["task_id"]) for task in tasks] == [("drying-039-desiccant-0", "desiccant-0"), ("drying-20ptest-attention-128", "attention-128")]


def test_entities_follow_the_snapshot_and_settings_send_command_events(hass, entry):
    coordinator = MagicMock()
    coordinator.get_model().ams.data = {}
    select = add(drying_selects(coordinator, entry, 0)[0], hass)
    numbers = {number._key: add(number, hass) for number in drying_numbers(coordinator, entry, 0)}
    absolute, status, desiccant = (add(sensor, hass) for sensor in drying_sensors(coordinator, entry, 0))
    assert select.unique_id == "20PTEST_ams_0_drying_mode" and not select.available and select.current_option is None
    assert status.extra_state_attributes == {}
    hass.bus.publish(snapshot())
    assert select.available and select.current_option == "keep_dry" and select.name == "AMS 1 drying mode"
    assert numbers["setpoint_gm3"].native_value == 5 and numbers["setpoint_gm3"].native_unit_of_measurement == "g/m³"
    assert numbers["keep_dry_temp_c"].native_max_value == 85 and numbers["hysteresis_gm3"].entity_category is not None
    assert absolute.native_value == 6.9 and status.native_value == "heating" and desiccant.native_value == "ok"
    attributes = status.extra_state_attributes
    assert attributes["reason"] == "Keeping it below 5 g/m³." and attributes["setpoint"] == 5 and attributes["heating"]["temp"] == 45
    asyncio.run(select.async_select_option("full"))
    asyncio.run(numbers["setpoint_gm3"].async_set_native_value(6.5))
    assert hass.bus.fired == [
        (DRYING_COMMAND_EVENT, {"serial": "20PTEST", "ams_id": 0, "action": "configure", "config": {"mode": "full"}}),
        (DRYING_COMMAND_EVENT, {"serial": "20PTEST", "ams_id": 0, "action": "configure", "config": {"setpoint_gm3": 6.5}})]
    with pytest.raises(HomeAssistantError):
        asyncio.run(numbers["keep_dry_temp_c"].async_set_native_value(99))
    # The desiccant stops drying the AMS as it used to.
    hass.bus.publish(snapshot(units=[unit(desiccant="replace", desiccant_note="Two runs in a row left it above 5 g/m³.")]))
    assert desiccant.native_value == "replace" and desiccant.extra_state_attributes == {"note": "Two runs in a row left it above 5 g/m³."}
    # A unit the service stops reporting goes unavailable.
    hass.bus.publish(snapshot(units=[]))
    assert not select.available and not absolute.available


def test_entities_are_added_for_each_unit_as_it_appears_and_again_on_a_new_setup(hass, entry):
    added = []
    async_add_drying_entities(hass, MagicMock(), entry, "sensor", drying_sensors, added.extend)
    assert added == []
    hass.bus.publish(snapshot(units=[unit()]))
    assert [type(entity) for entity in added] == [AbsoluteHumiditySensor, DryingStatusSensor, DesiccantSensor]
    hass.bus.publish(snapshot())
    assert len(added) == 6 and added[3]._ams_id == 128
    hass.bus.publish(snapshot())
    assert len(added) == 6
    # The printer entry sets its platforms up again: every unit is added again, and only once.
    again = []
    async_add_drying_entities(hass, MagicMock(), entry, "sensor", drying_sensors, again.extend)
    hass.bus.publish(snapshot(units=[unit(), unit(128), unit(1, name="AMS 2")]))
    assert len(again) == 9 and len(added) == 6
    assert len(hass.bus.listeners[DRYING_EVENT]) == 1
    assert async_drying_feed(hass) is async_drying_feed(hass)
    # Unloading the entry stops adding.
    for unload in entry.unloads:
        unload()
    hass.bus.publish(snapshot(units=[unit(2, name="AMS 3")]))
    assert len(again) == 9


def test_entities_sit_on_the_ams_device_when_home_assistant_knows_it(hass, entry):
    known = MagicMock()
    known.get_model().ams.data = {0: object()}
    on_ams, on_printer = DryingModeSelect(known, entry, 0), DryingModeSelect(known, entry, 128)
    assert on_ams.options == ["off", "full", "keep_dry"]
    assert on_ams.name == "Drying mode" and on_ams.device_info is known.get_ams_device.return_value
    known.get_ams_device.assert_called_with(0)
    assert on_printer.name == "AMS HT drying mode" and on_printer.device_info is known.get_printer_device.return_value


def test_units_go_unavailable_when_the_service_stops_publishing(hass, entry, no_drying_timer):
    from custom_components.bambu_lab.drying_feed import STALE_AFTER, DryingFeed
    now = [1000.0]
    hass.data["bambu_lab_drying_feed"] = feed = DryingFeed(clock=lambda: now[0])
    hass.bus.async_listen(DRYING_EVENT, lambda event: feed.receive(event.data))
    select = add(drying_selects(MagicMock(), entry, 0)[0], hass)
    hass.bus.publish(snapshot())
    assert select.available
    now[0] += STALE_AFTER - 1
    feed.expire()
    assert select.available
    hass.bus.publish(snapshot())
    now[0] += STALE_AFTER + 1
    calls = select.async_write_ha_state.call_count
    feed.expire()
    assert not select.available and select.async_write_ha_state.call_count == calls + 1


def test_the_feed_checks_for_stale_data_every_minute(hass, no_drying_timer):
    async_drying_feed(hass)
    assert len(no_drying_timer) == 1
