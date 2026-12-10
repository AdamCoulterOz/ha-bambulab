"""Home Assistant action for explicitly requested account filament changes."""

from __future__ import annotations

import asyncio
from threading import Event

from homeassistant.core import SupportsResponse
from homeassistant.exceptions import HomeAssistantError

from .const import DOMAIN
from .pybambu.filament_actions import FilamentCloudError, perform_action, prepare_action
from .service_target import entry_data_from_target

_SERVICE = "filament_manager"
_READS = {"config", "pending"}


async def _run_action(inventory, operation, payload, cancelled):
    """Serialize account actions and refresh after a possible cloud mutation."""
    async with inventory._filament_action_lock:
        if not inventory.members:
            raise HomeAssistantError("The account integration is no longer loaded")
        if cancelled.is_set():
            raise HomeAssistantError("Filament action was cancelled before execution")
        cloud = inventory.cloud

        def execute():
            if cancelled.is_set():
                raise FilamentCloudError(
                    "Filament action was cancelled before execution"
                )
            return perform_action(cloud, operation, payload)

        try:
            response = await inventory.hass.async_add_executor_job(execute)
        except FilamentCloudError as exc:
            if exc.uncertain:
                inventory._generation += 1
                inventory.hass.async_create_task(inventory.async_request_refresh())
            detail = f"HTTP {exc.status}" if exc.status is not None else str(exc)
            if exc.uncertain:
                detail += "; the cloud outcome is uncertain, check the inventory before retrying"
            raise HomeAssistantError(detail) from exc
        if operation not in _READS and inventory.members:
            # A request already underway may represent the pre-write catalogue.
            inventory._generation += 1
            inventory.hass.async_create_task(inventory.async_request_refresh())
        return {"operation": operation, **response}


async def async_handle_filament_action(hass, data):
    """Resolve one loaded account and issue one action."""
    if set(data) - {"entry_id", "operation", "payload"}:
        raise HomeAssistantError("Unknown filament manager action field")
    entry_id = data.get("entry_id")
    operation = data.get("operation")
    payload = data.get("payload", {})
    if not isinstance(entry_id, str) or not entry_id:
        raise HomeAssistantError("entry_id is required")
    if not isinstance(operation, str):
        raise HomeAssistantError("operation is required")
    try:
        prepare_action(operation, payload)
    except ValueError as exc:
        raise HomeAssistantError(str(exc)) from exc
    coordinator = hass.data.get(DOMAIN, {}).get(entry_id)
    inventory = getattr(coordinator, "inventory", None)
    if inventory is None or entry_id not in inventory.members:
        raise HomeAssistantError("Entry is not connected to a Bambu account")
    if operation in {"bind", "unbind", "sync_mappings", "sync_ams"}:
        model = coordinator.get_model()
        if payload.get("devId") != model.info.serial:
            raise HomeAssistantError("devId must match the selected printer")
    if not hasattr(inventory, "_filament_action_lock"):
        inventory._filament_action_lock = asyncio.Lock()
    cancelled = Event()
    task = hass.async_create_task(_run_action(inventory, operation, payload, cancelled))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        cancelled.set()
        # The executor may already have handed off the mutation. Keep the task
        # alive to release the account lock and refresh its inventory on completion.
        task.add_done_callback(
            lambda done: None if done.cancelled() else done.exception()
        )
        raise


def register_filament_action(hass):
    """Register the account-scoped response action for all integration entries."""

    async def handle(call):
        return await async_handle_filament_action(
            hass, entry_data_from_target(hass, call.data)
        )

    hass.services.async_register(
        DOMAIN, _SERVICE, handle, supports_response=SupportsResponse.ONLY
    )
