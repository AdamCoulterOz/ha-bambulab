"""Account-shared refresh persistence and entry lifecycle."""

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

pytest.importorskip("homeassistant")
from custom_components.bambu_lab import account_session
from custom_components.bambu_lab.pybambu.account_refresh import AccountCredentials
from custom_components.bambu_lab.pybambu.account_store import AccountStore


class Response:
    status_code = 200

    def iter_content(self, _):
        yield json.dumps(
            {"accessToken": "new", "refreshToken": "new-refresh", "expiresIn": 3600}
        ).encode()

    def close(self):
        pass


def fake_client(outcome="updated"):
    import threading

    return SimpleNamespace(
        client=None,
        _auth_token="old",
        _config={},
        bambu_cloud=SimpleNamespace(_auth_token="old"),
        apply_cloud_account_token=Mock(return_value=outcome),
        reserve_account_token_rotation=Mock(return_value=True),
        cancel_account_token_rotation=Mock(),
        fence_uncertain_account=Mock(),
        _transport_retired=False,
        _monitor_retired_event=threading.Event(),
        _writer_retired_event=threading.Event(),
    )


def test_shared_session_rotates_once_and_detaches_without_deleting_store(
    tmp_path, monkeypatch
):
    async def run():
        store = AccountStore(tmp_path, "global", "u_123")
        store.establish(AccountCredentials("old", "refresh"), time.time() + 3600, None)
        loop = asyncio.get_running_loop()

        def executor(fn, *args):
            return loop.run_in_executor(None, fn, *args)

        def update(entry, *, options):
            entry.options = options

        hass = SimpleNamespace(
            data={},
            config=SimpleNamespace(path=lambda _: str(tmp_path)),
            config_entries=SimpleNamespace(async_update_entry=update),
            async_add_executor_job=executor,
            async_create_task=asyncio.create_task,
        )
        monkeypatch.setattr(
            account_session, "async_track_time_interval", lambda *_: lambda: None
        )

        def entry(id):
            return SimpleNamespace(
                entry_id=id,
                options={
                    "region": "Other",
                    "username": "u_123",
                    "auth_token": "old",
                    "account_store_id": store.identity,
                },
            )

        def coord():
            return SimpleNamespace(client=fake_client(), account_refresh_status="ready")

        e1, e2 = entry("a"), entry("b")
        c1, c2 = coord(), coord()
        s = await account_session.attach_account_session(hass, e1, c1)
        assert await account_session.attach_account_session(hass, e2, c2) is s
        s.manager._verify_identity = lambda _: True
        original = s.manager.refresh
        calls = []

        def refresh(generation):
            return original(
                generation, post=lambda *a, **k: calls.append(1) or Response()
            )

        s.manager.refresh = refresh
        s.record["expires_at"] = 0
        s.schedule()
        await s.task
        assert (
            calls == [1]
            and store.read()["generation"] == 1
            and not store.read()["refresh_pending"]
        )
        assert e1.options["auth_token"] == e2.options["auth_token"] == "new"
        assert (
            c1.client.apply_cloud_account_token.call_count
            == c2.client.apply_cloud_account_token.call_count
            == 1
        )
        s.detach("a")
        assert s.members
        s.detach("b")
        assert not s.members and store.path.exists()

    asyncio.run(run())


def test_busy_publication_defers_local_apply_without_second_refresh(
    tmp_path, monkeypatch
):
    async def run():
        store = AccountStore(tmp_path, "global", "u_123")
        store.establish(AccountCredentials("old", "refresh"), time.time() + 3600, None)
        loop = asyncio.get_running_loop()
        update = Mock(
            side_effect=lambda entry, **kw: setattr(entry, "options", kw["options"])
        )
        hass = SimpleNamespace(
            data={},
            config=SimpleNamespace(path=lambda _: str(tmp_path)),
            config_entries=SimpleNamespace(async_update_entry=update),
            async_add_executor_job=lambda fn, *args: loop.run_in_executor(
                None, fn, *args
            ),
            async_create_task=asyncio.create_task,
        )
        monkeypatch.setattr(
            account_session, "async_track_time_interval", lambda *_: lambda: None
        )
        entry = SimpleNamespace(
            entry_id="a",
            options={
                "region": "Other",
                "username": "u_123",
                "auth_token": "old",
                "account_store_id": store.identity,
            },
        )
        apply = Mock(side_effect=["deferred", "updated"])
        client = fake_client()
        client.apply_cloud_account_token = apply
        s = await account_session.attach_account_session(
            hass, entry, SimpleNamespace(client=client, account_refresh_status="ready")
        )
        s.manager._verify_identity = lambda _: True
        original = s.manager.refresh
        calls = []
        s.manager.refresh = lambda generation: original(
            generation, post=lambda *a, **k: calls.append(1) or Response()
        )
        s.record["expires_at"] = 0
        s.schedule()
        await s.task
        assert s.pending == {"a"} and calls == [1]
        s.schedule()
        await s.task
        assert not s.pending and calls == [1] and apply.call_count == 2
        s.detach("a")

    asyncio.run(run())


def test_busy_member_prevents_rotation_handoff_for_all_entries(tmp_path, monkeypatch):
    async def run():
        store = AccountStore(tmp_path, "global", "u_123")
        store.establish(AccountCredentials("old", "refresh"), time.time() + 3600, None)
        loop = asyncio.get_running_loop()
        hass = SimpleNamespace(
            data={},
            config=SimpleNamespace(path=lambda _: str(tmp_path)),
            config_entries=SimpleNamespace(async_update_entry=Mock()),
            async_add_executor_job=lambda fn, *args: loop.run_in_executor(
                None, fn, *args
            ),
            async_create_task=asyncio.create_task,
        )
        monkeypatch.setattr(
            account_session, "async_track_time_interval", lambda *_: lambda: None
        )

        def entry(id):
            return SimpleNamespace(
                entry_id=id,
                options={
                    "region": "Other",
                    "username": "u_123",
                    "auth_token": "old",
                    "account_store_id": store.identity,
                },
            )

        first, second = fake_client(), fake_client()
        second.reserve_account_token_rotation.return_value = False
        s = await account_session.attach_account_session(
            hass, entry("a"), SimpleNamespace(client=first)
        )
        await account_session.attach_account_session(
            hass, entry("b"), SimpleNamespace(client=second)
        )
        refresh = Mock()
        s.manager.refresh = refresh
        s.record["expires_at"] = 0
        s.schedule()
        await s.task
        assert not refresh.called and not store.read()["refresh_pending"]
        first.cancel_account_token_rotation.assert_called_once()
        s.detach("a")
        s.detach("b")

    asyncio.run(run())


def test_normal_project_hold_defers_refresh_without_requiring_reauth(
    tmp_path, monkeypatch
):
    async def run():
        store = AccountStore(tmp_path, "global", "u_123")
        store.establish(AccountCredentials("old", "refresh"), time.time() + 3600, None)
        loop = asyncio.get_running_loop()
        hass = SimpleNamespace(
            data={},
            config=SimpleNamespace(path=lambda _: str(tmp_path)),
            config_entries=SimpleNamespace(async_update_entry=Mock()),
            async_add_executor_job=lambda fn, *args: loop.run_in_executor(
                None, fn, *args
            ),
            async_create_task=asyncio.create_task,
        )
        monkeypatch.setattr(
            account_session, "async_track_time_interval", lambda *_: lambda: None
        )
        entry = SimpleNamespace(
            entry_id="a",
            options={
                "region": "Other",
                "username": "u_123",
                "auth_token": "old",
                "account_store_id": store.identity,
            },
        )
        tracker = SimpleNamespace(
            blocked=Mock(return_value=True), requires_recovery=Mock(return_value=False)
        )
        coord = SimpleNamespace(
            client=fake_client(),
            _project_dispatch_tracker=tracker,
            account_refresh_status="ready",
        )
        s = await account_session.attach_account_session(hass, entry, coord)
        refresh = Mock()
        s.manager.refresh = refresh
        s.record["expires_at"] = 0
        s.schedule()
        await s.task
        assert (
            s.status == "ready"
            and not refresh.called
            and not store.read()["refresh_pending"]
        )
        tracker.requires_recovery.return_value = True
        s.schedule()
        await s.task
        assert s.status == "human_recovery_required" and not refresh.called
        s.detach("a")

    asyncio.run(run())


def test_unload_during_refresh_never_publishes_stale_entry(tmp_path, monkeypatch):
    import threading

    async def run():
        store = AccountStore(tmp_path, "global", "u_123")
        store.establish(AccountCredentials("old", "refresh"), time.time() + 3600, None)
        loop = asyncio.get_running_loop()
        updates = Mock()
        hass = SimpleNamespace(
            data={},
            config=SimpleNamespace(path=lambda _: str(tmp_path)),
            config_entries=SimpleNamespace(async_update_entry=updates),
            async_add_executor_job=lambda fn, *args: loop.run_in_executor(
                None, fn, *args
            ),
            async_create_task=asyncio.create_task,
        )
        monkeypatch.setattr(
            account_session, "async_track_time_interval", lambda *_: lambda: None
        )
        entry = SimpleNamespace(
            entry_id="a",
            options={
                "region": "Other",
                "username": "u_123",
                "auth_token": "old",
                "account_store_id": store.identity,
            },
        )
        client = fake_client()
        apply = client.apply_cloud_account_token
        s = await account_session.attach_account_session(
            hass, entry, SimpleNamespace(client=client, account_refresh_status="ready")
        )
        s.manager._verify_identity = lambda _: True
        started = threading.Event()
        release = threading.Event()
        original = s.manager.refresh

        def post(*a, **k):
            started.set()
            assert release.wait(3)
            return Response()

        s.manager.refresh = lambda generation: original(generation, post=post)
        s.record["expires_at"] = 0
        s.schedule()
        assert await asyncio.to_thread(started.wait, 2)
        s.detach("a")
        release.set()
        await s.task
        assert (
            store.read()["generation"] == 1 and not apply.called and not updates.called
        )

    asyncio.run(run())


def test_reattach_during_exchange_restores_timer(tmp_path, monkeypatch):
    import threading

    async def run():
        store = AccountStore(tmp_path, "global", "u_123")
        store.establish(AccountCredentials("old", "refresh"), time.time() + 3600, None)
        loop = asyncio.get_running_loop()
        hass = SimpleNamespace(
            data={},
            config=SimpleNamespace(path=lambda _: str(tmp_path)),
            config_entries=SimpleNamespace(
                async_update_entry=lambda entry, **kw: setattr(
                    entry, "options", kw["options"]
                )
            ),
            async_add_executor_job=lambda fn, *args: loop.run_in_executor(
                None, fn, *args
            ),
            async_create_task=asyncio.create_task,
        )
        registrations = []
        monkeypatch.setattr(
            account_session,
            "async_track_time_interval",
            lambda *_: registrations.append(1) or (lambda: None),
        )

        def entry(id):
            return SimpleNamespace(
                entry_id=id,
                options={
                    "region": "Other",
                    "username": "u_123",
                    "auth_token": "old",
                    "account_store_id": store.identity,
                },
            )

        s = await account_session.attach_account_session(
            hass,
            entry("a"),
            SimpleNamespace(client=fake_client(), account_refresh_status="ready"),
        )
        s.manager._verify_identity = lambda _: True
        started = threading.Event()
        release = threading.Event()
        original = s.manager.refresh

        def post(*a, **k):
            started.set()
            assert release.wait(3)
            return Response()

        s.manager.refresh = lambda generation: original(generation, post=post)
        s.record["expires_at"] = 0
        s.schedule()
        assert await asyncio.to_thread(started.wait, 2)
        s.detach("a")
        assert s.unsub is None
        attached = asyncio.create_task(
            account_session.attach_account_session(
                hass,
                entry("b"),
                SimpleNamespace(client=fake_client(), account_refresh_status="ready"),
            )
        )
        await asyncio.sleep(0)
        release.set()
        assert await attached is s
        assert (
            len(registrations) == 2
            and s.unsub is not None
            and s.record["generation"] == 1
        )
        s.detach("b")

    asyncio.run(run())


def test_last_detach_during_standalone_adoption_releases_registry(
    tmp_path, monkeypatch
):
    import threading

    async def run():
        store = AccountStore(tmp_path, "global", "u_123")
        store.establish(AccountCredentials("old", "refresh"), time.time() + 3600, None)
        loop = asyncio.get_running_loop()
        hass = SimpleNamespace(
            data={},
            config=SimpleNamespace(path=lambda _: str(tmp_path)),
            config_entries=SimpleNamespace(
                async_update_entry=lambda entry, **kw: setattr(
                    entry, "options", kw["options"]
                )
            ),
            async_add_executor_job=lambda fn, *args: loop.run_in_executor(
                None, fn, *args
            ),
            async_create_task=asyncio.create_task,
        )
        monkeypatch.setattr(
            account_session, "async_track_time_interval", lambda *_: lambda: None
        )
        entry = SimpleNamespace(
            entry_id="a",
            options={
                "region": "Other",
                "username": "u_123",
                "auth_token": "old",
                "account_store_id": store.identity,
            },
        )
        client = fake_client()
        started = threading.Event()
        release = threading.Event()

        def apply(*_):
            started.set()
            assert release.wait(3)
            return "updated"

        client.apply_cloud_account_token = apply
        s = await account_session.attach_account_session(
            hass, entry, SimpleNamespace(client=client, account_refresh_status="ready")
        )
        s.pending.add("a")
        s.schedule()
        assert await asyncio.to_thread(started.wait, 2)
        s.detach("a")
        release.set()
        await s.task
        assert (
            store.identity not in hass.data.get(account_session._KEY, {})
            and store.path.exists()
        )

    asyncio.run(run())


def test_crashed_exchange_loads_as_reauth_required(tmp_path, monkeypatch):
    async def run():
        store = AccountStore(tmp_path, "global", "u_123")
        store.establish(AccountCredentials("old", "refresh"), 0, None)
        store.begin(0)
        loop = asyncio.get_running_loop()
        hass = SimpleNamespace(
            data={},
            config=SimpleNamespace(path=lambda _: str(tmp_path)),
            config_entries=SimpleNamespace(async_update_entry=Mock()),
            async_add_executor_job=lambda fn, *args: loop.run_in_executor(
                None, fn, *args
            ),
            async_create_task=asyncio.create_task,
        )
        monkeypatch.setattr(
            account_session, "async_track_time_interval", lambda *_: lambda: None
        )
        entry = SimpleNamespace(
            entry_id="a",
            options={
                "region": "Other",
                "username": "u_123",
                "auth_token": "old",
                "account_store_id": store.identity,
            },
        )
        coord = SimpleNamespace(client=fake_client())
        s = await account_session.attach_account_session(hass, entry, coord)
        assert (
            s.status == "reauth_required"
            and s.manager.status()["uncertain"]
            and s.task is None
        )
        coord.client.fence_uncertain_account.assert_called_once()
        s.detach("a")

    asyncio.run(run())


def test_real_ha_job_classifies_timer_as_loop_callback():
    from homeassistant.core import HassJob, HassJobType

    assert (
        HassJob(account_session.AccountSession.schedule).job_type
        is HassJobType.Callback
    )


def test_diagnostics_exposes_status_without_account_credentials():
    from custom_components.bambu_lab.diagnostics import (
        TO_REDACT,
        account_refresh_diagnostics,
    )

    session = SimpleNamespace(
        status="ready",
        record={
            "generation": 3,
            "refresh_pending": False,
            "refresh_token": "SECRET-REFRESH",
            "access_token": "SECRET-ACCESS",
        },
    )
    result = account_refresh_diagnostics(
        SimpleNamespace(account_session=session, account_refresh_status="ready")
    )
    assert result == {
        "status": "ready",
        "refresh_available": True,
        "reauth_needed": False,
        "generation": 3,
    }
    assert "SECRET" not in repr(result) and {
        "refresh_token",
        "access_token",
        "account_store_id",
    } <= set(TO_REDACT)


def test_entry_removal_retains_shared_store_then_removes_last(tmp_path, monkeypatch):
    from custom_components.bambu_lab import async_remove_entry

    async def run():
        store = AccountStore(tmp_path, "global", "u_123")
        store.establish(AccountCredentials("old", "refresh"), time.time() + 3600, None)
        loop = asyncio.get_running_loop()
        entries = []
        hass = SimpleNamespace(
            data={},
            config=SimpleNamespace(path=lambda _: str(tmp_path)),
            config_entries=SimpleNamespace(async_entries=lambda _: entries),
            async_add_executor_job=lambda fn, *args: loop.run_in_executor(
                None, fn, *args
            ),
        )
        monkeypatch.setattr(
            "custom_components.bambu_lab.issue_registry.async_delete_issue",
            lambda *_: None,
        )
        monkeypatch.setattr(
            "custom_components.bambu_lab._async_unregister_unused_cards", AsyncMock()
        )

        def entry(id):
            return SimpleNamespace(
                entry_id=id,
                data={},
                options={
                    "region": "Other",
                    "username": "u_123",
                    "account_store_id": store.identity,
                },
            )

        first, second = entry("a"), entry("b")
        entries[:] = [first, second]
        await async_remove_entry(hass, first)
        assert store.path.exists()
        entries[:] = [second]
        account_session.reserve_login_flow(hass, store.identity, "pending-flow")
        await async_remove_entry(hass, second)
        assert store.path.exists()
        account_session.release_login_flow(hass, store.identity, "pending-flow")
        await async_remove_entry(hass, second)
        assert not store.path.exists()

    asyncio.run(run())


def test_real_ha_interval_tick_runs_on_event_loop(tmp_path):
    import threading
    from datetime import timedelta

    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.event import async_track_time_interval

    async def run():
        hass = HomeAssistant(str(tmp_path))
        session = object.__new__(account_session.AccountSession)
        session.hass = hass
        session.members = {"a": object()}
        session.manager = object()
        session.pending = set()
        session.task = None
        session.status = "ready"
        session.record = {"expires_at": 0}
        reached = asyncio.Event()
        loop_thread = threading.get_ident()
        observed = []

        async def refresh():
            observed.append(threading.get_ident())
            reached.set()

        session._refresh = refresh
        unsubscribe = async_track_time_interval(
            hass, session.schedule, timedelta(milliseconds=10)
        )
        try:
            await asyncio.wait_for(reached.wait(), 1)
        finally:
            unsubscribe()
        assert observed == [loop_thread]

    asyncio.run(run())


def test_expired_refresh_token_never_exchanges(tmp_path, monkeypatch):
    async def run():
        store = AccountStore(tmp_path, "global", "u_123")
        store.establish(
            AccountCredentials("old", "refresh"), time.time() + 3600, time.time() - 1
        )
        loop = asyncio.get_running_loop()
        hass = SimpleNamespace(
            data={},
            config=SimpleNamespace(path=lambda _: str(tmp_path)),
            config_entries=SimpleNamespace(async_update_entry=Mock()),
            async_add_executor_job=lambda fn, *args: loop.run_in_executor(
                None, fn, *args
            ),
            async_create_task=asyncio.create_task,
        )
        monkeypatch.setattr(
            account_session, "async_track_time_interval", lambda *_: lambda: None
        )
        entry = SimpleNamespace(
            entry_id="a",
            options={
                "region": "Other",
                "username": "u_123",
                "auth_token": "old",
                "account_store_id": store.identity,
            },
        )
        coord = SimpleNamespace(client=fake_client(), account_refresh_status="ready")
        s = await account_session.attach_account_session(hass, entry, coord)
        assert (
            s.status == "reauth_required"
            and s.task is None
            and not store.read()["refresh_pending"]
        )
        s.detach("a")

    asyncio.run(run())


@pytest.mark.parametrize("reloaded", [True, False])
def test_cloud_monitor_reload_only_current_entry_after_refresh_settles(
    tmp_path, monkeypatch, reloaded
):
    async def run():
        store = AccountStore(tmp_path, "global", "u_123")
        store.establish(AccountCredentials("old", "refresh"), time.time() + 3600, None)
        loop = asyncio.get_running_loop()
        entries = {}
        reloads = []

        async def reload(id):
            reloads.append(id)
            return reloaded

        def update(entry, *, options):
            entry.options = options

        hass = SimpleNamespace(
            data={},
            config=SimpleNamespace(path=lambda _: str(tmp_path)),
            config_entries=SimpleNamespace(
                async_update_entry=update,
                async_get_entry=entries.get,
                async_reload=reload,
            ),
            async_add_executor_job=lambda fn, *args: loop.run_in_executor(
                None, fn, *args
            ),
            async_create_task=asyncio.create_task,
        )
        monkeypatch.setattr(
            account_session, "async_track_time_interval", lambda *_: lambda: None
        )
        entry = SimpleNamespace(
            entry_id="cloud",
            options={
                "region": "Other",
                "username": "u_123",
                "auth_token": "old",
                "account_store_id": store.identity,
            },
        )
        entries["cloud"] = entry
        client = fake_client("monitor_restart_required")
        coord = SimpleNamespace(client=client, account_refresh_status="ready")
        s = await account_session.attach_account_session(hass, entry, coord)
        s.manager._verify_identity = lambda _: True
        original = s.manager.refresh
        s.manager.refresh = lambda generation: original(
            generation, post=lambda *a, **k: Response()
        )
        s.task = asyncio.create_task(s._refresh())
        await s.task
        if s.reloads:
            await asyncio.gather(*s.reloads)
        assert reloads == ["cloud"] and entry.options["auth_token"] == "new"
        # A reload that kept the old monitor leaves the token to be applied again.
        assert ("cloud" in s.pending) is not reloaded
        s.detach("cloud")

    asyncio.run(run())


def test_new_login_generation_adopted_by_already_loaded_account(tmp_path, monkeypatch):
    async def run():
        store = AccountStore(tmp_path, "global", "u_123")
        store.establish(AccountCredentials("old", "refresh"), time.time() + 3600, None)
        loop = asyncio.get_running_loop()
        update = Mock(
            side_effect=lambda entry, **kw: setattr(entry, "options", kw["options"])
        )
        hass = SimpleNamespace(
            data={},
            config=SimpleNamespace(path=lambda _: str(tmp_path)),
            config_entries=SimpleNamespace(async_update_entry=update),
            async_add_executor_job=lambda fn, *args: loop.run_in_executor(
                None, fn, *args
            ),
            async_create_task=asyncio.create_task,
        )
        monkeypatch.setattr(
            account_session, "async_track_time_interval", lambda *_: lambda: None
        )

        def entry(id, token):
            return SimpleNamespace(
                entry_id=id,
                options={
                    "region": "Other",
                    "username": "u_123",
                    "auth_token": token,
                    "account_store_id": store.identity,
                },
            )

        def coord():
            return SimpleNamespace(client=fake_client(), account_refresh_status="ready")

        e1 = entry("a", "old")
        c1 = coord()
        s = await account_session.attach_account_session(hass, e1, c1)
        store.establish(
            AccountCredentials("new", "new-refresh"), time.time() + 3600, None
        )
        e2 = entry("b", "new")
        c2 = coord()
        assert await account_session.attach_account_session(hass, e2, c2) is s
        assert s.record["generation"] == 1 and e1.options["auth_token"] == "new"
        c1.client.apply_cloud_account_token.assert_called_once_with("u_123", "new", 1)
        s.detach("a")
        s.detach("b")

    asyncio.run(run())


@pytest.mark.parametrize("shared", [False, True])
def test_switching_to_lan_releases_the_saved_account_session(tmp_path, shared):
    from unittest.mock import MagicMock, patch

    from custom_components.bambu_lab.config_flow import BambuOptionsFlowHandler

    async def run():
        store = AccountStore(tmp_path, "global", "u_123")
        store.establish(AccountCredentials("old", "refresh"), time.time() + 3600, None)
        loop = asyncio.get_running_loop()
        account = {
            "region": "Other",
            "email": "user@example.invalid",
            "username": "u_123",
            "auth_token": "old",
            "account_store_id": store.identity,
        }
        entry = SimpleNamespace(
            entry_id="a",
            data={"serial": "SERIAL", "device_type": "X1C"},
            options={
                **account,
                "account_login_reservation": "marker",
                "name": "Printer",
            },
        )
        other = SimpleNamespace(
            entry_id="b", data={"serial": "OTHER"}, options=dict(account)
        )
        updates = []

        def update(entry=None, *, options, **kwargs):
            updates.append(dict(options))
            entry.options = options

        hass = MagicMock()
        hass.data = {}
        hass.config.path = lambda _: str(tmp_path)
        hass.config_entries.async_entries = lambda _: (
            [entry, other] if shared else [entry]
        )
        hass.config_entries.async_update_entry = update
        hass.config_entries.async_reload = AsyncMock()
        hass.async_add_executor_job = lambda fn, *args: loop.run_in_executor(
            None, fn, *args
        )
        flow = BambuOptionsFlowHandler(entry)
        flow.hass = hass
        client = MagicMock(try_connection=AsyncMock(return_value=0))
        client.get_device.return_value.info.ip_address = "192.0.2.1"
        client.get_device.return_value.info.device_type = "X1C"
        with patch(
            "custom_components.bambu_lab.config_flow.BambuClient", return_value=client
        ):
            result = await flow.async_step_Lan(
                {
                    "host": "192.0.2.1",
                    "access_code": "12345678",
                    "print_cache_count": "1",
                    "timelapse_cache_count": "1",
                    "usage_hours": "0",
                    "advanced": {
                        "disable_ssl_verify": False,
                        "enable_firmware_update": False,
                    },
                }
            )
        assert result["type"] == "create_entry"
        assert (
            "account_store_id" not in entry.options
            and "account_login_reservation" not in entry.options
        )
        assert entry.options["username"] == "" and entry.options["auth_token"] == ""
        assert store.path.exists() is shared

    asyncio.run(run())


def test_reusing_a_saved_login_keeps_its_account_session_reference():
    from custom_components.bambu_lab.config_flow import _saved_account_ref

    entries = [
        SimpleNamespace(
            options={
                "username": "u_1",
                "auth_token": "tok",
                "account_store_id": "ref-1",
            }
        ),
        SimpleNamespace(options={"username": "u_2", "auth_token": "tok2"}),
    ]
    hass = SimpleNamespace(
        config_entries=SimpleNamespace(async_entries=lambda _: entries)
    )
    assert (
        _saved_account_ref(hass, SimpleNamespace(username="u_1", auth_token="tok"))
        == "ref-1"
    )
    # Another account, a changed token or an entry without a saved session gives none.
    assert (
        _saved_account_ref(hass, SimpleNamespace(username="u_1", auth_token="other"))
        is None
    )
    assert (
        _saved_account_ref(hass, SimpleNamespace(username="u_2", auth_token="tok2"))
        is None
    )
    assert _saved_account_ref(hass, SimpleNamespace(username="", auth_token="")) is None
