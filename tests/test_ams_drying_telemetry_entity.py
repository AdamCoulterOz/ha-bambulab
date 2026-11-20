"""HA-facing diagnostic contract for complete AMS drying telemetry."""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
pytest.importorskip('homeassistant')

from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.helpers.entity import EntityCategory
from custom_components.bambu_lab.definitions import AMS_SENSORS
from custom_components.bambu_lab.pybambu.models import AMSInstance, DryingTelemetrySnapshot, DryingTelemetryTray


def test_diagnostic_entity_snapshot_mapping_and_availability():
    description = next(d for d in AMS_SENSORS if d.key == 'ams_drying_telemetry')
    ams = AMSInstance(MagicMock(), 'AMS 2 Pro', 0)
    coordinator = MagicMock()
    coordinator.get_model().ams.data = {0: ams}
    entity = SimpleNamespace(coordinator=coordinator, index=0)
    assert description.device_class == SensorDeviceClass.TIMESTAMP
    assert description.entity_category == EntityCategory.DIAGNOSTIC
    assert description.exists_fn(coordinator, 0)
    assert not description.available_fn(entity)
    assert description.value_fn(entity) is None
    assert description.extra_attributes(entity) == {}
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    ams.drying_telemetry = DryingTelemetrySnapshot(now, 45, 28.7, 0, 'finish', 0, 255,
                                                   (DryingTelemetryTray(0, 'PLA', 'Basic'),))
    assert description.available_fn(entity)
    assert description.value_fn(entity) == now
    tray = description.extra_attributes(entity)['trays'][0]
    assert (tray['id'], tray['type'], tray['sub_brand']) == (0, 'PLA', 'Basic')
    ams.model = 'AMS 3H'
    assert not description.exists_fn(coordinator, 0)
