"""Home Assistant routing and lifecycle for account filament actions."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("homeassistant")
from homeassistant.exceptions import HomeAssistantError

from custom_components.bambu_lab.const import DOMAIN
from custom_components.bambu_lab.filament_actions import async_handle_filament_action


def test_action_targets_one_account_and_refreshes(monkeypatch):
    async def run():
        refreshed = AsyncMock()
        tasks = []

        async def executor(function, *args):
            return function(*args)

        def create(coro):
            task = asyncio.create_task(coro)
            tasks.append(task)
            return task

        hass = SimpleNamespace(
            data={}, async_add_executor_job=executor, async_create_task=create
        )
        inventory = SimpleNamespace(
            hass=hass,
            members={"entry": object()},
            cloud=object(),
            _generation=0,
            async_request_refresh=refreshed,
        )
        model = SimpleNamespace(info=SimpleNamespace(serial="printer"))
        hass.data[DOMAIN] = {
            "entry": SimpleNamespace(inventory=inventory, get_model=lambda: model)
        }
        monkeypatch.setattr(
            "custom_components.bambu_lab.filament_actions.perform_action",
            lambda *args: {"status": "accepted", "data": {}},
        )
        result = await async_handle_filament_action(
            hass, {"entry_id": "entry", "operation": "delete", "payload": {"ids": [42]}}
        )
        await asyncio.gather(*tasks)
        assert result["status"] == "accepted" and inventory._generation == 1
        refreshed.assert_awaited_once()
        with pytest.raises(HomeAssistantError, match="not connected"):
            await async_handle_filament_action(
                hass, {"entry_id": "other", "operation": "config"}
            )
        with pytest.raises(HomeAssistantError, match="match the selected printer"):
            await async_handle_filament_action(
                hass,
                {
                    "entry_id": "entry",
                    "operation": "unbind",
                    "payload": {
                        "devId": "other",
                        "mapping": {
                            "amsId": 0,
                            "amsType": 1,
                            "amsSn": "ams",
                            "slotId": "0",
                        },
                    },
                },
            )

    asyncio.run(run())


def test_inflight_write_survives_caller_cancellation(monkeypatch):
    async def run():
        gate = asyncio.Event()
        refreshed = AsyncMock()
        tasks = []

        async def executor(function, *args):
            result = function(*args)
            await gate.wait()
            return result

        def create(coro):
            task = asyncio.create_task(coro)
            tasks.append(task)
            return task

        hass = SimpleNamespace(
            data={}, async_add_executor_job=executor, async_create_task=create
        )
        inventory = SimpleNamespace(
            hass=hass,
            members={"entry": object()},
            cloud=object(),
            _generation=0,
            async_request_refresh=refreshed,
        )
        hass.data[DOMAIN] = {"entry": SimpleNamespace(inventory=inventory)}
        monkeypatch.setattr(
            "custom_components.bambu_lab.filament_actions.perform_action",
            lambda *args: {"status": "accepted", "data": {}},
        )
        caller = asyncio.create_task(
            async_handle_filament_action(
                hass,
                {"entry_id": "entry", "operation": "delete", "payload": {"ids": [42]}},
            )
        )
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        gate.set()
        await tasks[0]
        await asyncio.gather(*tasks[1:])
        refreshed.assert_awaited_once()
        assert inventory._generation == 1

    asyncio.run(run())


def test_cancelled_queued_action_does_not_write(monkeypatch):
    async def run():
        tasks = []
        writes = []

        async def executor(function, *args):
            return function(*args)

        def create(coro):
            task = asyncio.create_task(coro)
            tasks.append(task)
            return task

        hass = SimpleNamespace(
            data={}, async_add_executor_job=executor, async_create_task=create
        )
        lock = asyncio.Lock()
        await lock.acquire()
        inventory = SimpleNamespace(
            hass=hass,
            members={"entry": object()},
            cloud=object(),
            _generation=0,
            async_request_refresh=AsyncMock(),
            _filament_action_lock=lock,
        )
        hass.data[DOMAIN] = {"entry": SimpleNamespace(inventory=inventory)}
        monkeypatch.setattr(
            "custom_components.bambu_lab.filament_actions.perform_action",
            lambda *args: writes.append(args),
        )
        caller = asyncio.create_task(
            async_handle_filament_action(
                hass,
                {"entry_id": "entry", "operation": "delete", "payload": {"ids": [42]}},
            )
        )
        await asyncio.sleep(0)
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        lock.release()
        with pytest.raises(HomeAssistantError, match="cancelled"):
            await tasks[0]
        assert writes == []

    asyncio.run(run())
