"""Account lifecycle and source provenance for filament inventory."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("homeassistant")
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.bambu_lab.const import DOMAIN
from custom_components.bambu_lab.filament_entities import (
    InventoryReel,
    InventorySummary,
)
from custom_components.bambu_lab.filament_inventory import (
    account_key,
    acquire,
    match_reel,
    release,
)
from custom_components.bambu_lab.pybambu.filament_inventory import parse_reel


async def _initialized():
    """Newer Home Assistant waits for config entries while loading the entity registry."""


def entry(entry_id, region="Global"):
    return SimpleNamespace(
        entry_id=entry_id,
        pref_disable_new_entities=False,
        pref_disable_polling=False,
        disabled_by=None,
        options={"username": "u_123", "auth_token": "private", "region": region},
    )


def reel(reel_id=1, rfid="ab" * 16, weight=0):
    return parse_reel({"id": reel_id, "RFID": rfid, "netWeight": weight})


def test_account_key_canonical_and_private():
    assert account_key(entry("one", "Global")) == account_key(entry("two", "US"))
    assert account_key(entry("one", "China")) != account_key(entry("two", "Global"))
    assert "123" not in account_key(entry("one"))


def test_real_registry_handoff_keeps_unique_id_and_user_name(tmp_path):
    async def run():
        hass = HomeAssistant(str(tmp_path))
        dr.async_setup(hass)
        await dr.async_load(hass, load_empty=True)
        hass.config_entries = SimpleNamespace(async_wait_initialized=_initialized)
        await er.async_load(hass, load_empty=True)
        reg = er.async_get(hass)
        a, b = entry("a"), entry("b")
        hass.config_entries = SimpleNamespace(
            async_get_entry=lambda key: {"a": a, "b": b}.get(key)
        )
        inventory = acquire(hass, a, MagicMock())
        assert acquire(hass, b, MagicMock()) is inventory
        unique = f"filament_inventory_{inventory.account_id}_reel_42"
        original = reg.async_get_or_create("sensor", DOMAIN, unique, config_entry=a)
        reg.async_update_entity(original.entity_id, name="My reel")
        release(hass, a, inventory)
        moved = reg.async_get(original.entity_id)
        assert moved.config_entry_id == "b" and moved.name == "My reel"
        again = reg.async_get_or_create("sensor", DOMAIN, unique, config_entry=b)
        assert again.entity_id == original.entity_id
        release(hass, b, inventory)
        await hass.async_stop(force=True)

    asyncio.run(run())


def test_unique_match_and_disconnect(tmp_path):
    async def run():
        hass = HomeAssistant(str(tmp_path))
        a = entry("a")
        inv = acquire(hass, a, MagicMock())
        obj = reel()
        inv.data = {obj.id: obj}
        tray = SimpleNamespace(empty=False, tray_uuid="AB" * 16)
        model = SimpleNamespace(
            info=SimpleNamespace(serial="printer"),
            ams=SimpleNamespace(data={0: SimpleNamespace(tray=[tray])}),
            external_spool=[],
        )
        client = SimpleNamespace(connected=True)
        hass.data[DOMAIN] = {
            "a": SimpleNamespace(client=client, get_model=lambda: model)
        }
        assert match_reel(inv, obj) == ("matched", ("printer", 0, 1))
        model.ams.data[0].tray.append(tray)
        assert match_reel(inv, obj) == ("ambiguous", None)
        model.ams.data[0].tray.pop()
        client.connected = False
        assert match_reel(inv, obj) == ("telemetry_unavailable", None)
        inv.members.clear()
        await hass.async_stop(force=True)

    asyncio.run(run())


def test_quantity_availability_and_status_after_failed_poll(tmp_path):
    async def run():
        hass = HomeAssistant(str(tmp_path))
        inv = acquire(hass, entry("a"), MagicMock())
        obj = reel(weight=0)
        inv.data = {obj.id: obj}
        inv.last_update_success = False
        summary, sensor = InventorySummary(inv), InventoryReel(inv, obj.id)
        assert summary.available and summary.native_value == 1
        assert (
            summary.extra_state_attributes["snapshot_consistency"] == "not_guaranteed"
        )
        assert sensor.native_value == 0 and not sensor.available
        inv.members.clear()
        await hass.async_stop(force=True)

    asyncio.run(run())


def test_old_owner_response_rejected_and_new_cloud_reused(tmp_path):
    async def run():
        hass = HomeAssistant(str(tmp_path))
        a, b = entry("a"), entry("b")
        old, new = MagicMock(), MagicMock()
        inv = acquire(hass, a, old)
        future = asyncio.get_running_loop().create_future()
        second = asyncio.get_running_loop().create_future()
        calls = []

        def executor(fn, cloud):
            calls.append(cloud)
            return future if len(calls) == 1 else second

        hass.async_add_executor_job = executor
        inv.async_request_refresh = AsyncMock()
        task = asyncio.create_task(inv._async_update_data())
        await asyncio.sleep(0)
        release(hass, a, inv)
        assert acquire(hass, b, new) is inv
        future.set_result({"1": reel()})
        with pytest.raises(UpdateFailed):
            await task
        assert inv.data is None and inv.last_success is None
        task2 = asyncio.create_task(inv._async_update_data())
        await asyncio.sleep(0)
        second.set_result({"2": reel(2)})
        assert "2" in await task2
        assert calls == [old, new]
        inv.members.clear()
        await hass.async_stop(force=True)

    asyncio.run(run())


def test_reconcile_adds_and_removes_only_after_snapshot():
    from unittest.mock import AsyncMock

    from custom_components.bambu_lab.filament_entities import InventoryManager

    async def run():
        a = entry("a")
        inventory = MagicMock()
        inventory.owner = a.entry_id
        inventory.account_id = "opaque"
        inventory.data = None
        additions = []
        manager = InventoryManager(inventory, a.entry_id, MagicMock(), additions.extend)
        manager.hass = SimpleNamespace(async_create_task=asyncio.create_task)
        manager.reconcile()
        assert len(additions) == 1 and not manager.entities
        item = reel()
        inventory.data = {item.id: item}
        manager.reconcile()
        assert len(additions) == 2 and item.id in manager.entities
        removed = manager.entities[item.id]
        removed.async_remove = AsyncMock()
        removed.entity_id = "sensor.test_reel"
        removed.hass = manager.hass
        # A failed refresh retains data; no deletion occurs.
        inventory.last_update_success = False
        manager.reconcile()
        removed.async_remove.assert_not_called()
        inventory.data = {}
        manager.reconcile()
        await asyncio.sleep(0)
        removed.async_remove.assert_awaited_once()

    asyncio.run(run())


def test_real_platform_states_and_handoff(tmp_path):
    import logging
    from datetime import timedelta

    from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
    from homeassistant.helpers.entity_platform import EntityPlatform

    from custom_components.bambu_lab.filament_entities import InventoryManager

    async def run():
        hass = HomeAssistant(str(tmp_path))
        dr.async_setup(hass)
        await dr.async_load(hass, load_empty=True)
        hass.config_entries = SimpleNamespace(async_wait_initialized=_initialized)
        await er.async_load(hass, load_empty=True)
        a, b = entry("a"), entry("b")
        a.domain = b.domain = DOMAIN
        hass.config_entries = SimpleNamespace(
            async_get_entry=lambda key: {"a": a, "b": b}.get(key)
        )
        inv = acquire(hass, a, MagicMock())
        acquire(hass, b, MagicMock())
        inv.data = {"1": reel(weight=None)}
        inv.last_update_success = True
        printers = [MagicMock(), MagicMock()]
        platforms, managers, tasks = [], [], []
        for e, printer in zip((a, b), printers, strict=True):
            platform = EntityPlatform(
                hass=hass,
                logger=logging.getLogger(__name__),
                domain="sensor",
                platform_name=DOMAIN,
                platform=None,
                scan_interval=timedelta(seconds=30),
                entity_namespace=None,
            )
            platform.config_entry = e
            platforms.append(platform)

            def add(entities, p=platform):
                tasks.append(asyncio.create_task(p.async_add_entities(entities)))

            manager = InventoryManager(inv, e.entry_id, printer, add)
            managers.append(manager)
            manager.start()
        while tasks:
            await tasks.pop(0)
        state = next(
            s
            for s in hass.states.async_all("sensor")
            if s.attributes.get("reel_id") == "1"
        )
        assert state.state == STATE_UNKNOWN
        reel_entity = next(
            entity
            for entity in platforms[0].entities.values()
            if isinstance(entity, InventoryReel)
        )
        inv.data = {"1": reel(weight=0)}
        reel_entity.async_write_ha_state()
        assert hass.states.get(state.entity_id).state == "0.0"
        inv.last_update_success = False
        reel_entity.async_write_ha_state()
        assert hass.states.get(state.entity_id).state == STATE_UNAVAILABLE
        inv.last_update_success = True
        await platforms[0].async_reset()
        managers[0].stop()
        release(hass, a, inv)
        while tasks:
            await tasks.pop(0)
        assert state.entity_id in platforms[1].entities
        assert er.async_get(hass).async_get(state.entity_id).config_entry_id == "b"
        await platforms[1].async_reset()
        managers[1].stop()
        release(hass, b, inv)
        await hass.async_stop(force=True)

    asyncio.run(run())


def test_disabled_new_entities_do_not_disable_account_polling(tmp_path):
    import logging
    from datetime import timedelta

    from homeassistant.helpers.entity_platform import EntityPlatform

    from custom_components.bambu_lab.filament_entities import InventoryManager

    async def run():
        hass = HomeAssistant(str(tmp_path))
        dr.async_setup(hass)
        await dr.async_load(hass, load_empty=True)
        hass.config_entries = SimpleNamespace(async_wait_initialized=_initialized)
        await er.async_load(hass, load_empty=True)
        a = entry("a")
        a.domain = DOMAIN
        a.pref_disable_new_entities = True
        hass.config_entries = SimpleNamespace(
            async_get_entry=lambda key: a if key == "a" else None
        )
        inv = acquire(hass, a, MagicMock())
        inv.async_refresh = AsyncMock()
        platform = EntityPlatform(
            hass=hass,
            logger=logging.getLogger(__name__),
            domain="sensor",
            platform_name=DOMAIN,
            platform=None,
            scan_interval=timedelta(seconds=30),
            entity_namespace=None,
        )
        platform.config_entry = a
        tasks = []

        def add(entities):
            tasks.append(asyncio.create_task(platform.async_add_entities(entities)))

        manager = InventoryManager(inv, a.entry_id, MagicMock(), add)
        manager.start()
        await asyncio.sleep(0)
        while tasks:
            await tasks.pop(0)
        inv.async_refresh.assert_awaited_once()
        assert not platform.entities
        await platform.async_reset()
        manager.stop()
        release(hass, a, inv)
        await hass.async_stop(force=True)

    asyncio.run(run())


def test_manual_reel_account_location_is_not_an_rfid_match(tmp_path):
    async def run():
        hass = HomeAssistant(str(tmp_path))
        inv = acquire(hass, entry("a"), MagicMock())
        item = parse_reel(
            {
                "id": 7,
                "RFID": None,
                "netWeight": 100,
                "inPrinter": True,
                "devId": "printer",
                "amsSn": None,
                "amsId": -1,
                "amsType": "external",
                "slotId": 1,
                "deviceName": "Printer",
            }
        )
        inv.data = {item.id: item}
        attributes = InventoryReel(inv, item.id).extra_state_attributes
        assert attributes["match_status"] == "unlinked"
        assert attributes["reported_printer_serial"] is None
        assert attributes["reported_account_location"] == {
            "in_printer": True,
            "device_id": "printer",
            "ams_serial": None,
            "ams_id": -1,
            "ams_type": "external",
            "slot_id": 1,
            "device_name": "Printer",
            "source": "account_report",
            "freshness": "not_guaranteed",
        }
        inv.members.clear()
        await hass.async_stop(force=True)

    asyncio.run(run())


def test_inventory_entity_names_come_from_the_translations():
    import json
    from pathlib import Path

    from custom_components.bambu_lab.filament_entities import (
        InventoryReel,
        InventorySummary,
    )

    strings = json.loads(
        (
            Path(__file__).parents[1]
            / "custom_components/bambu_lab/translations/en.json"
        ).read_text()
    )["entity"]["sensor"]
    coordinator = SimpleNamespace(account_id="acct")
    reel_entity = InventoryReel(coordinator, "R1")
    summary = InventorySummary(coordinator)

    assert strings[summary.translation_key]["name"] == "Filament reels"
    assert (
        strings[reel_entity.translation_key]["name"].format(
            **reel_entity.translation_placeholders
        )
        == "Reel R1 remaining"
    )
