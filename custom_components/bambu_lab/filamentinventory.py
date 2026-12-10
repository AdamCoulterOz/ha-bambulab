"""Standalone Filament Inventory account coordinator."""
from __future__ import annotations

import copy
from datetime import timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers import device_registry
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    BRAND,
    DOMAIN,
    ENTRY_TYPE,
    ENTRY_TYPE_FILAMENT_INVENTORY,
    ENTRY_TYPE_MAKERWORLD,
    FILAMENT_INVENTORY_DATA,
    LOGGER,
)
from .log_redaction import register_auth_token
from .pybambu.bambu_cloud import BambuCloud
from .pybambu.models import FilamentInventory
from .pybambu.utils import normalize_service_target


async def async_get_filament_inventory(call: ServiceCall) -> dict:
    """Return the latest cloud response for the selected inventory device."""
    try:
        target = normalize_service_target(call.data)
    except ValueError as err:
        return {"error": str(err)}

    device_id = target.get("device_id")
    if not device_id or target.get("entity_id"):
        return {"error": "Specify a filament inventory device_id without an entity_id"}
    registry = device_registry.async_get(call.hass)
    device = registry.async_get(device_id)
    if device is not None:
        for entry_id, coordinator in call.hass.data.get(FILAMENT_INVENTORY_DATA, {}).items():
            if hasattr(device, "config_entry_id"):
                belongs_to_entry = device.config_entry_id == entry_id
            else:
                belongs_to_entry = any(
                    entry_device.id == device.id
                    for entry_device in device_registry.async_entries_for_config_entry(registry, entry_id)
                )
            if belongs_to_entry and (DOMAIN, coordinator.unique_id_prefix) in device.identifiers:
                payload = coordinator.inventory.raw_data
                if payload is None:
                    return {"error": "Filament inventory has not been fetched"}
                return copy.deepcopy(payload)
    return {"error": "Filament inventory device not found"}


class BambuFilamentCoordinator(DataUpdateCoordinator):
    """Poll the account-level filament inventory independently of printers."""

    def __init__(
        self,
        hass: HomeAssistant,
        *,
        entry: ConfigEntry,
        bambu_cloud: BambuCloud,
        interval_minutes: int,
    ) -> None:
        self.entry = entry
        self.bambu_cloud = bambu_cloud
        self.username = entry.data["username"]
        self.inventory = FilamentInventory()
        super().__init__(
            hass,
            LOGGER,
            name=f"{DOMAIN}_filament_inventory",
            update_interval=timedelta(minutes=max(1, int(interval_minutes))),
        )

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, f"filament_inventory_{self.username}")},
            name="Filament Inventory",
            manufacturer=BRAND,
            model="Filament Manager",
        )

    @property
    def unique_id_prefix(self) -> str:
        return f"filament_inventory_{self.username}"

    def _follow_account_token(self) -> None:
        """Use the newest token of a printer signed in to the same account.

        The inventory keeps its own copy of the token, but printers that share the
        account renew theirs, so the copy would otherwise expire."""
        entries = sorted(
            self.hass.config_entries.async_entries(DOMAIN),
            # Printers whose sign-in is managed renew the token, so look at them first.
            key=lambda entry: not (entry.options or {}).get("account_store_id"),
        )
        for entry in entries:
            if entry.disabled_by is not None or entry.data.get(ENTRY_TYPE) in (
                ENTRY_TYPE_MAKERWORLD,
                ENTRY_TYPE_FILAMENT_INVENTORY,
            ):
                continue
            options = entry.options
            token = options.get("auth_token", "")
            region = options.get("region", "")
            email = options.get("email", "")
            if options.get("username", "") != self.username or not token or not region:
                continue
            if token == self.bambu_cloud.auth_token:
                # The preferred source already matches: an older token elsewhere must not win.
                return
            register_auth_token(token)
            self.bambu_cloud = BambuCloud(region, email, self.username, token)
            self.hass.config_entries.async_update_entry(
                self.entry,
                data={
                    **self.entry.data,
                    "region": region,
                    "email": email,
                    "auth_token": token,
                },
            )
            LOGGER.debug("Filament inventory: using the account's renewed token")
            return

    async def _async_update_data(self):
        self._follow_account_token()
        if not self.bambu_cloud.bambu_connected:
            LOGGER.debug("Filament inventory: cloud auth not available; skipping fetch.")
            return self.inventory

        payload = await self.hass.async_add_executor_job(self.bambu_cloud.get_filaments)
        if payload is None:
            raise UpdateFailed("Failed to fetch filament inventory from Bambu cloud")

        self.inventory.update(payload)
        LOGGER.debug("Filament inventory updated: %s spools", self.inventory.total_spool_count)
        return self.inventory
