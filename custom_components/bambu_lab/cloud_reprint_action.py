# SPDX-License-Identifier: MIT
"""Explicit provider completed-job reference dispatch action."""

import asyncio
import re
from copy import deepcopy

from homeassistant.core import SupportsResponse
from homeassistant.exceptions import HomeAssistantError

from .const import DOMAIN
from .pybambu.cloud_reprint_dispatch import execute_reference
from .pybambu.project_jobs import ProjectAuthority
from .service_target import entry_data_from_target


async def async_handle_cloud_reprint(hass, data):
    if (
        not isinstance(data, dict)
        or not {
            "entry_id",
            "task_id",
            "handy_os_version",
            "confirm_original_job_reference",
        }
        <= set(data)
        or not set(data)
        <= {
            "entry_id",
            "task_id",
            "handy_os_version",
            "confirm_original_job_reference",
            "current_mapping",
        }
        or not isinstance(data["entry_id"], str)
        or not data["entry_id"]
        or data["confirm_original_job_reference"] is not True
        or not isinstance(data["handy_os_version"], str)
        or not re.fullmatch(r"[A-Za-z0-9 ._-]{1,64}", data["handy_os_version"])
        or not (
            (type(data["task_id"]) is int and 0 < data["task_id"] <= 2**53 - 1)
            or (
                isinstance(data["task_id"], str)
                and re.fullmatch(r"[1-9]\d{0,19}", data["task_id"])
            )
        )
    ):
        raise HomeAssistantError(
            "An exact task and explicit original-job confirmation are required"
        )
    if "current_mapping" in data and (
        not isinstance(data["current_mapping"], list)
        or not 1 <= len(data["current_mapping"]) <= 64
    ):
        raise HomeAssistantError(
            "Current mapping must contain explicit slot selections"
        )
    mapping = deepcopy(data.get("current_mapping"))
    entry_id = data["entry_id"]
    coordinator = hass.data.get(DOMAIN, {}).get(entry_id)
    inventory = getattr(coordinator, "inventory", None)
    if inventory is None or entry_id not in inventory.members:
        raise HomeAssistantError("Entry is not connected to a Bambu account")
    client = coordinator.client
    cloud = inventory.cloud
    serial = client._serial
    token = cloud._auth_token
    if not token or client._config.get("auth_token") != token:
        raise HomeAssistantError("Account authority unavailable")
    authority = ProjectAuthority(timeout=120)
    coordinator._project_authorities.add(authority)

    def current():
        return (
            hass.data.get(DOMAIN, {}).get(entry_id) is coordinator
            and not coordinator._shutdown
            and not getattr(coordinator, "_project_dispatch_uncertain", False)
            and getattr(coordinator, "inventory", None) is inventory
            and entry_id in inventory.members
            and inventory.cloud is cloud
            and cloud._auth_token == token
            and coordinator.client is client
            and client._serial == serial
        )

    def work():
        if not coordinator._project_job_lock.acquire(blocking=False):
            return {
                "status": "failed",
                "print_outcome": "not_sent",
                "reason": "project_operation_busy",
            }
        try:
            if getattr(coordinator, "_project_dispatch_uncertain", False):
                return {
                    "status": "failed",
                    "print_outcome": "not_sent",
                    "reason": "previous_dispatch_uncertain",
                    "reload_required": True,
                }
            return execute_reference(
                client,
                cloud,
                data["task_id"],
                data["handy_os_version"],
                authority,
                coordinator._project_dispatch_tracker,
                current,
                mapping,
            )
        finally:
            coordinator._project_job_lock.release()

    try:
        future = hass.async_add_executor_job(work)
    except BaseException:
        coordinator._project_authorities.discard(authority)
        raise

    def settled(done):
        coordinator._project_authorities.discard(authority)
        if not done.cancelled():
            done.exception()

    future.add_done_callback(settled)
    try:
        return await asyncio.wait_for(
            asyncio.shield(future), timeout=authority.remaining()
        )
    except TimeoutError:
        result = authority.cancel()
        if result.get("print_outcome") == "unknown":
            coordinator._project_dispatch_tracker.mark_current_uncertain()
        return result
    except asyncio.CancelledError:
        result = authority.cancel()
        if result.get("print_outcome") == "unknown":
            coordinator._project_dispatch_tracker.mark_current_uncertain()
        raise


def register_cloud_reprint(hass):
    async def handle(call):
        return await async_handle_cloud_reprint(
            hass, entry_data_from_target(hass, call.data)
        )

    hass.services.async_register(
        DOMAIN,
        "cloud_reprint_completed_job",
        handle,
        supports_response=SupportsResponse.ONLY,
    )
