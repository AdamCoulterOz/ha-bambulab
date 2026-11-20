"""Shared dashboard resources must survive individual printer transitions."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest

pytest.importorskip("homeassistant")
from custom_components.bambu_lab import async_call_service, async_setup_entry, async_unload_entry
from custom_components.bambu_lab.const import DOMAIN, SERVICE_CALL_FUTURES, SERVICE_CALL_ID
from custom_components.bambu_lab.frontend import BambuLabCardRegistration
from homeassistant.exceptions import HomeAssistantError


class Resources:
    def __init__(self):
        self.resource_id = None
        self.register_count = 0
        self.unregister_count = 0
        self.fail_register = False

    async def async_register(self):
        if self.resource_id is None:
            self.resource_id = "original-resource"
        self.register_count += 1
        if self.fail_register:
            raise RuntimeError("registration failed")

    async def async_unregister(self):
        self.unregister_count += 1
        self.resource_id = None


def fixture():
    hass = MagicMock()
    hass.data = {}
    hass.config_entries.async_forward_entry_setups = AsyncMock()
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
    resources = Resources()
    coordinators = {}

    def make_coordinator(_hass, entry):
        c = MagicMock(makerworld=None)
        c.async_config_entry_first_refresh = AsyncMock()
        c.start_mqtt = AsyncMock()
        coordinators[entry.entry_id] = c
        return c

    return hass, resources, coordinators, make_coordinator


def test_shared_resource_survives_remove_and_reload_until_last_owner():
    async def run():
        hass, resources, coordinators, factory = fixture()
        a = SimpleNamespace(entry_id="a1")
        x = SimpleNamespace(entry_id="x2d")
        with patch("custom_components.bambu_lab.BambuDataUpdateCoordinator", side_effect=factory), patch("custom_components.bambu_lab.BambuLabCardRegistration", return_value=resources):
            assert await async_setup_entry(hass, a)
            assert await async_setup_entry(hass, x)
            original = resources.resource_id
            hass.data[DOMAIN][SERVICE_CALL_FUTURES] = {}
            assert await async_unload_entry(hass, a)
            assert resources.resource_id == original
            assert resources.unregister_count == 0
            assert coordinators["a1"].shutdown.call_count == 1
            assert coordinators["x2d"].shutdown.call_count == 0
            assert await async_setup_entry(hass, a)
            assert resources.resource_id == original
            assert await async_unload_entry(hass, a)
            assert resources.resource_id == original
            assert await async_unload_entry(hass, x)
            assert resources.resource_id is None
            assert resources.unregister_count == 1
    asyncio.run(run())


def test_failed_platform_unload_preserves_entry_and_resource():
    async def run():
        hass, resources, coordinators, factory = fixture()
        entry = SimpleNamespace(entry_id="x2d")
        with patch("custom_components.bambu_lab.BambuDataUpdateCoordinator", side_effect=factory), patch("custom_components.bambu_lab.BambuLabCardRegistration", return_value=resources):
            assert await async_setup_entry(hass, entry)
            hass.config_entries.async_unload_platforms.return_value = False
            assert not await async_unload_entry(hass, entry)
            assert "x2d" in hass.data[DOMAIN]
            assert resources.resource_id == "original-resource"
            coordinators["x2d"].shutdown.assert_not_called()
    asyncio.run(run())


@pytest.mark.parametrize("other_owner", [False, True])
def test_failed_setup_releases_only_its_own_resource(other_owner):
    async def run():
        hass, resources, coordinators, factory = fixture()
        a = SimpleNamespace(entry_id="a1")
        x = SimpleNamespace(entry_id="x2d")
        with patch("custom_components.bambu_lab.BambuDataUpdateCoordinator", side_effect=factory), patch("custom_components.bambu_lab.BambuLabCardRegistration", return_value=resources):
            if other_owner:
                assert await async_setup_entry(hass, x)
            resources.fail_register = True
            with pytest.raises(RuntimeError, match="registration failed"):
                await async_setup_entry(hass, a)
            assert "a1" not in hass.data[DOMAIN]
            coordinators["a1"].shutdown.assert_called_once()
            if other_owner:
                assert resources.resource_id == "original-resource"
                coordinators["x2d"].shutdown.assert_not_called()
                assert resources.unregister_count == 0
            else:
                assert resources.resource_id is None
                assert resources.unregister_count == 1
    asyncio.run(run())


def test_setup_and_last_unload_are_serialized():
    async def run():
        hass, resources, coordinators, factory = fixture()
        a = SimpleNamespace(entry_id="a1")
        x = SimpleNamespace(entry_id="x2d")
        gate = asyncio.Event()
        entered = asyncio.Event()
        original_register = resources.async_register

        async def blocked_register():
            entered.set()
            await gate.wait()
            await original_register()

        with patch("custom_components.bambu_lab.BambuDataUpdateCoordinator", side_effect=factory), patch("custom_components.bambu_lab.BambuLabCardRegistration", return_value=resources):
            assert await async_setup_entry(hass, a)
            resources.async_register = blocked_register
            setup = asyncio.create_task(async_setup_entry(hass, x))
            await entered.wait()
            unload = asyncio.create_task(async_unload_entry(hass, a))
            await asyncio.sleep(0)
            assert not unload.done()
            gate.set()
            assert await setup
            assert await unload
            assert resources.resource_id == "original-resource"
            assert resources.unregister_count == 0
    asyncio.run(run())


def test_forward_setup_callback_can_complete_a_service_future():
    async def run():
        hass, resources, _, factory = fixture()
        entry = SimpleNamespace(entry_id="x2d")

        def fire(_event, data):
            hass.data[DOMAIN][SERVICE_CALL_FUTURES][data[SERVICE_CALL_ID]].set_result(True)

        async def forward(_entry, _platforms):
            assert await asyncio.wait_for(
                async_call_service(hass, "start_filament_drying", {}), timeout=1
            )

        hass.bus.fire.side_effect = fire
        hass.config_entries.async_forward_entry_setups.side_effect = forward
        with patch("custom_components.bambu_lab.BambuDataUpdateCoordinator", side_effect=factory), patch("custom_components.bambu_lab.BambuLabCardRegistration", return_value=resources):
            assert await asyncio.wait_for(async_setup_entry(hass, entry), timeout=2)

    asyncio.run(run())


@pytest.mark.parametrize("owner_remains", [False, True])
def test_deferred_registration_requires_a_remaining_owner(owner_remains):
    async def run():
        hass = MagicMock()
        hass.data = {DOMAIN: {"printer": object(), SERVICE_CALL_FUTURES: {}}}
        resources = SimpleNamespace(loaded=False)
        registration = BambuLabCardRegistration(hass)
        registration.async_register_bambu_cards = AsyncMock()
        with patch.object(BambuLabCardRegistration, "lovelace_resources", new_callable=PropertyMock, return_value=resources), patch("custom_components.bambu_lab.frontend.async_call_later") as later:
            await registration.async_wait_for_lovelace_resources()
            callback = later.call_args.args[2]
            if not owner_remains:
                del hass.data[DOMAIN]["printer"]
            resources.loaded = True
            await callback(None)
            assert registration.async_register_bambu_cards.await_count == int(owner_remains)

    asyncio.run(run())


def test_cancelled_setup_releases_its_coordinator_and_resource():
    async def run():
        hass, resources, coordinators, factory = fixture()
        entry = SimpleNamespace(entry_id="printer")
        started = asyncio.Event()

        async def register_until_cancelled():
            resources.resource_id = "original-resource"
            started.set()
            await asyncio.Event().wait()

        resources.async_register = register_until_cancelled
        with patch("custom_components.bambu_lab.BambuDataUpdateCoordinator", side_effect=factory), patch("custom_components.bambu_lab.BambuLabCardRegistration", return_value=resources):
            task = asyncio.create_task(async_setup_entry(hass, entry))
            await started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert "printer" not in hass.data[DOMAIN]
            coordinators["printer"].shutdown.assert_called_once()
            assert resources.resource_id is None

    asyncio.run(run())


def test_first_refresh_failure_cleans_its_coordinator_without_touching_other_entry():
    async def run():
        hass, resources, coordinators, factory = fixture()
        x = SimpleNamespace(entry_id="x2d")
        a = SimpleNamespace(entry_id="a1")

        def make(_hass, entry):
            c = factory(_hass, entry)
            if entry.entry_id == "a1":
                c.async_config_entry_first_refresh.side_effect = RuntimeError("refresh failed")
            return c

        with patch("custom_components.bambu_lab.BambuDataUpdateCoordinator", side_effect=make), patch("custom_components.bambu_lab.BambuLabCardRegistration", return_value=resources):
            assert await async_setup_entry(hass, x)
            with pytest.raises(RuntimeError, match="refresh failed"):
                await async_setup_entry(hass, a)
            assert "a1" not in hass.data[DOMAIN]
            coordinators["a1"].shutdown.assert_called_once()
            coordinators["x2d"].shutdown.assert_not_called()
            hass.config_entries.async_unload_platforms.assert_not_awaited()
            assert resources.resource_id == "original-resource"

    asyncio.run(run())


@pytest.mark.parametrize("cleanup_result", [False, RuntimeError("unload failed")])
def test_failed_setup_retains_owner_when_platform_cleanup_fails(cleanup_result):
    async def run():
        hass, resources, coordinators, factory = fixture()
        a = SimpleNamespace(entry_id="a1")
        x = SimpleNamespace(entry_id="x2d")
        with patch("custom_components.bambu_lab.BambuDataUpdateCoordinator", side_effect=factory), patch("custom_components.bambu_lab.BambuLabCardRegistration", return_value=resources):
            assert await async_setup_entry(hass, x)
            resources.fail_register = True
            if isinstance(cleanup_result, Exception):
                hass.config_entries.async_unload_platforms.side_effect = cleanup_result
            else:
                hass.config_entries.async_unload_platforms.return_value = cleanup_result
            with pytest.raises(HomeAssistantError, match="coordinator retained") as raised:
                await async_setup_entry(hass, a)
            assert isinstance(raised.value.__cause__, RuntimeError)
            assert "a1" in hass.data[DOMAIN] and "x2d" in hass.data[DOMAIN]
            coordinators["a1"].shutdown.assert_not_called()
            coordinators["x2d"].shutdown.assert_not_called()
            assert resources.resource_id == "original-resource"
            assert resources.unregister_count == 0
            retained = coordinators["a1"]
            resources.fail_register = False
            with pytest.raises(HomeAssistantError, match="coordinator already exists"):
                await async_setup_entry(hass, a)
            assert hass.data[DOMAIN]["a1"] is retained
            retained.shutdown.assert_not_called()

    asyncio.run(run())


@pytest.mark.parametrize("point", ["first_refresh", "forward", "start_mqtt"])
def test_cancellation_at_setup_awaits_cleans_own_state(point):
    async def run():
        hass, resources, coordinators, factory = fixture()
        entry = SimpleNamespace(entry_id="printer")
        entered = asyncio.Event()

        async def block(*_args):
            entered.set()
            await asyncio.Event().wait()

        def make(_hass, entry):
            c = factory(_hass, entry)
            if point == "first_refresh":
                c.async_config_entry_first_refresh.side_effect = block
            elif point == "start_mqtt":
                c.start_mqtt.side_effect = block
            return c

        if point == "forward":
            hass.config_entries.async_forward_entry_setups.side_effect = block
        with patch("custom_components.bambu_lab.BambuDataUpdateCoordinator", side_effect=make), patch("custom_components.bambu_lab.BambuLabCardRegistration", return_value=resources):
            task = asyncio.create_task(async_setup_entry(hass, entry))
            await asyncio.wait_for(entered.wait(), timeout=2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert "printer" not in hass.data[DOMAIN]
            coordinators["printer"].shutdown.assert_called_once()
            assert resources.unregister_count == 0
            assert hass.config_entries.async_unload_platforms.await_count == int(point != "first_refresh")

    asyncio.run(run())


@pytest.mark.parametrize("cleanup_result", [False, RuntimeError("unload failed")])
def test_cancelled_setup_preserves_cancellation_and_owner_if_cleanup_fails(cleanup_result):
    async def run():
        hass, resources, coordinators, factory = fixture()
        entry = SimpleNamespace(entry_id="printer")
        entered = asyncio.Event()

        async def block(*_args):
            entered.set()
            await asyncio.Event().wait()

        hass.config_entries.async_forward_entry_setups.side_effect = block
        if isinstance(cleanup_result, Exception):
            hass.config_entries.async_unload_platforms.side_effect = cleanup_result
        else:
            hass.config_entries.async_unload_platforms.return_value = cleanup_result
        with patch("custom_components.bambu_lab.BambuDataUpdateCoordinator", side_effect=factory), patch("custom_components.bambu_lab.BambuLabCardRegistration", return_value=resources):
            task = asyncio.create_task(async_setup_entry(hass, entry))
            await asyncio.wait_for(entered.wait(), timeout=2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert "printer" in hass.data[DOMAIN]
            coordinators["printer"].shutdown.assert_not_called()
            assert resources.unregister_count == 0

    asyncio.run(run())
