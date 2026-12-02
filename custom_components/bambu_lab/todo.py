"""To-do list platform: the print queues' tasks across every printer."""
from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .print_queue_overview import PrintQueueTasks, async_claim_overview


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    if async_claim_overview(hass, entry, "todo"):
        async_add_entities([PrintQueueTasks()])
