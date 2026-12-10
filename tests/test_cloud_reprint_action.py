"""Normal response-only service path; no network or printer commands."""

import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

pytest.importorskip("homeassistant")
from homeassistant.exceptions import HomeAssistantError

from custom_components.bambu_lab.cloud_reprint_action import register_cloud_reprint
from custom_components.bambu_lab.const import DOMAIN


def test_action_requires_confirmation_and_runs_one_executor_future(monkeypatch):
    async def run():
        loop = asyncio.get_running_loop()
        handlers = {}
        cloud = SimpleNamespace(_auth_token="private")
        inventory = SimpleNamespace(members={"entry": object()}, cloud=cloud)
        client = SimpleNamespace(_serial="SERIAL", _config={"auth_token": "private"})
        coord = SimpleNamespace(
            client=client,
            inventory=inventory,
            _shutdown=False,
            _project_authorities=set(),
            _project_job_lock=threading.Lock(),
            _project_dispatch_tracker=object(),
        )
        hass = SimpleNamespace(
            data={DOMAIN: {"entry": coord}},
            async_add_executor_job=lambda fn, *a: loop.run_in_executor(None, fn, *a),
            services=SimpleNamespace(
                async_register=lambda d, n, f, **k: handlers.update({n: f})
            ),
        )
        sent = Mock(
            return_value={
                "status": "dispatched",
                "dispatch": "unconfirmed",
                "verification": "provider_completed_job_reference",
            }
        )
        monkeypatch.setattr(
            "custom_components.bambu_lab.cloud_reprint_action.execute_reference", sent
        )
        register_cloud_reprint(hass)
        call = handlers["cloud_reprint_completed_job"]
        data = {
            "device_id": "device-entry",
            "task_id": "123",
            "handy_os_version": "14",
            "confirm_original_job_reference": True,
        }
        with pytest.raises(HomeAssistantError):
            await call(
                SimpleNamespace(data={**data, "confirm_original_job_reference": False})
            )
        assert not sent.called
        result = await call(SimpleNamespace(data=data))
        assert (
            result["verification"] == "provider_completed_job_reference"
            and sent.call_count == 1
        )
        await asyncio.sleep(0)
        assert not coord._project_authorities and not coord._project_job_lock.locked()

    asyncio.run(run())


def test_cancellation_revokes_worker_authority_without_late_dispatch(monkeypatch):
    async def run():
        loop = asyncio.get_running_loop()
        handlers = {}
        cloud = SimpleNamespace(_auth_token="private")
        inventory = SimpleNamespace(members={"entry": object()}, cloud=cloud)
        client = SimpleNamespace(_serial="SERIAL", _config={"auth_token": "private"})
        coord = SimpleNamespace(
            client=client,
            inventory=inventory,
            _shutdown=False,
            _project_authorities=set(),
            _project_job_lock=threading.Lock(),
            _project_dispatch_tracker=object(),
        )
        hass = SimpleNamespace(
            data={DOMAIN: {"entry": coord}},
            async_add_executor_job=lambda fn, *a: loop.run_in_executor(None, fn, *a),
            services=SimpleNamespace(
                async_register=lambda d, n, f, **k: handlers.update({n: f})
            ),
        )
        started = threading.Event()
        release = threading.Event()
        posts = []

        def execute(_client, _cloud, _task, _os, authority, *_):
            started.set()
            assert release.wait(2)
            if not authority.cancelled():
                posts.append("POST")
            return {"status": "failed", "print_outcome": "not_sent"}

        monkeypatch.setattr(
            "custom_components.bambu_lab.cloud_reprint_action.execute_reference",
            execute,
        )
        register_cloud_reprint(hass)
        data = {
            "device_id": "device-entry",
            "task_id": "123",
            "handy_os_version": "14",
            "confirm_original_job_reference": True,
        }
        task = asyncio.create_task(
            handlers["cloud_reprint_completed_job"](SimpleNamespace(data=data))
        )
        assert await asyncio.to_thread(started.wait, 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        release.set()
        for _ in range(100):
            if not coord._project_authorities:
                break
            await asyncio.sleep(0.01)
        assert (
            not posts
            and not coord._project_authorities
            and not coord._project_job_lock.locked()
        )

    asyncio.run(run())


@pytest.mark.parametrize("use_ams", [True, False])
def test_registered_service_runs_reference_pipeline_with_one_post(
    monkeypatch, tmp_path, use_ams
):
    import json
    from contextlib import nullcontext
    from unittest.mock import MagicMock

    from custom_components.bambu_lab.pybambu import cloud_reprint_dispatch as backend
    from custom_components.bambu_lab.pybambu.project_jobs import ProjectDispatchTracker

    async def run():
        loop = asyncio.get_running_loop()
        handlers = {}
        cloud = SimpleNamespace(_auth_token="token", _username="u_123")
        inventory = SimpleNamespace(members={"entry": object()}, cloud=cloud)
        task = {
            "id": 123,
            "deviceId": "SERIAL",
            "status": 2,
            "isPrintable": True,
            "mode": "cloud_file",
            "modelId": "model",
            "profileId": 4,
            "instanceId": 5,
            "plateIndex": 1,
            "deviceModel": "X2D",
            "bedType": "textured_plate",
            "useAms": use_ams,
            "isPublicProfile": False,
            "amsMapping": [3],
            "amsMapping2": [{"amsId": 0, "slotId": 3}],
            "nozzleMapping": [0],
            "amsDetailMapping": [{"ams": 3, "amsId": 0, "slotId": 2, "nozzleId": 0}],
        }
        profile = {
            "profileId": 4,
            "modelId": "model",
            "extention": {
                "modelInfo": {
                    "plates": [
                        {
                            "index": 1,
                            "nozzleDiameters": [0.4],
                            "filaments": [{"id": "1", "type": "PLA"}],
                        }
                    ]
                }
            },
        }
        raw = {
            "gcode_state": "FINISH",
            "print_error": 0,
            "hms": [],
            "queue": 0,
            "upload": {"status": "idle"},
            "nozzle_diameter": 0.4,
            "ams": {
                "ams": [
                    {"id": "0", "tray": [{"id": "3", "state": 1, "tray_type": "PLA"}]}
                ]
            },
        }
        snap = SimpleNamespace(serial="SERIAL", model="X2D", raw=raw, generation=(1, 1))
        client = MagicMock(unsafe=True)
        client._serial = "SERIAL"
        client._config = {
            "region": "Other",
            "username": "u_123",
            "auth_token": "token",
            "signing_path": str(tmp_path),
        }
        client._account_token_generation = 0
        client._signing_shutdown = False
        client._signing_lock = threading.RLock()
        client.signed_controls_enabled = True
        client.cloud_account_authorized = True
        client.command_signer.configured = True
        client.collect_project_preflight.return_value = snap
        client.project_preflight_guard.return_value = nullcontext()
        coord = SimpleNamespace(
            client=client,
            inventory=inventory,
            _shutdown=False,
            _project_authorities=set(),
            _project_job_lock=threading.Lock(),
            _project_dispatch_tracker=ProjectDispatchTracker(),
        )
        hass = SimpleNamespace(
            data={DOMAIN: {"entry": coord}},
            async_add_executor_job=lambda fn, *a: loop.run_in_executor(None, fn, *a),
            services=SimpleNamespace(
                async_register=lambda d, n, f, **k: handlers.update({n: f})
            ),
        )

        class Response:
            status_code = 200

            def __init__(self, value):
                self.value = value

            def iter_content(self, _):
                yield json.dumps(self.value).encode()

            def close(self):
                pass

        class Session:
            def __init__(self):
                self.calls = []
                self.cookies = SimpleNamespace(clear=lambda: None)

            def __enter__(self):
                return self

            def __exit__(self, *_):
                pass

            def request(self, method, url, **kwargs):
                self.calls.append((method, url, kwargs))
                return Response(
                    {"id": 456}
                    if method == "POST"
                    else task
                    if "/my/task/" in url
                    else profile
                )

        session = Session()
        monkeypatch.setattr(backend.requests, "Session", lambda: session)
        monkeypatch.setattr(backend, "handy_headers", lambda *_: {})
        monkeypatch.setattr(backend, "http_proof", lambda *_: {})
        # Default factory is bound at definition; route it to the fixture explicitly.
        from custom_components.bambu_lab import cloud_reprint_action

        original = backend.execute_reference
        monkeypatch.setattr(
            cloud_reprint_action,
            "execute_reference",
            lambda *a: original(*a, session_factory=lambda: session),
        )
        register_cloud_reprint(hass)
        result = await handlers["cloud_reprint_completed_job"](
            SimpleNamespace(
                data={
                    "device_id": "device-entry",
                    "task_id": "123",
                    "handy_os_version": "14",
                    "confirm_original_job_reference": True,
                    "current_mapping": [
                        {"filamentId": 1, "ams": 3, "amsId": 0, "slotId": 3}
                    ],
                }
            )
        )
        if use_ams:
            assert (
                result["status"] == "dispatched"
                and result["verification"] == "provider_completed_job_reference"
                and result["mapping_source"] == "explicit_current_selection"
            )
            assert (
                len([x for x in session.calls if x[0] == "POST"]) == 1
                and coord._project_dispatch_tracker.blocked()
            )
        else:
            assert (
                result["print_outcome"] == "not_sent"
                and result["reason"] == "requires_original_file"
            )
            assert (
                not any(x[0] == "POST" for x in session.calls)
                and not coord._project_dispatch_tracker.blocked()
            )

    asyncio.run(run())


def test_cancel_after_handoff_keeps_reference_hold_uncertain(monkeypatch):
    from custom_components.bambu_lab.pybambu.project_jobs import ProjectDispatchTracker

    async def run():
        loop = asyncio.get_running_loop()
        handlers = {}
        cloud = SimpleNamespace(_auth_token="private")
        inventory = SimpleNamespace(members={"entry": object()}, cloud=cloud)
        client = SimpleNamespace(_serial="SERIAL", _config={"auth_token": "private"})
        tracker = ProjectDispatchTracker()
        coord = SimpleNamespace(
            client=client,
            inventory=inventory,
            _shutdown=False,
            _project_authorities=set(),
            _project_job_lock=threading.Lock(),
            _project_dispatch_tracker=tracker,
        )
        hass = SimpleNamespace(
            data={DOMAIN: {"entry": coord}},
            async_add_executor_job=lambda fn, *a: loop.run_in_executor(None, fn, *a),
            services=SimpleNamespace(
                async_register=lambda d, n, f, **kw: handlers.update({n: f})
            ),
        )
        started = threading.Event()
        release = threading.Event()

        def execute(_client, _cloud, _id, _os, authority, tracker, _current, _mapping):
            with authority.publication_guard(
                tracker=tracker, expected_name="reference:fixture"
            ):
                pass
            started.set()
            release.wait(2)
            return {"status": "failed", "print_outcome": "unknown"}

        monkeypatch.setattr(
            "custom_components.bambu_lab.cloud_reprint_action.execute_reference",
            execute,
        )
        register_cloud_reprint(hass)
        task = asyncio.create_task(
            handlers["cloud_reprint_completed_job"](
                SimpleNamespace(
                    data={
                        "device_id": "device-entry",
                        "task_id": "123",
                        "handy_os_version": "14",
                        "confirm_original_job_reference": True,
                    }
                )
            )
        )
        assert await asyncio.to_thread(started.wait, 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert tracker.requires_recovery()
        release.set()
        for _ in range(100):
            if not coord._project_authorities:
                break
            await asyncio.sleep(0.01)
        assert tracker.requires_recovery()

    asyncio.run(run())
