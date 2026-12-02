"""Signed control entities remain gated on live authorization."""
import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
pytest.importorskip('homeassistant')
from homeassistant.exceptions import HomeAssistantError
from custom_components.bambu_lab.button import BambuLabPauseButton, BambuLabRefreshButton
from custom_components.bambu_lab.select import BambuLabSpeedSelect
from custom_components.bambu_lab.number import BambuLabNumber, NUMBERS
from custom_components.bambu_lab.switch import BambuLabPromptSoundSwitch


@pytest.fixture(autouse=True)
def no_drying_timer(monkeypatch):
    """The fake hass has no event loop timers; expiry is tested by calling the feed directly."""
    timers = []
    monkeypatch.setattr("custom_components.bambu_lab.drying.async_track_time_interval", lambda hass, action, interval: timers.append(action))
    return timers


@pytest.fixture
def coordinator():
    obj = MagicMock()
    obj.last_update_success = True
    obj.client.signed_controls_ready = False
    model = obj.get_model.return_value
    model.print_fun.mqtt_signature_required = False
    obj.client.command_authorization_required = True
    model.print_job.gcode_state = 'RUNNING'
    obj.data = model
    return obj


def test_control_families_follow_readiness(coordinator):
    entry = SimpleNamespace(data={'serial': 'test'})
    entities = [BambuLabPauseButton(coordinator, entry), BambuLabSpeedSelect(coordinator), BambuLabNumber(coordinator, NUMBERS[0], entry), BambuLabPromptSoundSwitch(coordinator, entry)]
    assert all(not e.available for e in entities)
    assert BambuLabRefreshButton(coordinator, entry).available
    coordinator.client.signed_controls_ready = True
    assert all(e.available for e in entities)
    coordinator.last_update_success = False
    assert all(not e.available for e in entities)


def test_unready_entity_never_publishes(coordinator):
    button = BambuLabPauseButton(coordinator, SimpleNamespace(data={'serial': 'test'}))
    with pytest.raises(HomeAssistantError):
        asyncio.run(button.async_press())
    coordinator.client.publish.assert_not_called()


def test_hybrid_numbers_registered_while_writer_provisions(coordinator):
    from custom_components.bambu_lab.number import async_setup_entry
    from custom_components.bambu_lab.const import DOMAIN
    coordinator.get_model().has_full_printer_data = True
    coordinator.get_model().info.is_hybrid_mode_blocking = True
    coordinator.client.signed_controls_configured = True
    coordinator.client.signed_controls_ready = False
    entry = SimpleNamespace(entry_id='test', data={'serial': 'test'}, async_on_unload=lambda callback: None)
    hass = SimpleNamespace(data={DOMAIN: {'test': coordinator}}, bus=MagicMock())
    added = []
    asyncio.run(async_setup_entry(hass, entry, lambda entities: added.extend(entities)))
    assert added and all(not entity.available for entity in added)
    coordinator.client.signed_controls_ready = True
    assert all(entity.available for entity in added)
    coordinator.client.signed_controls_ready = False
    assert all(not entity.available for entity in added)


def test_unsigned_hybrid_numbers_remain_blocked(coordinator):
    from custom_components.bambu_lab.number import async_setup_entry
    from custom_components.bambu_lab.const import DOMAIN
    coordinator.get_model().has_full_printer_data = True
    coordinator.get_model().info.is_hybrid_mode_blocking = True
    coordinator.client.signed_controls_configured = False
    coordinator.client.command_authorization_required = False
    entry = SimpleNamespace(entry_id='test', data={'serial': 'test'}, async_on_unload=lambda callback: None)
    hass = SimpleNamespace(data={DOMAIN: {'test': coordinator}}, bus=MagicMock())
    added = []
    asyncio.run(async_setup_entry(hass, entry, lambda entities: added.extend(entities)))
    assert added == []


def test_writer_loss_refreshes_control_availability_without_touching_telemetry():
    from custom_components.bambu_lab.coordinator import BambuDataUpdateCoordinator
    obj = object.__new__(BambuDataUpdateCoordinator)
    obj._shutdown = False
    telemetry = SimpleNamespace(info=SimpleNamespace(online=True))
    obj.get_model = MagicMock(return_value=telemetry)
    obj.async_set_updated_data = MagicMock()
    obj._sync_signing_issue = MagicMock()
    obj.event_handler_internal('event_printer_signer_unavailable')
    obj.async_set_updated_data.assert_called_once_with(telemetry)
    assert telemetry.info.online is True
