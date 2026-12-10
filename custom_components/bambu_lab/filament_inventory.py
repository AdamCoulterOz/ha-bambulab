"""Read-only account filament inventory and per-account polling lifecycle."""

from __future__ import annotations

import asyncio
import hashlib
from datetime import timedelta

from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import DOMAIN, LOGGERFORHA
from .pybambu.filament_inventory import canonical_rfid, fetch_snapshot

SCAN_INTERVAL = timedelta(minutes=15)
MAX_INTERVAL = timedelta(hours=2)
_KEY = f"{DOMAIN}_filament_accounts"


def account_key(entry):
    options = getattr(entry, "options", {})
    username = options.get("username", "")
    if not options.get("auth_token") or not username:
        return None
    region = "china" if options.get("region") == "China" else "global"
    return hashlib.sha256((region + "\0" + username).encode()).hexdigest()


class InventoryCoordinator(DataUpdateCoordinator):
    def __init__(self, hass, key, cloud):
        super().__init__(
            hass,
            LOGGERFORHA,
            config_entry=None,
            name=f"{DOMAIN}_filament_inventory",
            update_interval=SCAN_INTERVAL,
        )
        self.account_id = key
        self.cloud = cloud
        self.members = {}
        self.last_success = None
        self.last_attempt = None
        self.last_result = "never"
        self._fetch_task = None
        self._generation = 0

    async def _async_update_data(self):
        self.last_attempt = dt_util.utcnow()
        generation = self._generation
        try:
            if self._fetch_task is not None and not self._fetch_task.done():
                raise ValueError("previous inventory request is still running")
            self._fetch_generation = generation
            self._fetch_task = self.hass.async_add_executor_job(
                fetch_snapshot, self.cloud
            )
            self._fetch_task.add_done_callback(self._fetch_finished)
            result = await asyncio.wait_for(
                asyncio.shield(self._fetch_task), timeout=30
            )
            if generation != self._generation or not self.members:
                raise ValueError("account ownership changed during inventory request")
        except (TimeoutError, Exception) as exc:
            self.last_result = "failed"
            self.update_interval = min(
                (self.update_interval or SCAN_INTERVAL) * 2, MAX_INTERVAL
            )
            raise UpdateFailed(
                f"Filament inventory refresh failed ({type(exc).__name__})"
            ) from exc
        self.last_success = dt_util.utcnow()
        self.last_result = "complete"
        self.update_interval = SCAN_INTERVAL
        return result

    def _fetch_finished(self, task):
        if not task.cancelled():
            task.exception()  # Retrieve exceptions even after the deadline.
        if self.members and self._fetch_generation != self._generation:
            self.hass.async_create_task(self.async_request_refresh())
        if not self.members:
            registry = self.hass.data.get(_KEY, {})
            if registry.get(self.account_id) is self:
                registry.pop(self.account_id, None)

    @property
    def owner(self):
        return next(iter(self.members), None)

    def changed(self):
        self.async_update_listeners()


def acquire(hass, entry, cloud):
    key = account_key(entry)
    if key is None:
        return None
    registry = hass.data.setdefault(_KEY, {})
    inventory = registry.get(key)
    if inventory is None:
        inventory = registry[key] = InventoryCoordinator(hass, key, cloud)
    if not inventory.members:
        inventory._initial_refresh_scheduled = False
        inventory.cloud = cloud
        inventory._generation += 1
    inventory.members[entry.entry_id] = cloud
    inventory.changed()
    return inventory


def release(hass, entry, inventory):
    # Only an inventory that acquire() handed out has members to release.
    if not isinstance(inventory, InventoryCoordinator):
        return
    was_owner = inventory.owner == entry.entry_id
    inventory.members.pop(entry.entry_id, None)
    if was_owner:
        inventory._generation += 1
    if inventory.members:
        inventory.cloud = inventory.members[inventory.owner]
        # Release is called only after the old entry platform has unloaded. Move
        # every account entity, including disabled ones, before electing additions.
        registry = er.async_get(hass)
        prefix = f"filament_inventory_{inventory.account_id}_"
        for item in er.async_entries_for_config_entry(registry, entry.entry_id):
            if item.platform == DOMAIN and item.unique_id.startswith(prefix):
                registry.async_update_entity(
                    item.entity_id, config_entry_id=inventory.owner
                )
        inventory.changed()
    elif inventory._fetch_task is None or inventory._fetch_task.done():
        hass.data.get(_KEY, {}).pop(inventory.account_id, None)


def match_reel(inventory, reel):
    """Join only one valid RFID to one currently reported tray UUID."""
    if not reel.rfid:
        return "unlinked", None
    if sum(r.rfid == reel.rfid for r in (inventory.data or {}).values()) != 1:
        return "ambiguous", None
    matches = []
    for entry_id in inventory.members:
        coordinator = inventory.hass.data.get(DOMAIN, {}).get(entry_id)
        if coordinator is None:
            return "telemetry_unavailable", None
        if not coordinator.client.connected:
            return "telemetry_unavailable", None
        model = coordinator.get_model()
        for ams_id, unit in model.ams.data.items():
            for slot, tray in enumerate(unit.tray):
                if not tray.empty and canonical_rfid(tray.tray_uuid) == reel.rfid:
                    matches.append((model.info.serial, ams_id, slot + 1))
        for slot, tray in enumerate(model.external_spool):
            if not tray.empty and canonical_rfid(tray.tray_uuid) == reel.rfid:
                matches.append((model.info.serial, "external", slot + 1))
    if len(matches) > 1:
        return "ambiguous", None
    if not matches:
        return "unlinked", None
    return "matched", matches[0]
