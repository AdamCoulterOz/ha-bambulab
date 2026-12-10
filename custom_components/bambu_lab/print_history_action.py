"""On-demand account print history for a selected printer."""

from __future__ import annotations

import asyncio
import threading

from homeassistant.core import SupportsResponse
from homeassistant.exceptions import HomeAssistantError

from .const import DOMAIN
from .file_output import destination, publish
from .pybambu.cloud_task_detail import TaskDetailError, fetch_owned_thumbnail
from .pybambu.cloud_task_history import _project_row, get_task_page
from .service_target import entry_data_from_target


def _row(source):
    result = _project_row(source)
    result.pop("deviceId", None)
    return result


async def async_handle_cloud_print_history(hass, data):
    """Read a single bounded task page and filter by the selected printer."""
    if (
        not isinstance(data, dict)
        or not set(data) <= {"entry_id", "offset", "limit"}
        or not isinstance(data.get("entry_id"), str)
        or not data["entry_id"]
    ):
        raise HomeAssistantError("An exact integration entry_id is required")
    offset = data.get("offset", 0)
    limit = data.get("limit", 50)
    if (
        type(offset) is not int
        or not 0 <= offset <= 1000000
        or type(limit) is not int
        or not 1 <= limit <= 100
    ):
        raise HomeAssistantError("Invalid history page bounds")
    entry_id = data["entry_id"]
    coordinator = hass.data.get(DOMAIN, {}).get(entry_id)
    inventory = getattr(coordinator, "inventory", None)
    if inventory is None or entry_id not in inventory.members:
        raise HomeAssistantError("Entry is not connected to a Bambu account")
    serial = coordinator.get_model().info.serial
    if not isinstance(serial, str) or not serial:
        raise HomeAssistantError("The selected printer has no configured serial")
    try:
        page, retrieved_at, error, cached = await hass.async_add_executor_job(
            get_task_page, inventory.cloud, offset, limit
        )
    except (TimeoutError, ValueError) as exc:
        raise HomeAssistantError("Cloud print history is unavailable") from exc
    if error or page is None:
        raise HomeAssistantError(
            "Cloud print history is unavailable; retry after the account read interval"
        )
    if (
        hass.data.get(DOMAIN, {}).get(entry_id) is not coordinator
        or getattr(coordinator, "inventory", None) is not inventory
        or entry_id not in inventory.members
        or coordinator.get_model().info.serial != serial
    ):
        raise HomeAssistantError(
            "The selected account changed during the history request"
        )
    hits = page["hits"]
    total = page.get("total")
    if isinstance(total, bool) or not isinstance(total, int) or total < 0:
        total = None
    result = {
        "tasks": [_row(row) for row in hits if row.get("deviceId") == serial],
        "retrieved_at": retrieved_at,
        "cached": cached,
        "account_page_count": len(hits),
        "account_reported_total": total,
        "page_scope": "first_upstream_account_page",
        "complete_account_history": total is not None and total == len(hits),
    }
    end = offset + len(hits)
    exhausted = (end >= total) if total is not None else (True if not hits else None)
    result.update(
        offset=offset,
        limit=limit,
        exhausted=exhausted,
        next_offset=end if hits and exhausted is not True and end <= 1000000 else None,
        continuation_limited=end > 1000000 and exhausted is not True,
        page_scope="upstream_account_page",
        complete_account_history=offset == 0
        and total is not None
        and total == len(hits),
    )
    return result


def register_cloud_print_history(hass):
    async def handle(call):
        return await async_handle_cloud_print_history(
            hass, entry_data_from_target(hass, call.data)
        )

    hass.services.async_register(
        DOMAIN, "cloud_print_history", handle, supports_response=SupportsResponse.ONLY
    )


async def async_handle_cloud_history_thumbnail(hass, data):
    """Save one owned task's validated thumbnail to an allowed new file."""
    if (
        not isinstance(data, dict)
        or set(data) != {"entry_id", "task_id", "file_path"}
        or not isinstance(data["entry_id"], str)
        or not data["entry_id"]
        or type(data["task_id"]) is not int
        or not 0 < data["task_id"] < 2**63
    ):
        raise HomeAssistantError("An exact entry, task ID and destination are required")
    entry_id = data["entry_id"]
    coordinator = hass.data.get(DOMAIN, {}).get(entry_id)
    inventory = getattr(coordinator, "inventory", None)
    if inventory is None or entry_id not in inventory.members:
        raise HomeAssistantError("Entry is not connected to a Bambu account")
    cloud = inventory.cloud
    serial = coordinator.get_model().info.serial
    token = cloud._auth_token
    if not isinstance(serial, str) or not serial or not token:
        raise HomeAssistantError("Cloud account or printer identity unavailable")
    target = await hass.async_add_executor_job(
        destination, data["file_path"], hass.config.is_allowed_path
    )
    cancelled = threading.Event()

    def current():
        return (
            hass.data.get(DOMAIN, {}).get(entry_id) is coordinator
            and getattr(coordinator, "inventory", None) is inventory
            and entry_id in inventory.members
            and inventory.cloud is cloud
            and cloud._auth_token == token
            and coordinator.get_model().info.serial == serial
        )

    def work():
        image = fetch_owned_thumbnail(cloud, serial, data["task_id"])
        if cancelled.is_set() or not current():
            raise HomeAssistantError("Thumbnail request cancelled")
        result = publish(
            *target, image["bytes"], cancelled, current, hass.config.is_allowed_path
        )
        result["content_type"] = image["content_type"]
        return result

    task = hass.async_add_executor_job(work)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        cancelled.set()
        task.add_done_callback(
            lambda done: None if done.cancelled() else done.exception()
        )
        raise
    except TaskDetailError, OSError, ValueError:
        raise HomeAssistantError("Cloud history thumbnail unavailable") from None


def register_cloud_history_thumbnail(hass):
    async def handle(call):
        return await async_handle_cloud_history_thumbnail(
            hass, entry_data_from_target(hass, call.data)
        )

    hass.services.async_register(
        DOMAIN,
        "cloud_history_thumbnail",
        handle,
        supports_response=SupportsResponse.ONLY,
    )
