"""A printer entry that fails or is cancelled during setup cleans up only its own state.

The Lovelace cards are registered by upstream's own logic and tested in
test_frontend_registration.py; here they are only stubbed out.
"""

import asyncio
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytest.importorskip("homeassistant")
from homeassistant.exceptions import HomeAssistantError

from custom_components.bambu_lab import (
    async_call_service,
    async_setup_entry,
    async_unload_entry,
)
from custom_components.bambu_lab.const import (
    DOMAIN,
    SERVICE_CALL_FUTURES,
    SERVICE_CALL_ID,
)


def _entry(entry_id):
    return SimpleNamespace(
        entry_id=entry_id, data={"serial": entry_id}, options={}, disabled_by=None
    )


def fixture(make=None):
    hass = MagicMock()
    hass.data = {}
    hass.config_entries.async_entries = MagicMock(return_value=[])
    hass.config_entries.async_forward_entry_setups = AsyncMock()
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
    hass.async_add_executor_job = AsyncMock(return_value=("/cache", True))
    coordinators = {}

    def factory(_hass, entry, **_kwargs):
        c = MagicMock(makerworld=None)
        c.async_config_entry_first_refresh = AsyncMock()
        c.start_mqtt = AsyncMock()
        c.async_stop_reinitialize = AsyncMock()
        coordinators[entry.entry_id] = c
        if make is not None:
            make(c, entry)
        return c

    return hass, coordinators, factory


def _patches(factory):
    stack = ExitStack()
    base = "custom_components.bambu_lab."
    stack.enter_context(patch(base + "BambuDataUpdateCoordinator", side_effect=factory))
    stack.enter_context(
        patch(
            base + "BambuLabCardRegistration",
            return_value=MagicMock(
                async_register=AsyncMock(), async_unregister=AsyncMock()
            ),
        )
    )
    stack.enter_context(patch(base + "report_file_cache_storage"))
    stack.enter_context(
        patch(base + "_async_migrate_other_legacy_file_caches", AsyncMock())
    )
    stack.enter_context(patch(base + "acquire_inventory", return_value=None))
    stack.enter_context(patch(base + "start_account_discovery"))
    stack.enter_context(patch(base + "async_setup_ams_heaters", return_value=[]))
    return stack


def test_unload_releases_only_that_printer():
    async def run():
        hass, coordinators, factory = fixture()
        a, x = _entry("a1"), _entry("x2d")
        with _patches(factory):
            assert await async_setup_entry(hass, a)
            assert await async_setup_entry(hass, x)
            hass.data[DOMAIN][SERVICE_CALL_FUTURES] = {}
            assert await async_unload_entry(hass, a)
            assert coordinators["a1"].shutdown.call_count == 1
            assert coordinators["x2d"].shutdown.call_count == 0
            assert "a1" not in hass.data[DOMAIN] and "x2d" in hass.data[DOMAIN]
            assert await async_setup_entry(hass, a)
            assert await async_unload_entry(hass, a)
            assert await async_unload_entry(hass, x)
            assert "x2d" not in hass.data[DOMAIN]

    asyncio.run(run())


def test_failed_platform_unload_preserves_entry():
    async def run():
        hass, coordinators, factory = fixture()
        entry = _entry("x2d")
        with _patches(factory):
            assert await async_setup_entry(hass, entry)
            hass.config_entries.async_unload_platforms.return_value = False
            assert not await async_unload_entry(hass, entry)
            assert "x2d" in hass.data[DOMAIN]
            coordinators["x2d"].shutdown.assert_not_called()

    asyncio.run(run())


@pytest.mark.parametrize("other_printer", [False, True])
def test_failed_setup_releases_only_its_own_coordinator(other_printer):
    def make(c, entry):
        if entry.entry_id == "a1":
            c.start_mqtt.side_effect = RuntimeError("mqtt failed")

    async def run():
        hass, coordinators, factory = fixture(make)
        a, x = _entry("a1"), _entry("x2d")
        with _patches(factory):
            if other_printer:
                assert await async_setup_entry(hass, x)
            with pytest.raises(RuntimeError, match="mqtt failed"):
                await async_setup_entry(hass, a)
            assert "a1" not in hass.data[DOMAIN]
            coordinators["a1"].shutdown.assert_called_once()
            hass.config_entries.async_unload_platforms.assert_awaited_once()
            if other_printer:
                assert "x2d" in hass.data[DOMAIN]
                coordinators["x2d"].shutdown.assert_not_called()

    asyncio.run(run())


def test_setup_and_unload_are_serialized():
    async def run():
        gate = asyncio.Event()
        entered = asyncio.Event()

        async def blocked_refresh():
            entered.set()
            await gate.wait()

        def make(c, entry):
            if entry.entry_id == "x2d":
                c.async_config_entry_first_refresh.side_effect = blocked_refresh

        hass, coordinators, factory = fixture(make)
        a, x = _entry("a1"), _entry("x2d")
        with _patches(factory):
            assert await async_setup_entry(hass, a)
            setup = asyncio.create_task(async_setup_entry(hass, x))
            await entered.wait()
            unload = asyncio.create_task(async_unload_entry(hass, a))
            await asyncio.sleep(0)
            assert not unload.done()
            gate.set()
            assert await setup
            assert await unload
            assert "x2d" in hass.data[DOMAIN] and "a1" not in hass.data[DOMAIN]

    asyncio.run(run())


def test_forward_setup_callback_can_complete_a_service_future():
    async def run():
        hass, _, factory = fixture()
        entry = _entry("x2d")

        def fire(_event, data):
            hass.data[DOMAIN][SERVICE_CALL_FUTURES][data[SERVICE_CALL_ID]].set_result(
                True
            )

        async def forward(_entry, _platforms):
            assert await asyncio.wait_for(
                async_call_service(hass, "start_filament_drying", {}), timeout=1
            )

        hass.bus.fire.side_effect = fire
        hass.config_entries.async_forward_entry_setups.side_effect = forward
        with _patches(factory):
            assert await asyncio.wait_for(async_setup_entry(hass, entry), timeout=2)

    asyncio.run(run())


def test_first_refresh_failure_cleans_its_coordinator_without_touching_other_entry():
    def make(c, entry):
        if entry.entry_id == "a1":
            c.async_config_entry_first_refresh.side_effect = RuntimeError(
                "refresh failed"
            )

    async def run():
        hass, coordinators, factory = fixture(make)
        x, a = _entry("x2d"), _entry("a1")
        with _patches(factory):
            assert await async_setup_entry(hass, x)
            with pytest.raises(RuntimeError, match="refresh failed"):
                await async_setup_entry(hass, a)
            assert "a1" not in hass.data[DOMAIN]
            coordinators["a1"].shutdown.assert_called_once()
            coordinators["x2d"].shutdown.assert_not_called()
            hass.config_entries.async_unload_platforms.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("cleanup_result", [False, RuntimeError("unload failed")])
def test_failed_setup_retains_coordinator_when_platform_cleanup_fails(cleanup_result):
    fail = {"a1": True}

    def make(c, entry):
        if entry.entry_id == "a1" and fail["a1"]:
            c.start_mqtt.side_effect = RuntimeError("mqtt failed")

    async def run():
        hass, coordinators, factory = fixture(make)
        a, x = _entry("a1"), _entry("x2d")
        with _patches(factory):
            assert await async_setup_entry(hass, x)
            if isinstance(cleanup_result, Exception):
                hass.config_entries.async_unload_platforms.side_effect = cleanup_result
            else:
                hass.config_entries.async_unload_platforms.return_value = cleanup_result
            with pytest.raises(
                HomeAssistantError, match="coordinator retained"
            ) as raised:
                await async_setup_entry(hass, a)
            assert isinstance(raised.value.__cause__, RuntimeError)
            assert "a1" in hass.data[DOMAIN] and "x2d" in hass.data[DOMAIN]
            coordinators["a1"].shutdown.assert_not_called()
            coordinators["x2d"].shutdown.assert_not_called()
            retained = coordinators["a1"]
            fail["a1"] = False
            with pytest.raises(HomeAssistantError, match="coordinator already exists"):
                await async_setup_entry(hass, a)
            assert hass.data[DOMAIN]["a1"] is retained
            retained.shutdown.assert_not_called()

    asyncio.run(run())


@pytest.mark.parametrize("point", ["first_refresh", "forward", "start_mqtt"])
def test_cancellation_at_setup_awaits_cleans_own_state(point):
    entered = asyncio.Event()

    async def block(*_args):
        entered.set()
        await asyncio.Event().wait()

    def make(c, entry):
        if point == "first_refresh":
            c.async_config_entry_first_refresh.side_effect = block
        elif point == "start_mqtt":
            c.start_mqtt.side_effect = block

    async def run():
        hass, coordinators, factory = fixture(make)
        entry = _entry("printer")
        if point == "forward":
            hass.config_entries.async_forward_entry_setups.side_effect = block
        with _patches(factory):
            task = asyncio.create_task(async_setup_entry(hass, entry))
            await asyncio.wait_for(entered.wait(), timeout=2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert "printer" not in hass.data[DOMAIN]
            coordinators["printer"].shutdown.assert_called_once()
            assert hass.config_entries.async_unload_platforms.await_count == int(
                point != "first_refresh"
            )

    asyncio.run(run())


@pytest.mark.parametrize("cleanup_result", [False, RuntimeError("unload failed")])
def test_cancelled_setup_preserves_cancellation_and_coordinator_if_cleanup_fails(
    cleanup_result,
):
    async def run():
        hass, coordinators, factory = fixture()
        entry = _entry("printer")
        entered = asyncio.Event()

        async def block(*_args):
            entered.set()
            await asyncio.Event().wait()

        hass.config_entries.async_forward_entry_setups.side_effect = block
        if isinstance(cleanup_result, Exception):
            hass.config_entries.async_unload_platforms.side_effect = cleanup_result
        else:
            hass.config_entries.async_unload_platforms.return_value = cleanup_result
        with _patches(factory):
            task = asyncio.create_task(async_setup_entry(hass, entry))
            await asyncio.wait_for(entered.wait(), timeout=2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert "printer" in hass.data[DOMAIN]
            coordinators["printer"].shutdown.assert_not_called()

    asyncio.run(run())


def test_config_flows_restore_the_logging_level():
    import logging

    from custom_components.bambu_lab import config_flow
    from custom_components.bambu_lab.const import LOGGER

    LOGGER.setLevel(logging.WARNING)
    flow = config_flow.BambuLabFlowHandler()
    assert LOGGER.level == logging.DEBUG
    del flow
    import gc

    gc.collect()
    assert LOGGER.level == logging.WARNING
