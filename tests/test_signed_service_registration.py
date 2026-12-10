"""HA service registration exposes publication failures to callers."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytest.importorskip("homeassistant")
from homeassistant.core import SupportsResponse
from homeassistant.exceptions import HomeAssistantError

from custom_components.bambu_lab import async_setup_entry


async def registered_handler():
    hass = MagicMock()
    hass.data = {}
    hass.config_entries.async_forward_entry_setups = AsyncMock()
    hass.async_add_executor_job = AsyncMock(return_value=("/cache", True))
    entry = SimpleNamespace(
        entry_id="fixture", data={"serial": "fixture"}, options={}, disabled_by=None
    )
    coordinator = MagicMock(makerworld=None)
    coordinator.async_config_entry_first_refresh = AsyncMock()
    coordinator.start_mqtt = AsyncMock()
    cards = MagicMock()
    cards.async_register = AsyncMock()
    with (
        patch(
            "custom_components.bambu_lab.BambuDataUpdateCoordinator",
            return_value=coordinator,
        ),
        patch(
            "custom_components.bambu_lab.BambuLabCardRegistration", return_value=cards
        ),
        patch("custom_components.bambu_lab.report_file_cache_storage"),
        patch(
            "custom_components.bambu_lab._async_migrate_other_legacy_file_caches",
            AsyncMock(),
        ),
        patch("custom_components.bambu_lab.acquire_inventory", return_value=None),
        patch("custom_components.bambu_lab.start_account_discovery"),
        patch("custom_components.bambu_lab.async_setup_ams_heaters", return_value=[]),
    ):
        await async_setup_entry(hass, entry)
    handlers = {
        call.args[1]: (call.args[2], call.kwargs["supports_response"])
        for call in hass.services.async_register.call_args_list
    }
    return hass, handlers


@pytest.mark.parametrize("result", [False, None, {"Success": False}])
def test_non_response_failure_raises(result):
    async def run():
        hass, handlers = await registered_handler()
        handler, support = handlers["start_filament_drying"]
        assert support == SupportsResponse.NONE
        with patch(
            "custom_components.bambu_lab.async_call_service",
            new=AsyncMock(return_value=result),
        ):
            with pytest.raises(HomeAssistantError):
                await handler(
                    SimpleNamespace(
                        hass=hass,
                        service="start_filament_drying",
                        data={"device_id": "fixture"},
                    )
                )

    asyncio.run(run())


def test_response_results_preserved():
    async def run():
        hass, handlers = await registered_handler()
        handler, support = handlers["extrude_retract"]
        assert support == SupportsResponse.ONLY
        for result in ({"Success": False, "Error": "too cold"}, {"Success": True}):
            with patch(
                "custom_components.bambu_lab.async_call_service",
                new=AsyncMock(return_value=result),
            ):
                assert (
                    await handler(
                        SimpleNamespace(
                            hass=hass,
                            service="extrude_retract",
                            data={"device_id": "fixture"},
                        )
                    )
                    == result
                )

    asyncio.run(run())
