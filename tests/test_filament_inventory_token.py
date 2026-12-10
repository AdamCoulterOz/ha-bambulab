"""The standalone filament inventory follows the account's renewed token."""

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

pytest.importorskip("homeassistant")

from custom_components.bambu_lab import filamentinventory
from custom_components.bambu_lab.const import ENTRY_TYPE, ENTRY_TYPE_FILAMENT_INVENTORY
from custom_components.bambu_lab.filamentinventory import BambuFilamentCoordinator


def _printer(token, store_id=None, username="u_1", disabled_by=None):
    options = {
        "region": "Global",
        "email": "e",
        "username": username,
        "auth_token": token,
    }
    if store_id:
        options["account_store_id"] = store_id
    return SimpleNamespace(data={}, options=options, disabled_by=disabled_by)


def _coordinator(printers, token="old"):
    inventory_entry = SimpleNamespace(
        data={
            ENTRY_TYPE: ENTRY_TYPE_FILAMENT_INVENTORY,
            "region": "Global",
            "email": "e",
            "username": "u_1",
            "auth_token": token,
        },
        options={},
        disabled_by=None,
    )

    def update_entry(entry, data):
        entry.data = data

    config_entries = MagicMock()
    config_entries.async_entries.return_value = [inventory_entry, *printers]
    config_entries.async_update_entry.side_effect = update_entry
    coordinator = object.__new__(BambuFilamentCoordinator)
    coordinator.hass = SimpleNamespace(config_entries=config_entries)
    coordinator.entry = inventory_entry
    coordinator.username = "u_1"
    coordinator.bambu_cloud = filamentinventory.BambuCloud("Global", "e", "u_1", token)
    coordinator.inventory = MagicMock()
    return coordinator, inventory_entry


def test_inventory_uses_the_managed_account_token():
    coordinator, inventory_entry = _coordinator(
        [
            _printer("stale"),
            _printer("renewed", store_id="store"),
            _printer("other", username="u_2"),
        ]
    )

    coordinator._follow_account_token()

    assert coordinator.bambu_cloud.auth_token == "renewed"
    assert inventory_entry.data["auth_token"] == "renewed"


def test_inventory_keeps_its_token_without_a_matching_printer():
    coordinator, inventory_entry = _coordinator(
        [_printer("disabled", disabled_by="user"), _printer("other", username="u_2")]
    )

    coordinator._follow_account_token()

    assert coordinator.bambu_cloud.auth_token == "old"
    coordinator.hass.config_entries.async_update_entry.assert_not_called()


def test_refresh_fetches_with_the_renewed_token(monkeypatch):
    coordinator, _ = _coordinator([_printer("renewed", store_id="store")])
    seen = []

    async def executor(func, *args):
        seen.append(coordinator.bambu_cloud.auth_token)
        return {"hits": []}

    coordinator.hass.async_add_executor_job = executor
    asyncio.run(coordinator._async_update_data())

    assert seen == ["renewed"]


def test_inventory_does_not_alternate_between_tokens():
    coordinator, inventory_entry = _coordinator(
        [_printer("renewed", store_id="store"), _printer("stale")], token="renewed"
    )

    for _ in range(3):
        coordinator._follow_account_token()

    assert coordinator.bambu_cloud.auth_token == "renewed"
    coordinator.hass.config_entries.async_update_entry.assert_not_called()
