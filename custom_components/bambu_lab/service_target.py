"""Turn an action's printer target into the config entry that owns it."""

from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .const import DOMAIN
from .pybambu.utils import normalize_service_target

_device_registry = dr.async_get
_entity_registry = er.async_get


def entry_data_from_target(hass: HomeAssistant, data) -> dict:
    """Return the call data with its device or entity target swapped for entry_id.

    The account actions work on one loaded printer entry. Like every other action,
    they take the printer as a device_id (or one of its entities) target.
    """
    try:
        target = normalize_service_target(data)
    except ValueError as err:
        raise HomeAssistantError(f"Choose one Bambu printer: {err}") from err
    if "entry_id" in target:
        raise HomeAssistantError("Choose the printer as a device, not an entry_id")
    device_id = target.pop("device_id", None)
    entity_id = target.pop("entity_id", None)
    if entity_id is not None:
        entity = _entity_registry(hass).async_get(entity_id)
        entity_device = entity.device_id if entity is not None else None
        if entity_device is None or (
            device_id is not None and device_id != entity_device
        ):
            raise HomeAssistantError(
                "The selected entity does not belong to one Bambu printer"
            )
        device_id = entity_device
    device = (
        _device_registry(hass).async_get(device_id)
        if isinstance(device_id, str)
        else None
    )
    loaded = hass.data.get(DOMAIN, {})
    entries = [
        entry_id
        for entry_id in getattr(device, "config_entries", ())
        if entry_id in loaded
    ]
    if len(entries) != 1:
        raise HomeAssistantError("The selected device is not one loaded Bambu printer")
    return {**target, "entry_id": entries[0]}
