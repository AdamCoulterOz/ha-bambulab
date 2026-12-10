"""Account inventory sensors; printer telemetry remains a separate source."""

from __future__ import annotations

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import UnitOfMass
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .filament_inventory import match_reel


class InventoryEntity(CoordinatorEntity, SensorEntity):
    _attr_has_entity_name = True

    @property
    def device_info(self):
        return DeviceInfo(
            identifiers={(DOMAIN, f"filament_inventory_{self.coordinator.account_id}")},
            manufacturer="Bambu Lab",
            name="Filament inventory",
            model="Account inventory",
        )


class InventorySummary(InventoryEntity):
    _attr_translation_key = "account_filament_reels"
    _attr_icon = "mdi:printer-3d-nozzle"

    def __init__(self, coordinator):
        super().__init__(coordinator)
        self._attr_unique_id = f"filament_inventory_{coordinator.account_id}_count"

    @property
    def available(self):
        # Poll status must remain visible even after a failed refresh.
        return True

    @property
    def native_value(self):
        return len(self.coordinator.data) if self.coordinator.data is not None else None

    @property
    def extra_state_attributes(self):
        return {
            "last_success": self.coordinator.last_success,
            "last_attempt": self.coordinator.last_attempt,
            "last_result": self.coordinator.last_result,
            "snapshot_current": self.coordinator.last_update_success
            and self.coordinator.last_success is not None,
            "quantity_source": "account_report",
            "snapshot_consistency": "not_guaranteed",
            "retrieval_mode": getattr(self.coordinator.data, "retrieval_mode", None),
            "reported_total": getattr(self.coordinator.data, "reported_total", None),
        }


class InventoryReel(InventoryEntity):
    _attr_device_class = SensorDeviceClass.WEIGHT
    _attr_native_unit_of_measurement = UnitOfMass.GRAMS
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:printer-3d-nozzle"

    def __init__(self, coordinator, reel_id):
        super().__init__(coordinator)
        self.reel_id = reel_id
        self._attr_unique_id = (
            f"filament_inventory_{coordinator.account_id}_reel_{reel_id}"
        )
        self._attr_translation_key = "account_filament_reel"
        self._attr_translation_placeholders = {"reel_id": str(reel_id)}

    @property
    def reel(self):
        return (self.coordinator.data or {}).get(self.reel_id)

    @property
    def native_value(self):
        return self.reel.remaining_g if self.reel else None

    @property
    def available(self):
        return super().available and self.reel is not None

    @property
    def extra_state_attributes(self):
        reel = self.reel
        if reel is None:
            return {}
        status, location = match_reel(self.coordinator, reel)
        return {
            "reel_id": reel.id,
            "rfid": reel.rfid,
            "filament_id": reel.filament_id,
            "vendor": reel.vendor,
            "type": reel.material_type,
            "name": reel.name,
            "color": reel.color,
            "colors": reel.colors,
            "total_weight_g": reel.total_g,
            "account_updated_at_unix": reel.updated_at,
            "account_created_at_unix": reel.created_at,
            "reported_account_location": reel.reported_account_location,
            "quantity_source": "account_report",
            "match_status": status,
            "reported_printer_serial": location[0] if location else None,
            "reported_ams_id": location[1] if location else None,
            "reported_slot": location[2] if location else None,
            "match_source": "integration_telemetry_cache",
            "telemetry_receipt_time": None,
            "last_success": self.coordinator.last_success,
        }


class InventoryManager:
    """Platform-owned listener; its lifecycle is independent of entity preferences."""

    def __init__(self, inventory, entry_id, printer, add_entities):
        self.inventory = inventory
        self.entry_id = entry_id
        self.printer = printer
        self.hass = inventory.hass
        self.add_entities = add_entities
        self.entities = {}
        self.summary = None
        self.unsubscribers = []

    def start(self):
        self.unsubscribers.append(self.inventory.async_add_listener(self.reconcile))
        self.unsubscribers.append(self.printer.async_add_listener(self.printer_changed))
        self.reconcile()
        if self.inventory.data is None and not getattr(
            self.inventory, "_initial_refresh_scheduled", False
        ):
            self.inventory._initial_refresh_scheduled = True
            self.hass.async_create_task(self.inventory.async_refresh())

    def stop(self):
        for unsubscribe in self.unsubscribers:
            unsubscribe()
        self.unsubscribers.clear()

    def printer_changed(self):
        self.inventory.changed()

    def reconcile(self):
        if self.inventory.owner != self.entry_id:
            return
        if self.summary is None:
            self.summary = InventorySummary(self.inventory)
            self.add_entities([self.summary])
        data = self.inventory.data
        if data is None:
            return
        added = []
        for reel_id in data:
            if reel_id not in self.entities:
                entity = self.entities[reel_id] = InventoryReel(self.inventory, reel_id)
                added.append(entity)
        if added:
            self.add_entities(added)
        for reel_id in set(self.entities) - set(data):
            entity = self.entities.pop(reel_id)
            if entity.entity_id is not None and entity.hass is not None:
                self.hass.async_create_task(entity.async_remove())
