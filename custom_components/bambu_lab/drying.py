"""AMS drying entities: the drying itself is run by the printer service.

For each AMS 2 Pro or AMS HT the printer service reports, there is a mode
select, set point and limit numbers, an absolute humidity sensor, a status
sensor that says what it is doing and why, and a desiccant sensor. Changing a
setting sends a command event; the printer service checks it and publishes the
result. Units appear once the printer service has published them, and are
unavailable while it is not publishing.
"""
from __future__ import annotations

from datetime import timedelta
from typing import Any, Callable

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.components.select import SelectEntity
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.const import EntityCategory, UnitOfTemperature, UnitOfTime
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_time_interval

from .const import DOMAIN
from .drying_feed import DESICCANT_STATES, DRYING_COMMAND_EVENT, DRYING_EVENT, MODES, PHASES, SETTINGS, DryingFeed, configure_payload
from .models import BambuLabEntity

_FEED_KEY = f"{DOMAIN}_drying_feed"
_ADDERS_KEY = f"{DOMAIN}_drying_adders"
ABSOLUTE_HUMIDITY_UNIT = "g/m³"


@callback
def async_drying_feed(hass: HomeAssistant) -> DryingFeed:
    """One feed for every printer entry, listening for as long as Home Assistant runs."""
    feed = hass.data.get(_FEED_KEY)
    if feed is None:
        feed = hass.data[_FEED_KEY] = DryingFeed()

        @callback
        def received(event: Event) -> None:
            feed.receive(event.data)

        hass.bus.async_listen(DRYING_EVENT, received)

        @callback
        def expire(_now) -> None:
            feed.expire()

        async_track_time_interval(hass, expire, timedelta(minutes=1))
    return feed


@callback
def async_add_drying_entities(hass: HomeAssistant, coordinator, entry, platform: str,
                              factory: Callable[[Any, Any, int], list], async_add_entities) -> None:
    """Add a platform's drying entities for every AMS the printer service reports, now and as more appear.

    A printer entry sets its platforms up again when the printer reports its hardware, so the listener
    from an earlier setup is replaced rather than kept: the entities are all added again each time.
    """
    feed = async_drying_feed(hass)
    serial = entry.data["serial"].upper()
    adders = hass.data.setdefault(_ADDERS_KEY, {})
    key = (entry.entry_id, platform)
    if key in adders:
        adders.pop(key)()
    added: set[int] = set()

    @callback
    def changed() -> None:
        snapshot = feed.snapshot(serial)
        new = [unit["ams_id"] for unit in (snapshot["units"] if snapshot else []) if unit["ams_id"] not in added]
        if new:
            added.update(new)
            async_add_entities([entity for ams_id in new for entity in factory(coordinator, entry, ams_id)])

    remove = feed.listen(serial, changed)
    adders[key] = remove

    def unload() -> None:
        if adders.get(key) is remove:
            adders.pop(key)()
    entry.async_on_unload(unload)
    changed()


class _DryingEntity(BambuLabEntity):
    _attr_should_poll = False

    def __init__(self, coordinator, entry, ams_id: int, key: str, label: str) -> None:
        super().__init__(coordinator)
        self._serial = entry.data["serial"].upper()
        self._ams_id = ams_id
        self._label = label
        self._attr_unique_id = f"{self._serial}_ams_{ams_id}_drying_{key}"
        self._feed: DryingFeed | None = None

    def _on_ams_device(self) -> bool:
        try:
            return self._ams_id in self.coordinator.get_model().ams.data
        except (AttributeError, TypeError):
            return False

    @property
    def device_info(self):
        """The AMS's own device when Home Assistant knows it, otherwise the printer."""
        return self.coordinator.get_ams_device(self._ams_id) if self._on_ams_device() else super().device_info

    @property
    def name(self) -> str:
        if self._on_ams_device():
            return self._label[0].upper() + self._label[1:]
        return f"{self.unit['name'] if self.unit else _unit_name(self._ams_id)} {self._label}"

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._feed = async_drying_feed(self.hass)
        self.async_on_remove(self._feed.listen(self._serial, self.async_write_ha_state))

    @property
    def unit(self) -> dict[str, Any] | None:
        return self._feed.unit(self._serial, self._ams_id) if self._feed else None

    @property
    def available(self) -> bool:
        return self.unit is not None

    def _send(self, **changes: Any) -> None:
        try:
            payload = configure_payload(self._serial, self._ams_id, **changes)
        except ValueError as error:
            raise HomeAssistantError(str(error)) from error
        self.hass.bus.async_fire(DRYING_COMMAND_EVENT, payload)


def _unit_name(ams_id: int) -> str:
    if ams_id >= 128:
        return "AMS HT" if ams_id == 128 else f"AMS HT {ams_id - 127}"
    return f"AMS {ams_id + 1}"


class DryingModeSelect(_DryingEntity, SelectEntity):
    """off: nothing is sent. full: the recipe cycle when it stays humid. keep_dry: gentle heat above the set point."""

    _attr_icon = "mdi:air-humidifier-off"
    _attr_options = list(MODES)

    def __init__(self, coordinator, entry, ams_id: int) -> None:
        super().__init__(coordinator, entry, ams_id, "mode", "drying mode")

    @property
    def current_option(self) -> str | None:
        return self.unit["config"]["mode"] if self.unit else None

    async def async_select_option(self, option: str) -> None:
        self._send(mode=option)


class DryingSettingNumber(_DryingEntity, NumberEntity):
    _attr_mode = NumberMode.BOX

    def __init__(self, coordinator, entry, ams_id: int, key: str, label: str, unit: str, step: float, icon: str, config: bool) -> None:
        super().__init__(coordinator, entry, ams_id, key, label)
        self._key = key
        self._attr_native_min_value, self._attr_native_max_value = SETTINGS[key]
        self._attr_native_step = step
        self._attr_native_unit_of_measurement = unit
        self._attr_icon = icon
        if config:
            self._attr_entity_category = EntityCategory.CONFIG

    @property
    def native_value(self) -> float | None:
        return self.unit["config"][self._key] if self.unit else None

    async def async_set_native_value(self, value: float) -> None:
        self._send(**{self._key: value})


class AbsoluteHumiditySensor(_DryingEntity, SensorEntity):
    """Grams of water in a cubic metre of the AMS's air; unlike relative humidity it does not fall just because the air warms."""

    _attr_icon = "mdi:water-outline"
    _attr_native_unit_of_measurement = ABSOLUTE_HUMIDITY_UNIT
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 1

    def __init__(self, coordinator, entry, ams_id: int) -> None:
        super().__init__(coordinator, entry, ams_id, "absolute_humidity", "absolute humidity")

    @property
    def native_value(self) -> float | None:
        return self.unit["absolute_humidity"] if self.unit else None


class DryingStatusSensor(_DryingEntity, SensorEntity):
    """What automatic drying is doing for this AMS, with the reason and the latest run as attributes."""

    _attr_icon = "mdi:heat-wave"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(PHASES)

    def __init__(self, coordinator, entry, ams_id: int) -> None:
        super().__init__(coordinator, entry, ams_id, "status", "drying")

    @property
    def native_value(self) -> str | None:
        return self.unit["phase"] if self.unit else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        unit = self.unit
        if unit is None:
            return {}
        return {key: unit[key] for key in ("reason", "humidity", "temperature", "absolute_humidity", "remaining_minutes", "heating",
                                           "materials", "keep_dry_max_temp", "full_dry", "last_run", "runs", "typical_dry_hours")} | {
            "mode": unit["config"]["mode"], "setpoint": unit["config"]["setpoint_gm3"]}


class DesiccantSensor(_DryingEntity, SensorEntity):
    """ok, replace (the AMS no longer dries out as it used to), or verifying (new desiccant being checked)."""

    _attr_icon = "mdi:cup-water"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(DESICCANT_STATES)

    def __init__(self, coordinator, entry, ams_id: int) -> None:
        super().__init__(coordinator, entry, ams_id, "desiccant", "desiccant")

    @property
    def native_value(self) -> str | None:
        return self.unit["desiccant"] if self.unit else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"note": self.unit["desiccant_note"]} if self.unit else {}


def drying_selects(coordinator, entry, ams_id: int) -> list:
    return [DryingModeSelect(coordinator, entry, ams_id)]


def drying_numbers(coordinator, entry, ams_id: int) -> list:
    return [
        DryingSettingNumber(coordinator, entry, ams_id, "setpoint_gm3", "humidity set point", ABSOLUTE_HUMIDITY_UNIT, 0.5, "mdi:water-percent-alert", False),
        DryingSettingNumber(coordinator, entry, ams_id, "keep_dry_temp_c", "keep-dry temperature", UnitOfTemperature.CELSIUS, 1, "mdi:thermometer", False),
        DryingSettingNumber(coordinator, entry, ams_id, "hysteresis_gm3", "keep-dry margin", ABSOLUTE_HUMIDITY_UNIT, 0.1, "mdi:arrow-collapse-down", True),
        DryingSettingNumber(coordinator, entry, ams_id, "keep_dry_max_hours", "keep-dry longest run", UnitOfTime.HOURS, 1, "mdi:timer-outline", True),
    ]


def drying_sensors(coordinator, entry, ams_id: int) -> list:
    return [AbsoluteHumiditySensor(coordinator, entry, ams_id), DryingStatusSensor(coordinator, entry, ams_id), DesiccantSensor(coordinator, entry, ams_id)]
