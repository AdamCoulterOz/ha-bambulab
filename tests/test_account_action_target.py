"""Account actions take the printer as a device target, like every other action."""

from types import SimpleNamespace

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.bambu_lab import service_target
from custom_components.bambu_lab.const import DOMAIN


class _Registry:
    def __init__(self, items):
        self.items = items

    def async_get(self, key):
        return self.items.get(key)


@pytest.fixture
def hass(monkeypatch):
    devices = _Registry(
        {
            "printer": SimpleNamespace(config_entries={"entry"}),
            "shared": SimpleNamespace(config_entries={"entry", "other"}),
            "unloaded": SimpleNamespace(config_entries={"gone"}),
        }
    )
    entities = _Registry(
        {
            "sensor.printer_state": SimpleNamespace(device_id="printer"),
            "sensor.loose": SimpleNamespace(device_id=None),
        }
    )
    monkeypatch.setattr(service_target, "_device_registry", lambda hass: devices)
    monkeypatch.setattr(service_target, "_entity_registry", lambda hass: entities)
    return SimpleNamespace(data={DOMAIN: {"entry": object(), "other": object()}})


@pytest.mark.parametrize(
    "target",
    [
        {"device_id": "printer"},
        {"device_id": ["printer"]},
        {"entity_id": "sensor.printer_state"},
        {"device_id": "printer", "entity_id": ["sensor.printer_state"]},
    ],
)
def test_target_becomes_the_printers_entry(hass, target):
    assert service_target.entry_data_from_target(hass, {**target, "limit": 5}) == {
        "entry_id": "entry",
        "limit": 5,
    }


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"entry_id": "entry"},
        {"device_id": "printer", "entry_id": "entry"},
        {"device_id": ["printer", "shared"]},
        {"device_id": "missing"},
        {"device_id": "unloaded"},
        {"device_id": "shared"},
        {"entity_id": "sensor.loose"},
        {"entity_id": "sensor.unknown"},
        {"device_id": "shared", "entity_id": "sensor.printer_state"},
    ],
)
def test_target_must_be_one_loaded_printer(hass, data):
    with pytest.raises(HomeAssistantError):
        service_target.entry_data_from_target(hass, data)
