# SPDX-License-Identifier: MIT
"""Explicit response-only remote camera and printer file actions."""

from __future__ import annotations

import asyncio
import os
import re
import stat
import threading
from pathlib import Path

from homeassistant.core import SupportsResponse
from homeassistant.exceptions import HomeAssistantError

from .const import DOMAIN
from .file_output import destination as _destination
from .file_output import publish as _publish
from .pybambu.tutk import RemoteMediaError, run_remote, run_remote_archive
from .pybambu.tutk_direct.mutations import MutationFailure
from .service_target import entry_data_from_target

_NAMES = (
    "remote_camera_snapshot",
    "remote_list_files",
    "remote_download_file",
    "remote_upload_file",
    "remote_delete_file",
    "remote_archive_members",
    "remote_archive_extract",
)


def _source(path, is_allowed_path, cancelled, current):
    """Read an allowed bounded regular file through no-follow directory handles."""
    if (
        not isinstance(path, str)
        or not os.path.isabs(path)
        or len(path) > 4096
        or "\x00" in path
        or os.path.normpath(path) != os.path.realpath(path)
        or not is_allowed_path(path)
    ):
        raise HomeAssistantError("An allowed regular source file is required")
    parts = Path(path).parts
    handles = []
    try:
        directory = os.open(parts[0], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        handles.append(directory)
        for part in parts[1:-1]:
            directory = os.open(
                part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory
            )
            handles.append(directory)
        fd = os.open(
            parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
        )
        handles.append(fd)
        before = os.fstat(fd)
        if (
            not stat.S_ISREG(before.st_mode)
            or not 0 < before.st_size <= 16 * 1024 * 1024
        ):
            raise HomeAssistantError("Source must be a bounded regular file")
        data = bytearray()
        while len(data) <= 16 * 1024 * 1024:
            if cancelled.is_set() or not current():
                raise HomeAssistantError("Remote operation cancelled")
            chunk = os.read(fd, min(1024 * 1024, 16 * 1024 * 1024 + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
        after = os.fstat(fd)
        named = os.stat(parts[-1], dir_fd=directory, follow_symlinks=False)
        verify = os.open(parts[0], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for component in parts[1:-1]:
                next_fd = os.open(
                    component,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                    dir_fd=verify,
                )
                os.close(verify)
                verify = next_fd
            original_parent = os.fstat(directory)
            latest_parent = os.fstat(verify)
            if (original_parent.st_dev, original_parent.st_ino) != (
                latest_parent.st_dev,
                latest_parent.st_ino,
            ):
                raise HomeAssistantError("Source parent changed during snapshot")
            latest = os.stat(parts[-1], dir_fd=verify, follow_symlinks=False)
            if (latest.st_dev, latest.st_ino) != (before.st_dev, before.st_ino):
                raise HomeAssistantError("Source changed during snapshot")
        finally:
            os.close(verify)
        if (
            len(data) != before.st_size
            or (
                before.st_dev,
                before.st_ino,
                before.st_size,
                before.st_mtime_ns,
                before.st_ctime_ns,
            )
            != (
                after.st_dev,
                after.st_ino,
                after.st_size,
                after.st_mtime_ns,
                after.st_ctime_ns,
            )
            or (named.st_dev, named.st_ino) != (before.st_dev, before.st_ino)
            or not is_allowed_path(path)
            or cancelled.is_set()
            or not current()
        ):
            raise HomeAssistantError("Source changed during snapshot")
        return bytes(data), parts[-1]
    except OSError:
        raise HomeAssistantError("Cannot securely read source file") from None
    finally:
        for fd in reversed(handles):
            os.close(fd)


async def async_handle_remote_action(hass, name, data):
    """Resolve one loaded entry and return only safe file or listing metadata."""
    if name not in _NAMES or not isinstance(data, dict):
        raise HomeAssistantError("Invalid remote action")
    fields = {
        "remote_camera_snapshot": {"file_path"},
        "remote_list_files": {"kind", "storage"},
        "remote_download_file": {"path", "file_path"},
        "remote_upload_file": {"file_path", "storage", "allow_history_rotation"},
        "remote_delete_file": {"path", "kind", "storage", "confirm", "expected_size"},
        "remote_archive_members": {"path", "offset", "limit"},
        "remote_archive_extract": {"path", "member", "file_path"},
    }
    if set(data) - ({"entry_id", "handy_os_version"} | fields[name]):
        raise HomeAssistantError("Unknown remote action field")
    entry_id, os_version = data.get("entry_id"), data.get("handy_os_version")
    if (
        not isinstance(entry_id, str)
        or not entry_id
        or not isinstance(os_version, str)
        or not re.fullmatch(r"[A-Za-z0-9 ._-]{1,64}", os_version)
    ):
        raise HomeAssistantError("An exact entry_id and Handy OS version are required")
    coordinator = hass.data.get(DOMAIN, {}).get(entry_id)
    inventory = getattr(coordinator, "inventory", None)
    if inventory is None or entry_id not in inventory.members:
        raise HomeAssistantError("Entry is not connected to a Bambu account")
    cloud = inventory.cloud
    account_identity = (
        getattr(cloud, "username", None),
        getattr(cloud, "auth_token", None),
        getattr(cloud, "_region", None),
    )
    serial = coordinator.get_model().info.serial
    directory = getattr(coordinator.client, "_config", {}).get("signing_path")
    if not directory or not isinstance(serial, str) or not serial:
        raise HomeAssistantError("The selected entry lacks signing or printer identity")
    if os.environ.get("BAMBU_TUTK_ENABLED") != "true":
        raise HomeAssistantError("Remote camera and file transport is not enabled")
    lock_file = os.environ.get("BAMBU_TUTK_OPERATION_LOCK_FILE", "")
    if not lock_file:
        raise HomeAssistantError("Remote camera and file transport is not configured")
    destination = None
    if name in (
        "remote_camera_snapshot",
        "remote_download_file",
        "remote_archive_extract",
    ):
        destination = await hass.async_add_executor_job(
            _destination, data.get("file_path"), hass.config.is_allowed_path
        )
    path = data.get("path")
    if name in (
        "remote_download_file",
        "remote_delete_file",
        "remote_archive_members",
        "remote_archive_extract",
    ):
        if (
            not isinstance(path, str)
            or not path.startswith("/")
            or len(path) > 1024
            or re.search(r"[\x00-\x1f\x7f]", path)
            or any(p in (".", "..") for p in path.split("/"))
        ):
            raise HomeAssistantError("Invalid printer file path")
    if name in ("remote_list_files", "remote_delete_file"):
        kind, storage = data.get("kind"), data.get("storage", "")
        if kind not in ("model", "video", "timelapse") or storage not in (
            "",
            "internal",
            "external",
            "emmc",
            "udisk",
            "sdcard",
            "usb",
        ):
            raise HomeAssistantError("Invalid remote file selector")
    if name == "remote_delete_file" and (
        data.get("confirm") is not True
        or re.search(r"[\*?\[\]]", path)
        or path.endswith("/")
        or (
            "expected_size" in data
            and (type(data["expected_size"]) is not int or data["expected_size"] < 0)
        )
    ):
        raise HomeAssistantError(
            "Deletion requires an exact path and explicit confirmation"
        )
    if name == "remote_upload_file" and (
        data.get("storage") != "emmc" or data.get("allow_history_rotation") is not True
    ):
        raise HomeAssistantError(
            "Upload requires internal eMMC and explicit history rotation consent; external storage is not yet supported"
        )
    if name == "remote_archive_members":
        offset, limit = data.get("offset", 0), data.get("limit", 50)
        if (
            type(offset) is not int
            or offset < 0
            or type(limit) is not int
            or not 1 <= limit <= 100
        ):
            raise HomeAssistantError("Invalid archive page")
    if name == "remote_archive_extract" and not isinstance(data.get("member"), str):
        raise HomeAssistantError("An exact archive member is required")
    cancelled = threading.Event()

    def current():
        return (
            hass.data.get(DOMAIN, {}).get(entry_id) is coordinator
            and getattr(coordinator, "inventory", None) is inventory
            and entry_id in inventory.members
            and inventory.cloud is cloud
            and (
                getattr(cloud, "username", None),
                getattr(cloud, "auth_token", None),
                getattr(cloud, "_region", None),
            )
            == account_identity
            and coordinator.get_model().info.serial == serial
        )

    def execute():
        common = dict(
            serial=serial,
            cloud=cloud,
            directory=directory,
            os_version=os_version,
            lock_file=lock_file,
            cancelled=cancelled,
            current=current,
        )
        try:
            if name in ("remote_archive_members", "remote_archive_extract"):
                archive = run_remote_archive(
                    path=path,
                    member=data.get("member")
                    if name == "remote_archive_extract"
                    else None,
                    **common,
                )
                if name == "remote_archive_members":
                    members = archive["entries"]
                    end = min(len(members), offset + limit)
                    return {
                        "members": members[offset:end],
                        "total": len(members),
                        "next_offset": end if end < len(members) else None,
                    }
                return _publish(
                    *destination,
                    archive["bytes"],
                    cancelled,
                    current,
                    hass.config.is_allowed_path,
                )
            if name == "remote_upload_file":
                content, filename = _source(
                    data.get("file_path"),
                    hass.config.is_allowed_path,
                    cancelled,
                    current,
                )
                operation = {
                    "operation": "upload",
                    "bytes": content,
                    "name": filename,
                    "storage": "emmc",
                    "allow_history_rotation": True,
                }
            elif name == "remote_delete_file":
                operation = {
                    "operation": "delete",
                    "path": path,
                    "confirm": True,
                    "kind": kind,
                    "storage": storage,
                }
                if "expected_size" in data:
                    operation["expected_size"] = data["expected_size"]
            elif name == "remote_list_files":
                operation = {"operation": "list", "kind": kind, "storage": storage}
            elif name == "remote_camera_snapshot":
                operation = {"operation": "camera"}
            else:
                operation = {"operation": "download", "path": path}
            result = run_remote(operation=operation, **common)
            if cancelled.is_set() or not current():
                if result.get("kind") in ("upload", "delete"):
                    receipt = {
                        **result["receipt"],
                        "status": "unknown",
                        "retryable": False,
                    }
                    return {"receipt": receipt}
                raise HomeAssistantError("Remote operation was cancelled")
            if result.get("kind") in ("upload", "delete"):
                return result
            if result.get("kind") == "list":
                return {"files": result["files"]}
            if (
                result.get("kind") != operation["operation"]
                or destination is None
                or not isinstance(result.get("bytes"), bytes)
            ):
                raise HomeAssistantError("Invalid remote operation response")
            receipt = _publish(
                *destination,
                result["bytes"],
                cancelled,
                current,
                hass.config.is_allowed_path,
            )
            if result["kind"] == "camera":
                receipt["content_type"] = "image/jpeg"
            else:
                receipt["printer_md5"] = result["md5"]
            return receipt
        except MutationFailure as error:
            return {"receipt": error.receipt}

    task = hass.async_add_executor_job(execute)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        cancelled.set()
        task.add_done_callback(
            lambda done: None if done.cancelled() else done.exception()
        )
        raise
    except RemoteMediaError, OSError, ValueError:
        raise HomeAssistantError("Remote camera or file operation failed") from None


def register_remote_actions(hass):
    """Register once for all loaded Bambu entries."""
    for name in _NAMES:

        async def handle(call, action=name):
            return await async_handle_remote_action(
                hass, action, entry_data_from_target(hass, call.data)
            )

        hass.services.async_register(
            DOMAIN, name, handle, supports_response=SupportsResponse.ONLY
        )
