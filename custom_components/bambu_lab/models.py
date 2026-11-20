from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import CONNECTION_NETWORK_MAC
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, LOGGER, BRAND
from .coordinator import BambuDataUpdateCoordinator


class BambuLabEntity(CoordinatorEntity[BambuDataUpdateCoordinator]):
    """Defines a base Bambu entity."""

    _attr_has_entity_name = True

    @property
    def control_available(self) -> bool:
        """Whether print-command controls may currently be used."""
        if not super().available:
            return False
        if self.coordinator.client.command_authorization_required:
            return self.coordinator.client.signed_controls_ready
        return True

    async def async_control(self, function, *args):
        """Run signing and durable sequence writes off the event loop."""
        if not self.control_available:
            raise HomeAssistantError("Command authorization is not ready")
        result = await self.coordinator.hass.async_add_executor_job(function, *args)
        if result is False:
            raise HomeAssistantError("Printer command could not be published")

    @property
    def device_info(self) -> DeviceInfo:
        """Return device information about this Bambu  device."""
        return self.coordinator.get_printer_device()


class AMSEntity(CoordinatorEntity[BambuDataUpdateCoordinator]):
    """Defines a base AMS entity."""

    _attr_has_entity_name = True

    @property
    def device_info(self) -> DeviceInfo:
        """Return device information about this AMS entity."""
        return self.coordinator.get_ams_device(self.index)


class VirtualTrayEntity(CoordinatorEntity[BambuDataUpdateCoordinator]):
    """Defines an External Spool entity."""

    _attr_has_entity_name = True

    @property
    def device_info(self) -> DeviceInfo:
        """Return device information about this AMS entity."""
        return self.coordinator.get_virtual_tray_device(self.suffix)


class HotendRackEntity(CoordinatorEntity[BambuDataUpdateCoordinator]):
    """Defines a base Hotend Rack entity."""

    _attr_has_entity_name = True

    @property
    def device_info(self) -> DeviceInfo:
        """Return device information about this Hotend Rack entity."""
        return self.coordinator.get_hotend_rack_device()
