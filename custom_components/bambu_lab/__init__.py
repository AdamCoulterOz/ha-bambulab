"""The Bambu Lab component."""

import asyncio
import os
import re
import uuid
import mimetypes
from datetime import datetime
from typing import Any, Dict, List, Optional
from pathlib import Path

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    SupportsResponse,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_platform
from homeassistant.helpers import issue_registry
from homeassistant.components.http import HomeAssistantView
from aiohttp import web
import aiofiles

from .const import (
    DOMAIN,
    LOGGER,
    PLATFORMS,
    SERVICE_CALL_EVENT,
    SERVICE_CALL_FUTURES,
    SERVICE_CALL_ID,
)
from .coordinator import BambuDataUpdateCoordinator
from .filament_inventory import acquire as acquire_inventory, release as release_inventory
from .filament_actions import register_filament_action
from .print_history_action import register_cloud_print_history, register_cloud_history_thumbnail
from .cloud_reprint_action import register_cloud_reprint
from .remote_actions import register_remote_actions
from .pybambu.utils import normalize_service_target
from .pybambu.project_jobs import PROJECT_AUTHORITIES, ProjectAuthority
from .pybambu.account_store import AccountStore, AccountStoreError
from .account_session import _FLOW_KEY,release_login_flow
from .account_discovery import account_issue_id, start_account_discovery
from .diagnostics import TO_REDACT
from .frontend import BambuLabCardRegistration, _entry_lifecycle_lock, _has_entry_coordinators
from .config_flow import CONFIG_VERSION

_SIGNING_ISSUE_ID = re.compile(r"signing_([0-7][0-9A-HJKMNP-TV-Z]{25})")


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Remove stale signing repairs after HA loads entries and its issue registry."""
    registry = issue_registry.async_get(hass)
    for domain, issue_id in list(registry.issues):
        if domain != DOMAIN:
            continue
        match = _SIGNING_ISSUE_ID.fullmatch(issue_id)
        if match and hass.config_entries.async_get_entry(match.group(1)) is None:
            issue_registry.async_delete_issue(hass, DOMAIN, issue_id)
    return True


class PrintHistoryAPIView(HomeAssistantView):
    """API endpoint for print history data from all printers."""
    
    url = "/api/bambu_lab/print_history"
    name = "api:bambu_lab:print_history"
    requires_auth = True
    
    def __init__(self, hass: HomeAssistant):
        """Initialize the view."""
        self.hass = hass
    
    async def get(self, request: web.Request) -> web.Response:
        """Handle GET request for print history from all printers."""
        try:
            # Get query parameters for filtering
            serial_filter = request.query.get('serial')  # Optional filter by serial
            
            all_files = []
            total_size_bytes = 0
            
            # Iterate through all coordinators
            for entry_id in self.hass.data[DOMAIN]:
                if entry_id == SERVICE_CALL_FUTURES:
                    continue
                
                coordinator = self.hass.data[DOMAIN][entry_id]
                printer_info = coordinator.get_model().info
                
                # Apply serial filter if provided
                if serial_filter and printer_info.serial != serial_filter:
                    continue
                
                # Get cached files for this printer
                try:
                    files = await coordinator.get_cached_files(file_type='prints')
                    
                    # Get the device ID from the device registry
                    hadevice = coordinator.get_ha_printer_device()
                    device_id = hadevice.id if hadevice else None
                    
                    # Get printer name from device registry or use device_type as fallback
                    printer_name = hadevice.name if hadevice and hadevice.name else printer_info.device_type
                    
                    # Add printer information to each file entry
                    for file_info in files:
                        total_size_bytes = total_size_bytes + file_info['size']
                        file_info.update({
                            "printer_serial": printer_info.serial,
                            "printer_device_id": device_id,
                            "printer_name": printer_name,
                            "printer_model": printer_info.device_type,  # Add printer model
                        })
                        all_files.append(file_info)
                        
                except Exception as e:
                    LOGGER.error(f"Error getting files for printer {printer_info.serial}: {e}")
                    continue
            
            # Sort by modification time (newest first)
            all_files.sort(key=lambda x: x.get('modified', 0), reverse=True)
            
            # Format the response
            response_data = {
                "files": all_files,
                "total_files": len(all_files),
                "total_size_bytes": total_size_bytes,
                "total_printers": len(set(f["printer_serial"] for f in all_files)),
                "timestamp": datetime.now().isoformat()
            }
            
            if serial_filter:
                response_data["filtered_by_serial"] = serial_filter
            
            LOGGER.debug(f"Print history response: {len(all_files)} files from {response_data['total_printers']} printers")
            
            return web.json_response(response_data)
            
        except Exception as e:
            LOGGER.error(f"Error in print history API: {e}")
            return web.json_response(
                {"error": "Internal server error"}, 
                status=500
            )


class VideoAPIView(HomeAssistantView):
    """API endpoint for video data from all printers."""
    
    url = "/api/bambu_lab/videos"
    name = "api:bambu_lab:videos"
    requires_auth = True
    
    def __init__(self, hass: HomeAssistant):
        """Initialize the view."""
        self.hass = hass
    
    async def get(self, request: web.Request) -> web.Response:
        """Handle GET request for videos from all printers."""
        try:
            # Get query parameters for filtering
            serial_filter = request.query.get('serial')  # Optional filter by serial
            
            all_videos = []
            total_size_bytes = 0
           
            # Iterate through all coordinators
            for entry_id in self.hass.data[DOMAIN]:
                if entry_id == SERVICE_CALL_FUTURES:
                    continue
                
                coordinator = self.hass.data[DOMAIN][entry_id]
                printer_info = coordinator.get_model().info
                
                # Apply serial filter if provided
                if serial_filter and printer_info.serial != serial_filter:
                    continue
                
                # Get cached files for this printer (videos)
                try:
                    files = await coordinator.get_cached_files(file_type='timelapse')
                    
                    # Get the device ID from the device registry
                    hadevice = coordinator.get_ha_printer_device()
                    device_id = hadevice.id if hadevice else None
                    
                    # Get printer name from device registry or use device_type as fallback
                    printer_name = hadevice.name if hadevice and hadevice.name else printer_info.device_type
                    
                    # Add printer information to each video entry
                    for file_info in files:
                        total_size_bytes = total_size_bytes + file_info['size']
                        file_info.update({
                            "printer_serial": printer_info.serial,
                            "printer_device_id": device_id,
                            "printer_name": printer_name,
                            "printer_model": printer_info.device_type,  # Add printer model
                        })
                        all_videos.append(file_info)
                        
                except Exception as e:
                    LOGGER.error(f"Error getting videos for printer {printer_info.serial}: {e}")
                    continue
            
            # Sort by modification time (newest first)
            all_videos.sort(key=lambda x: x.get('modified', 0), reverse=True)
            
            # Format the response
            response_data = {
                "videos": all_videos,
                "total_videos": len(all_videos),
                "total_size_bytes": total_size_bytes,
                "total_printers": len(set(v["printer_serial"] for v in all_videos)),
                "timestamp": datetime.now().isoformat()
            }
            
            if serial_filter:
                response_data["filtered_by_serial"] = serial_filter
            
            LOGGER.debug(f"Video response: {len(all_videos)} videos from {response_data['total_printers']} printers")
            
            return web.json_response(response_data)
            
        except Exception as e:
            LOGGER.error(f"Error in video API: {e}")
            return web.json_response(
                {"error": "Internal server error"}, 
                status=500
            )


class FileCacheFileView(HomeAssistantView):
    """API endpoint for serving any cached file (media or raw)."""
    url = "/api/bambu_lab/file_cache/{serial}/{filepath:.*}"
    name = "api:bambu_lab:file_cache_file"
    requires_auth = True

    def __init__(self, hass: HomeAssistant):
        LOGGER.debug(f"FileCacheFileView initialized with URL: {self.url}")
        self.hass = hass

    async def get(self, request: web.Request, serial: str, filepath: str) -> web.Response:
        try:
            # Find the coordinator for this serial
            coordinator = None
            for entry_id in self.hass.data[DOMAIN]:
                if entry_id == SERVICE_CALL_FUTURES:
                    continue
                coord = self.hass.data[DOMAIN][entry_id]
                if coord.get_model().info.serial == serial:
                    coordinator = coord
                    break
            if not coordinator:
                return web.json_response({"error": f"Printer with serial {serial} not found"}, status=404)

            # Get the file cache directory
            cache_dir = coordinator.get_file_cache_directory()
            if not cache_dir:
                return web.json_response({"error": "File cache not enabled"}, status=400)

            # Construct the full file path
            full_path = Path(cache_dir) / filepath

            # Security check: ensure the file is within the cache directory
            try:
                full_path.resolve().relative_to(Path(cache_dir).resolve())
            except ValueError:
                return web.json_response({"error": "Access denied"}, status=403)

            # Check if file exists
            if not full_path.exists() or not full_path.is_file():
                return web.json_response({"error": "File not found"}, status=404)

            # Get file info
            stat = full_path.stat()
            content_type, _ = mimetypes.guess_type(str(full_path))
            if not content_type:
                content_type = 'application/octet-stream'

            # Read and serve the file
            async with aiofiles.open(full_path, 'rb') as f:
                content = await f.read()

            # Always set Content-Disposition: attachment
            headers = {
                'Content-Type': content_type,
                'Content-Length': str(stat.st_size),
                'Cache-Control': 'public, max-age=3600',  # Cache for 1 hour
                'Last-Modified': datetime.fromtimestamp(stat.st_mtime).strftime('%a, %d %b %Y %H:%M:%S GMT'),
                'Content-Disposition': f'attachment; filename="{os.path.basename(filepath)}"',
            }

            return web.Response(
                body=content,
                headers=headers
            )
        except Exception as e:
            LOGGER.error(f"Error serving file: {e}")
            return web.json_response({"error": "Internal server error"}, status=500)


class EnsureCacheFileAPIView(HomeAssistantView):
    """API endpoint to ensure a cache file is present on the target printer via FTP."""
    url = "/api/bambu_lab/ensure_cache_file"
    name = "api:bambu_lab:ensure_cache_file"
    requires_auth = True

    def __init__(self, hass: HomeAssistant):
        self.hass = hass

    async def post(self, request: web.Request) -> web.Response:
        try:
            data = await request.json()
            serial = data.get("serial")
            cache_path = data.get("cache_path")
            expected_size = data.get("expected_size")
            LOGGER.info(f"EnsureCacheFileAPIView called: serial={serial}, cache_path={cache_path}, expected_size={expected_size}")
            if not serial or not cache_path or expected_size is None:
                return web.json_response({"error": "Missing required parameters: serial, cache_path, expected_size"}, status=400)

            # Find the coordinator for this serial
            coordinator = None
            for entry_id in self.hass.data[DOMAIN]:
                if entry_id == SERVICE_CALL_FUTURES:
                    continue
                coord = self.hass.data[DOMAIN][entry_id]
                if coord.get_model().info.serial == serial:
                    coordinator = coord
                    break
            if not coordinator:
                return web.json_response({"error": f"Printer with serial {serial} not found"}, status=404)

            model = coordinator.get_model()
            # First get the cached path from the print UX. This may be for a different printer (i.e. it already
            # includes the serial) so we need to allow for that.
            base_cache_path = Path(coordinator.get_file_cache_directory()).parent
            local_path = str(base_cache_path / cache_path)

            # local_path is of form '/config/www/media/ha-bambulab/<SERIAL>/prints/<file_size>-Fidgets_v14.3mf'
            #                    or '/config/www/media/ha-bambulab/<SERIAL>/prints/cache/<file_size>-Fidgets_v14.3mf'
            # Depending where the print source chose to put the file onto the printer.
            # Orca likes the root. Bambu Studio likes the cache directory.
            remote_path_index = cache_path.find('/prints/')
            if remote_path_index == -1:
                return web.json_response({"error": "cache_path invalid - does not include '/prints/'"}, status=400)
            remote_path = cache_path[remote_path_index+len('/prints'):]  # e.g., '/cache/Fidgets_v14.3mf'
            LOGGER.debug(f"EnsureCacheFileAPIView: local_path={local_path}, remote_path={remote_path}")

            # Check if file exists and matches size
            present = await model.print_job.async_ftp_file_check(remote_path, expected_size)
            if present:
                return web.json_response({"status": "present", "detail": "File already present with expected size."})
            else:
                # Now check the legacy path without <file_size>- in the fiulename and use that if we find a match.
                legacy_remote_path = Path(remote_path)
                if legacy_remote_path.name.startswith(f"{expected_size}-"):
                    legacy_remote_path = legacy_remote_path.parent / legacy_remote_path.name.removeprefix(f"{expected_size}-")
                    LOGGER.debug(f"Checking legacy remote path: {legacy_remote_path}")
                    present = await model.print_job.async_ftp_file_check(str(legacy_remote_path), expected_size)
                    if present:
                        return web.json_response({"status": "use_legacy_path", "detail": str(legacy_remote_path)})

            def ha_progress_callback(progress_data):
                # Schedule the event fire on the event loop thread
                self.hass.loop.call_soon_threadsafe(self.hass.bus.async_fire, "bambu_upload_progress", progress_data)

            # If not present, upload
            uploaded = await model.print_job.async_ftp_upload_file(local_path, remote_path, progress_callback=ha_progress_callback)
            if uploaded:
                return web.json_response({"status": "uploaded", "detail": "File uploaded to printer."})
            else:
                return web.json_response({"status": "error", "detail": "Failed to upload file to printer."}, status=500)
        except Exception as e:
            LOGGER.error(f"Error in ensure_cache_file API: {e}")
            return web.json_response({"error": "Internal server error"}, status=500)


async def async_call_service(hass: HomeAssistant, service: str, data: dict, timeout: float = 15):
    """Fire a service call at the coordinators and wait for the target printer's result.

    Each call gets its own future, keyed by an id sent with the event, so calls that overlap
    (two dashboards, a script, several clicks) don't overwrite each other's future and time out.
    """
    call_id = uuid.uuid4().hex
    write_service = service != "get_filament_data"
    authority = ProjectAuthority(timeout=270 if service == "upload_project_file" else timeout) if write_service else None
    if service == "upload_project_file" and timeout == 15:
        timeout = 270
    event_data = {**data, "service": service, SERVICE_CALL_ID: call_id}
    if authority is not None:
        # Keep internal non-serializable authority out of the HA event bus.
        hass.data.setdefault(PROJECT_AUTHORITIES, {})[call_id] = authority
    future = asyncio.get_running_loop().create_future()
    futures = hass.data[DOMAIN].setdefault(SERVICE_CALL_FUTURES, {})
    futures[call_id] = future

    try:
        hass.bus.fire(SERVICE_CALL_EVENT, event_data)
        result = await asyncio.wait_for(future, timeout=timeout)
        if authority is not None and (result is None or result is False):
            outcome = authority.cancel()
            return outcome if service == "upload_project_file" else {"Success": False, **outcome}
        if service in ('extrude_retract', 'get_filament_data'):
            # Only report result for service calls that return a result to avoid confusion.
            if isinstance(result, (list, dict, tuple)):
                LOGGER.debug("Service call result: %s with length %d", type(result).__name__, len(result))
            else:
                LOGGER.debug("Service call result: %s", result)
        else:
            LOGGER.debug("Service call complete.")
        return result
    except asyncio.TimeoutError:
        LOGGER.error(f"Service call '{service}' timed out")
        if authority is None:
            return None
        outcome = authority.cancel()
        return outcome if service == "upload_project_file" else {"Success": False, **outcome}
    except asyncio.CancelledError:
        if authority is not None:
            authority.cancel()
        raise
    except Exception:
        if authority is not None:
            authority.cancel()
        raise
    finally:
        # The integration may have been reloaded in the meantime, so don't assume the dict is there.
        domain_data = hass.data.get(DOMAIN) or {}
        domain_data.get(SERVICE_CALL_FUTURES, {}).pop(call_id, None)
        if authority is not None:
            hass.data.get(PROJECT_AUTHORITIES, {}).pop(call_id, None)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up one entry without racing shared resource cleanup."""
    async with _entry_lifecycle_lock(hass):
        progress = {"coordinator_owned": False, "platforms_started": False, "cards_started": False}
        try:
            return await _async_setup_entry(hass, entry, progress)
        except (Exception, asyncio.CancelledError) as setup_error:
            # Setup may already have installed the coordinator and platforms.
            # Do not leave a failed entry counted as an owner of the resource.
            coordinator = (hass.data.get(DOMAIN, {}).get(entry.entry_id)
                           if progress["coordinator_owned"] else None)
            if coordinator is not None:
                cleanup_error = None
                if progress["platforms_started"]:
                    try:
                        if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
                            cleanup_error = RuntimeError("platform unload returned false")
                    except (Exception, asyncio.CancelledError) as error:
                        cleanup_error = error
                if cleanup_error is not None:
                    LOGGER.error("Failed to unload platforms after entry setup failed; coordinator retained (%s)", type(cleanup_error).__name__)
                    if isinstance(setup_error, asyncio.CancelledError):
                        raise setup_error
                    if isinstance(cleanup_error, asyncio.CancelledError):
                        raise cleanup_error
                    raise HomeAssistantError("Failed to clean up platforms after entry setup; coordinator retained") from cleanup_error
                manager = getattr(coordinator, "inventory_manager", None)
                if manager is not None:
                    manager.stop()
                release_inventory(hass, entry, getattr(coordinator, "inventory", None))
                coordinator.shutdown()
                del hass.data[DOMAIN][entry.entry_id]
                if progress["cards_started"] and not _has_entry_coordinators(hass):
                    try:
                        await BambuLabCardRegistration(hass).async_unregister()
                    except Exception:
                        LOGGER.exception("Failed to clean up cards after entry setup failed")
            raise


async def _async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, progress: dict[str, bool]) -> bool:
    """Set up the Bambu Lab integration."""
    LOGGER.debug("async_setup_entry Start")
    if entry.entry_id in hass.data.get(DOMAIN, {}):
        raise HomeAssistantError("Entry coordinator already exists; resolve prior cleanup failure before retry")
    coordinator = BambuDataUpdateCoordinator(hass, entry=entry)
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    progress["coordinator_owned"] = True
    coordinator.inventory = acquire_inventory(hass, entry, coordinator.client.bambu_cloud)
    entry_options=getattr(entry,'options',{})
    marker=entry_options.get('account_login_reservation');ref=entry_options.get('account_store_id')
    if marker and ref:release_login_flow(hass,ref,marker)
    await coordinator.async_config_entry_first_refresh()
    # Every other printer on this entry's Bambu account is added by itself.
    start_account_discovery(hass, entry, coordinator)

    if coordinator.makerworld is not None:
        # Deliberately not async_config_entry_first_refresh(): MakerWorld is a
        # bonus, so a failure here must not hold up the printer. The sensors are
        # created either way and report unavailable until a poll succeeds.
        await coordinator.makerworld.async_refresh()

    # Register file cache API endpoints
    hass.http.register_view(PrintHistoryAPIView(hass))
    hass.http.register_view(VideoAPIView(hass))
    hass.http.register_view(FileCacheFileView(hass))
    hass.http.register_view(EnsureCacheFileAPIView(hass))

    async def handle_service_call(call: ServiceCall):
        LOGGER.debug(f"handle_service_call: {call.service}")
        try:
            data = normalize_service_target(call.data)
        except ValueError as e:
            LOGGER.error(f"Service call '{call.service}' rejected: {e}")
            if services[call.service] == SupportsResponse.NONE:
                raise HomeAssistantError(f"Invalid target for {call.service}: {e}") from e
            return None
        result = await async_call_service(call.hass, call.service, data)
        if isinstance(result, dict) and result.get("print_outcome") == "unknown":
            if result.get("reload_required"):
                raise HomeAssistantError("Command delivery is uncertain; check the printer and reload the integration before retrying")
            raise HomeAssistantError("Command delivery is uncertain; check the printer before retrying")
        if services[call.service] == SupportsResponse.NONE and (
            result is None or result is False
            or (isinstance(result, dict) and result.get("Success") is False)
        ):
            raise HomeAssistantError(f"Printer service {call.service} failed")
        return result

    # Register the services with Home Assistant
    services = {
        "send_command": SupportsResponse.NONE,
        "print_project_file": SupportsResponse.NONE,
        "upload_project_file": SupportsResponse.ONLY,
        "skip_objects": SupportsResponse.NONE,
        "move_axis": SupportsResponse.NONE,
        "unload_filament": SupportsResponse.NONE,
        "load_filament": SupportsResponse.NONE,
        "retry_load_filament": SupportsResponse.NONE,
        "done_load_filament": SupportsResponse.NONE,
        "extrude_retract": SupportsResponse.ONLY,
        "set_filament": SupportsResponse.NONE,
        "get_filament_data": SupportsResponse.ONLY,
        "read_rfid": SupportsResponse.NONE,
        "start_filament_drying": SupportsResponse.NONE,
        "stop_filament_drying": SupportsResponse.NONE,
    }
    for command in services:
        hass.services.async_register(
            DOMAIN,
            command,
            handle_service_call,
            supports_response=services[command]
        )

    register_filament_action(hass)
    register_cloud_print_history(hass)
    register_cloud_history_thumbnail(hass)
    register_cloud_reprint(hass)
    register_remote_actions(hass)

    # Set up all platforms for this device/entry.
    progress["platforms_started"] = True
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Reload entry when its updated.
    #entry.async_on_unload(entry.add_update_listener(async_reload_entry))

    # Now that we've finished initialization fully, start the MQTT connection so that any necessary
    # sensor reinitialization happens entirely after the initial setup.
    await coordinator.start_mqtt()

    cards = BambuLabCardRegistration(hass)
    progress["cards_started"] = True
    await cards.async_register()

    LOGGER.debug("async_setup_entry Complete")

    return True

async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload the Bambu Lab integration."""
    async with _entry_lifecycle_lock(hass):
        return await _async_unload_entry(hass, entry)


async def _async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload one entry and release cards only after the last owner."""
    LOGGER.debug("async_unload_entry")

    # Unload the platforms
    LOGGER.debug(f"async_unload_entry: {PLATFORMS}")
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False

    # Halt the mqtt listener thread
    coordinator: BambuDataUpdateCoordinator = hass.data[DOMAIN][entry.entry_id]
    manager = getattr(coordinator, "inventory_manager", None)
    if manager is not None:
        manager.stop()
    release_inventory(hass, entry, getattr(coordinator, "inventory", None))
    coordinator.shutdown()

    # Delete existing config entry
    del hass.data[DOMAIN][entry.entry_id]

    if not _has_entry_coordinators(hass):
        cards = BambuLabCardRegistration(hass)
        await cards.async_unregister()

    LOGGER.debug("async_unload_entry Done")
    return True

async def async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the config entry when it changed."""
    LOGGER.debug("async_reload_entry")
    await async_unload_entry(hass, entry)
    await async_setup_entry(hass, entry)


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove entry-owned repair and an unreferenced local account record."""
    issue_registry.async_delete_issue(hass, DOMAIN, f"signing_{entry.entry_id}")
    serial = getattr(entry, "data", {}).get("serial")
    if serial:
        issue_registry.async_delete_issue(hass, DOMAIN, account_issue_id(serial))
    ref=entry.options.get('account_store_id')
    if not ref:return
    async with _entry_lifecycle_lock(hass):
        region='china' if entry.options.get('region')=='China' else 'global'
        try:
            store=AccountStore(hass.config.path('.storage'),region,entry.options.get('username',''))
            if store.identity!=ref:raise AccountStoreError('account session identity changed')
            refs={e.options.get('account_store_id') for e in hass.config_entries.async_entries(DOMAIN) if e.entry_id!=entry.entry_id}
            if hass.data.get(_FLOW_KEY,{}).get(ref):refs.add(ref)
            await hass.async_add_executor_job(store.remove_if_unreferenced,refs)
        except (OSError,AccountStoreError) as error:
            LOGGER.warning('Account credential cleanup was not completed (%s)',type(error).__name__)


async def async_migrate_entry(hass, config_entry: ConfigEntry):
    """Migrate old entry."""
    LOGGER.debug(f"async_migrate_entry {config_entry.version}")
    if config_entry.version > CONFIG_VERSION:
        # This means the user has downgraded from a future version
        return False
    
    if config_entry.version == CONFIG_VERSION:
        # This means the major version still matches. We don't currently use minor versions.
        return True

    LOGGER.debug("config_entry migration from version %s", config_entry.version)
    if config_entry.version == 1:
        old_data = {**config_entry.data}
        LOGGER.debug(f"OLD DATA: {async_redact_data(old_data, TO_REDACT)}")

        # v1 data had just these entries:
        # "device_type": self.config_data["device_type"],
        # "serial": self.config_data["serial"],
        # "host": "us.mqtt.bambulab.com" / Local IP address
        # "username": username,
        # "access_code": authToken / access_code depending if local mqtt or not
        
        data = {
                "device_type": old_data['device_type'],
                "serial": old_data['serial']
        }
        options = {
                "region": "",
                "email": "",
                "username": old_data['username'] if (old_data.get('username', 'bblp') != "bblp") else "",
                "name": old_data['device_type'], # Default device name to model name
                "host": old_data['host'] if (old_data['host'] != "us.mqtt.bambulab.com") else "",
                "local_mqtt": (old_data['host'] != "us.mqtt.bambulab.com"),
                "auth_token": old_data['access_code'] if (old_data['host'] == "us.mqtt.bambulab.com") else "",
                "access_code": old_data['access_code'] if (old_data['host'] != "us.mqtt.bambulab.com") else ""
        }

        config_entry.version = CONFIG_VERSION
        hass.config_entries.async_update_entry(config_entry, data=data, options=options)

        LOGGER.debug("Migration to version %s successful", config_entry.version)

    return True
