"""Home Assistant service, cancellation and per-printer serialization tests."""

import asyncio
import json
import threading
import time
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytest.importorskip("homeassistant")
from homeassistant.core import Event, SupportsResponse

from custom_components.bambu_lab import async_call_service, async_setup_entry
from custom_components.bambu_lab.const import (
    DOMAIN,
    SERVICE_CALL_FUTURES,
    SERVICE_CALL_ID,
)
from custom_components.bambu_lab.coordinator import BambuDataUpdateCoordinator
from custom_components.bambu_lab.pybambu.project_jobs import (
    PROJECT_AUTHORITIES,
    ProjectAuthority,
    ProjectDispatchTracker,
)


def test_service_registration_response_contract():
    async def run():
        hass = MagicMock()
        hass.data = {}
        hass.config_entries.async_forward_entry_setups = AsyncMock()
        coordinator = MagicMock(makerworld=None)
        coordinator.async_config_entry_first_refresh = AsyncMock()
        coordinator.start_mqtt = AsyncMock()
        cards = MagicMock()
        cards.async_register = AsyncMock()
        hass.async_add_executor_job = AsyncMock(return_value=("/cache", True))
        entry = SimpleNamespace(
            entry_id="fixture", data={"serial": "fixture"}, options={}, disabled_by=None
        )
        with (
            patch(
                "custom_components.bambu_lab.BambuDataUpdateCoordinator",
                return_value=coordinator,
            ),
            patch(
                "custom_components.bambu_lab.BambuLabCardRegistration",
                return_value=cards,
            ),
            patch("custom_components.bambu_lab.report_file_cache_storage"),
            patch(
                "custom_components.bambu_lab._async_migrate_other_legacy_file_caches",
                AsyncMock(),
            ),
            patch("custom_components.bambu_lab.acquire_inventory", return_value=None),
            patch("custom_components.bambu_lab.start_account_discovery"),
            patch(
                "custom_components.bambu_lab.async_setup_ams_heaters", return_value=[]
            ),
        ):
            await async_setup_entry(hass, entry)
        registrations = {
            call.args[1]: call.kwargs["supports_response"]
            for call in hass.services.async_register.call_args_list
        }
        assert registrations["upload_project_file"] == SupportsResponse.ONLY
        assert registrations["print_project_file"] == SupportsResponse.NONE

    asyncio.run(run())


def test_service_timeout_revokes_private_authority_and_event_is_serializable():
    async def run():
        captured = {}
        hass = SimpleNamespace(data={DOMAIN: {}}, bus=MagicMock())
        hass.bus.fire.side_effect = lambda name, data: captured.update(data)
        result = await async_call_service(
            hass,
            "upload_project_file",
            {"device_id": "fixture", "file_path": "/config/part.3mf"},
            timeout=0.01,
        )
        assert result["print_outcome"] == "not_sent"
        assert json.loads(json.dumps(captured))[SERVICE_CALL_ID]
        assert not hass.data[DOMAIN][SERVICE_CALL_FUTURES]
        assert not hass.data[PROJECT_AUTHORITIES]

    asyncio.run(run())


def test_service_event_routes_upload_work_off_event_loop():
    async def run():
        loop_thread = threading.get_ident()
        hass = MagicMock()
        hass.data = {DOMAIN: {}}
        coordinator = BambuDataUpdateCoordinator.__new__(BambuDataUpdateCoordinator)
        coordinator._hass = hass
        coordinator._shutdown = False
        coordinator._project_job_lock = threading.Lock()
        coordinator._project_dispatch_uncertain = False
        coordinator._project_dispatch_tracker = ProjectDispatchTracker()
        coordinator._project_authorities = set()
        coordinator._is_service_call_for_me = lambda _: True
        coordinator.client = MagicMock()
        tasks = []

        def fire(name, data):
            json.dumps(data)
            tasks.append(
                asyncio.create_task(
                    coordinator._handle_service_call_event(Event(name, data))
                )
            )

        hass.bus.fire.side_effect = fire

        def job(*_):
            assert threading.get_ident() != loop_thread
            return {
                "status": "uploaded",
                "dispatch": "not_requested",
                "print_outcome": "not_sent",
            }

        with patch(
            "custom_components.bambu_lab.coordinator.run_project_job", side_effect=job
        ):
            result = await async_call_service(
                hass,
                "upload_project_file",
                {"device_id": "fixture", "file_path": "/config/project.3mf"},
            )
            assert result["status"] == "uploaded"
            await asyncio.gather(*tasks)
        assert not hass.data[PROJECT_AUTHORITIES]
        assert not coordinator._project_authorities

    asyncio.run(run())


def test_caller_cancellation_revokes_authority():
    async def run():
        called = asyncio.Event()
        captured = {}
        hass = SimpleNamespace(data={DOMAIN: {}}, bus=MagicMock())

        def fire(name, data):
            captured.update(data)
            called.set()

        hass.bus.fire.side_effect = fire
        task = asyncio.create_task(
            async_call_service(
                hass,
                "upload_project_file",
                {"device_id": "fixture", "file_path": "/config/a.3mf"},
            )
        )
        await called.wait()
        ticket = hass.data[PROJECT_AUTHORITIES][captured[SERVICE_CALL_ID]]
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert ticket.cancel_event.is_set()
        assert not hass.data[PROJECT_AUTHORITIES]

    asyncio.run(run())


def test_executor_start_after_caller_timeout_cannot_send_a_control():
    async def run():
        hass = MagicMock()
        hass.data = {DOMAIN: {}}
        obj = BambuDataUpdateCoordinator.__new__(BambuDataUpdateCoordinator)
        obj._hass = hass
        obj._is_service_call_for_me = lambda _: True
        obj._project_authorities = set()
        obj.client = MagicMock()
        obj._run_service_call = lambda _: obj._service_publish(
            {"print": {"command": "pause"}}
        )
        release = asyncio.Event()
        waiting = asyncio.Event()
        event_tasks = []

        async def delayed_executor(fn, *args):
            waiting.set()
            await release.wait()
            return fn(*args)

        def fire(name, data):
            event_tasks.append(
                asyncio.create_task(obj._handle_service_call_event(Event(name, data)))
            )

        hass.bus.fire.side_effect = fire
        with patch(
            "custom_components.bambu_lab.coordinator.asyncio.to_thread",
            delayed_executor,
        ):
            call = asyncio.create_task(
                async_call_service(
                    hass, "move_axis", {"device_id": "fixture"}, timeout=0.03
                )
            )
            await waiting.wait()
            result = await call
            assert result["Success"] is False and result["print_outcome"] == "not_sent"
            release.set()
            await asyncio.gather(*event_tasks)
        obj.client.publish_service_with_receipt.assert_not_called()

    asyncio.run(run())


def test_unknown_handoff_latches_print_hold_and_keeps_legacy_print_blocked():
    obj = BambuDataUpdateCoordinator.__new__(BambuDataUpdateCoordinator)
    obj._project_job_lock = threading.Lock()
    obj._project_dispatch_uncertain = False
    obj._project_dispatch_tracker = ProjectDispatchTracker()
    obj._shutdown = False
    obj._hass = MagicMock()
    obj.client = MagicMock()
    with patch(
        "custom_components.bambu_lab.coordinator.run_project_job",
        return_value={"status": "failed", "print_outcome": "unknown"},
    ):
        result = obj._run_project_job({"print": True}, ProjectAuthority())
    assert result["print_outcome"] == "unknown"
    assert obj._project_dispatch_uncertain is True
    assert obj._service_call_print_project_file({}) is False
    assert (
        obj._run_project_job({"print": True}, ProjectAuthority())["reload_required"]
        is True
    )


def test_project_lock_prevents_concurrent_legacy_dispatch():
    obj = BambuDataUpdateCoordinator.__new__(BambuDataUpdateCoordinator)
    obj._project_job_lock = threading.Lock()
    obj._project_dispatch_uncertain = False
    obj._project_dispatch_tracker = ProjectDispatchTracker()
    obj._shutdown = False
    obj._hass = MagicMock()
    obj.client = MagicMock()
    started, release = threading.Event(), threading.Event()

    def slow_job(*_):
        started.set()
        assert release.wait(2)
        return {"status": "uploaded", "print_outcome": "not_sent"}

    with patch(
        "custom_components.bambu_lab.coordinator.run_project_job", side_effect=slow_job
    ):
        thread = threading.Thread(
            target=obj._run_project_job, args=({"print": False}, ProjectAuthority())
        )
        thread.start()
        assert started.wait(2)
        assert obj._service_call_print_project_file({}) is False
        assert (
            obj._run_project_job({"print": False}, ProjectAuthority())["status"]
            == "failed"
        )
        release.set()
        thread.join(2)
        assert not thread.is_alive()


def test_legacy_lock_is_released_by_executor_after_publication():
    obj = BambuDataUpdateCoordinator.__new__(BambuDataUpdateCoordinator)
    obj._project_job_lock = threading.Lock()
    obj._project_dispatch_uncertain = False
    obj._project_dispatch_tracker = ProjectDispatchTracker()
    obj._defer_service_publish = True
    obj._hass = MagicMock()
    obj._hass.data = {PROJECT_AUTHORITIES: {"legacy": ProjectAuthority()}}
    obj._service_publication_authority = obj._hass.data[PROJECT_AUTHORITIES]["legacy"]
    obj.config_entry = SimpleNamespace(data={"device_type": "X2D"})
    obj.client = MagicMock(unsafe=True)
    obj.client.command_authorization_required = False
    obj.client.collect_project_preflight.return_value = SimpleNamespace(
        raw={
            "gcode_state": "FINISH",
            "print_error": 0,
            "hms": [],
            "queue": 0,
            "upload": {"status": "idle"},
        },
        generation=(1, 1),
    )
    obj.client.project_preflight_guard.return_value = nullcontext()

    def publish(_command, **kwargs):
        with kwargs["publication_guard"]():
            pass
        return SimpleNamespace(status="locally_written", reload_required=False)

    obj.client.publish_service_with_receipt.side_effect = publish
    pending = obj._service_call_print_project_file(
        {"filepath": "part.3mf", "use_ams": False, SERVICE_CALL_ID: "legacy"}
    )
    assert obj._project_job_lock.locked()
    assert obj._publish_pending(pending) is True
    assert (
        obj.client.publish_service_with_receipt.call_args.args[0]["print"]["url"]
        == "ftp:///part.3mf"
    )
    assert not obj._project_job_lock.locked()
    assert obj._project_dispatch_tracker.blocked()
    now = time.monotonic() + 1
    obj._project_dispatch_tracker.observe(
        {"subtask_name": "part.3mf", "gcode_state": "FINISH"}, now, (1, 1)
    )
    assert obj._project_dispatch_tracker.blocked()
    obj._project_dispatch_tracker.observe(
        {"subtask_name": "part.3mf", "gcode_state": "RUNNING"}, now, (1, 1)
    )
    obj._project_dispatch_tracker.observe(
        {"subtask_name": "part.3mf", "gcode_state": "FINISH"}, now + 1, (1, 1)
    )
    assert not obj._project_dispatch_tracker.blocked()


def test_legacy_running_printer_is_rejected_before_publication():
    obj = BambuDataUpdateCoordinator.__new__(BambuDataUpdateCoordinator)
    obj._project_job_lock = threading.Lock()
    obj._project_dispatch_uncertain = False
    obj._project_dispatch_tracker = ProjectDispatchTracker()
    obj._defer_service_publish = True
    authority = ProjectAuthority()
    obj._hass = MagicMock()
    obj._hass.data = {PROJECT_AUTHORITIES: {"legacy": authority}}
    obj._service_publication_authority = authority
    obj.config_entry = SimpleNamespace(data={"device_type": "X2D"})
    obj.client = MagicMock(unsafe=True)
    obj.client.collect_project_preflight.return_value = SimpleNamespace(
        raw={
            "gcode_state": "RUNNING",
            "print_error": 0,
            "hms": [],
            "queue": 0,
            "upload": {"status": "idle"},
        },
        generation=(1, 1),
    )
    pending = obj._service_call_print_project_file(
        {"filepath": "part.3mf", "use_ams": False, SERVICE_CALL_ID: "legacy"}
    )
    assert obj._publish_pending(pending) is False
    obj.client.publish_service_with_receipt.assert_not_called()
    assert not obj._project_job_lock.locked()


def test_legacy_executor_delayed_past_request_cancellation_never_calls_publish():
    obj = BambuDataUpdateCoordinator.__new__(BambuDataUpdateCoordinator)
    obj._project_job_lock = threading.Lock()
    obj._project_dispatch_uncertain = False
    obj._project_dispatch_tracker = ProjectDispatchTracker()
    obj._defer_service_publish = True
    authority = ProjectAuthority()
    obj._hass = MagicMock()
    obj._hass.data = {PROJECT_AUTHORITIES: {"legacy": authority}}
    obj._service_publication_authority = authority
    obj.config_entry = SimpleNamespace(data={"device_type": "X2D"})
    obj.client = MagicMock()
    pending = obj._service_call_print_project_file(
        {"filepath": "part.3mf", "use_ams": False, SERVICE_CALL_ID: "legacy"}
    )
    assert obj._project_job_lock.locked()
    authority.cancel()
    result = obj._publish_pending(pending)
    assert result["Success"] is False and result["print_outcome"] == "not_sent"
    obj.client.publish_service_with_receipt.assert_not_called()
    assert not obj._project_job_lock.locked()


@pytest.mark.parametrize("post_fails", [False, True])
def test_cloud_route_uses_normal_service_authority_and_one_dispatch(
    tmp_path, post_fails
):
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).parent / "pybambu"))
    from test_project_inspection import good_report, write_project

    async def run():
        source = tmp_path / "project.3mf"
        write_project(source)
        hass = MagicMock()
        hass.data = {DOMAIN: {}}
        hass.config.is_allowed_path.return_value = True
        obj = BambuDataUpdateCoordinator.__new__(BambuDataUpdateCoordinator)
        obj._hass = hass
        obj._shutdown = False
        obj._project_job_lock = threading.Lock()
        obj._project_dispatch_uncertain = False
        obj._project_dispatch_tracker = ProjectDispatchTracker()
        obj._project_authorities = set()
        obj._is_service_call_for_me = lambda _: True
        client = MagicMock(unsafe=True)
        client._device_type = "X2D"
        client._serial = "TEST"
        client._config = {
            "signing_path": str(tmp_path),
            "region": "Europe",
            "username": "u_123",
            "auth_token": "token",
        }
        client._signing_lock = threading.RLock()
        client._signing_shutdown = False
        client._signed_publications_active = 0
        client._publication_started.side_effect = lambda: setattr(
            client,
            "_signed_publications_active",
            client._signed_publications_active + 1,
        )
        client._publication_finished.side_effect = lambda: setattr(
            client,
            "_signed_publications_active",
            client._signed_publications_active - 1,
        )
        client.signed_controls_enabled = True
        client.command_signer.configured = True
        client.signed_controls_ready = False
        client.signed_write_transport = "local"
        preflight = SimpleNamespace(
            raw=good_report(), writer_generation=1, generation=(1, 1)
        )
        client.collect_project_preflight.return_value = preflight
        client.project_preflight_guard.return_value = nullcontext()
        obj.client = client
        tasks = []

        def fire(name, data):
            tasks.append(
                asyncio.create_task(obj._handle_service_call_event(Event(name, data)))
            )

        hass.bus.fire.side_effect = fire

        def submit(**kwargs):
            final = kwargs["before_dispatch"]()
            with kwargs["dispatch_guard"](final):
                assert kwargs["task"]["deviceId"] == "TEST"
            try:
                assert client._signed_publications_active == 1
                # The signing lock must be available while the HTTP response waits.
                acquired = []

                def check_lock():
                    with client._signing_lock:
                        acquired.append(True)

                thread = threading.Thread(target=check_lock)
                thread.start()
                thread.join(1)
                assert acquired == [True]
                if post_fails:
                    from custom_components.bambu_lab.pybambu.cloud_print import (
                        CloudPrintError,
                    )

                    raise CloudPrintError("fixture_http_failure")
                return {"project_id": "1", "task_id": "2", "dispatch": "unconfirmed"}
            finally:
                kwargs["settle_dispatch"]()

        with (
            patch(
                "custom_components.bambu_lab.pybambu.project_jobs.submit_cloud_print",
                side_effect=submit,
            ) as sender,
            patch(
                "custom_components.bambu_lab.pybambu.cloud_print.http_proof",
                return_value={},
            ),
            patch(
                "custom_components.bambu_lab.pybambu.project_gcode.validate_project_gcode"
            ),
        ):
            payload = {
                "device_id": "fixture",
                "file_path": str(source),
                "route": "cloud",
                "print": True,
                "use_ams": True,
                "ams_mapping": "3",
                "handy_os_version": "14",
            }
            result = await async_call_service(hass, "upload_project_file", payload)
            await asyncio.gather(*tasks)
            assert result["print_outcome"] == (
                "unknown" if post_fails else "unconfirmed"
            )
            if post_fails:
                assert result["reload_required"]
            assert sender.call_count == 1
            client.publish_with_receipt.assert_not_called()
            assert obj._project_dispatch_tracker.blocked()
            again = obj._run_project_job(payload, ProjectAuthority())
            assert again["print_outcome"] == "not_sent" and sender.call_count == 1

    asyncio.run(run())
