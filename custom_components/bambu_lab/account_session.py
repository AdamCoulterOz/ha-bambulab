"""Account-scoped private rotation lifecycle for loaded printer entries."""

from __future__ import annotations

import asyncio
import time
from datetime import timedelta

from homeassistant.core import callback
from homeassistant.helpers.event import async_track_time_interval

from .const import DOMAIN, LOGGERFORHA
from .pybambu.account_identity import access_deadline, verify_account_identity
from .pybambu.account_refresh import AccountCredentials, AccountTokenManager
from .pybambu.account_store import AccountStore

_KEY = f"{DOMAIN}_account_sessions"
_FLOW_KEY = f"{DOMAIN}_account_login_reservations"


def reserve_login_flow(hass, identity, marker):
    hass.data.setdefault(_FLOW_KEY, {}).setdefault(identity, set()).add(marker)


def release_login_flow(hass, identity, marker):
    registry = hass.data.get(_FLOW_KEY, {})
    markers = registry.get(identity)
    if markers is not None:
        markers.discard(marker)
        if not markers:
            registry.pop(identity, None)


class AccountSession:
    def __init__(self, hass, entry):
        self.hass = hass
        self.region = entry.options.get("region", "")
        self.username = entry.options.get("username", "")
        self.store = AccountStore(
            hass.config.path(".storage"),
            "china" if self.region == "China" else "global",
            self.username,
        )
        if self.store.identity != entry.options.get("account_store_id"):
            raise ValueError("account session identity changed")
        self.members = {}
        self.pending = set()
        self.reloads = set()
        self.manager = None
        self.record = None
        self.task = None
        self.started = asyncio.Lock()
        self.unsub = None
        self.status = "loading"

    async def attach(self, entry, coordinator):
        region = "china" if entry.options.get("region") == "China" else "global"
        if (
            AccountStore(
                self.hass.config.path(".storage"),
                region,
                entry.options.get("username", ""),
            ).identity
            != self.store.identity
        ):
            raise ValueError("account session identity changed")
        self.members[entry.entry_id] = (entry, coordinator)
        async with self.started:
            if self.task is not None and not self.task.done():
                await asyncio.shield(self.task)
            stored = await self.hass.async_add_executor_job(self.store.read)
            if not stored:
                raise ValueError("account session unavailable")
            if (
                self.record is not None
                and stored["generation"] < self.record["generation"]
            ):
                raise ValueError("account generation regressed")
            changed = (
                self.record is not None
                and stored["generation"] > self.record["generation"]
            )
            if self.record is None or changed:
                self.record = stored
                r = self.record
                credentials = AccountCredentials(
                    r["access_token"], r.get("refresh_token")
                )

                def persist(new, generation):
                    now = time.time()
                    refresh_deadline = (
                        new.login_issued_ns / 1e9 + new.refresh_expires_in
                        if new.refresh_expires_in is not None
                        else self.record.get("refresh_expires_at")
                        if new.refresh_token == self.record.get("refresh_token")
                        else None
                    )
                    self.store.commit(
                        new, generation, access_deadline(new, now), refresh_deadline
                    )

                def verify(new):
                    return verify_account_identity(
                        self.region,
                        self.username,
                        self.manager._credentials.access_token,
                        new,
                    )

                self.manager = AccountTokenManager(
                    self.region,
                    credentials,
                    r["generation"],
                    persist,
                    verify,
                    self.store.begin,
                    pending=r["refresh_pending"],
                )
                self.status = (
                    "reauth_required"
                    if r["refresh_pending"] or not r.get("refresh_token")
                    else "expiry_unknown"
                    if not isinstance(r.get("expires_at"), (int, float))
                    else "ready"
                )
            if self.unsub is None:
                self.unsub = async_track_time_interval(
                    self.hass, self.schedule, timedelta(minutes=1)
                )
            r = self.record
            if entry.entry_id not in self.members:
                return
            # Prior to the first MQTT connect, adopt the already-committed
            # authoritative token without retiring any live channel.
            if coordinator.client.client is None:
                if r["refresh_pending"]:
                    coordinator.client.fence_uncertain_account()
                else:
                    coordinator.client._auth_token = r["access_token"]
                    coordinator.client._config["auth_token"] = r["access_token"]
                    coordinator.client.bambu_cloud._auth_token = r["access_token"]
                    coordinator.client._account_token_generation = r["generation"]
                if entry.options.get("auth_token") != r["access_token"]:
                    options = dict(entry.options)
                    options["auth_token"] = r["access_token"]
                    self.hass.config_entries.async_update_entry(entry, options=options)
            if changed:
                self.pending.update(id for id in self.members if id != entry.entry_id)
                await self._apply_record()
            self.schedule()

    @callback
    def schedule(self, _now=None):
        if (
            not self.members
            or self.manager is None
            or self.task
            and not self.task.done()
        ):
            return
        if self.pending:
            self.task = self.hass.async_create_task(self._apply_record())
            return
        if self.status != "ready":
            return
        refresh_expires = self.record.get("refresh_expires_at")
        if isinstance(refresh_expires, (int, float)) and time.time() >= refresh_expires:
            self.status = "reauth_required"
            for _entry, coordinator in self.members.values():
                coordinator.account_refresh_status = self.status
            return
        expires = self.record.get("expires_at")
        if not isinstance(expires, (int, float)) or time.time() < expires - 300:
            return
        self.task = self.hass.async_create_task(self._refresh())

    async def _refresh(self):
        reserved = []
        members = list(self.members.items())

        def reserve_all():
            output = []
            for _entry_id, (_entry, coordinator) in members:
                if not coordinator.client.reserve_account_token_rotation():
                    for client in output:
                        client.cancel_account_token_rotation()
                    return []
                output.append(coordinator.client)
            return output

        try:
            for _entry_id, (_entry, coordinator) in members:
                tracker = getattr(coordinator, "_project_dispatch_tracker", None)
                client = coordinator.client
                if (
                    getattr(coordinator, "_project_dispatch_uncertain", False)
                    or (tracker is not None and tracker.requires_recovery())
                    or client._transport_retired
                    or client._monitor_retired_event.is_set()
                    or client._writer_retired_event.is_set()
                ):
                    self.status = "human_recovery_required"
                    coordinator.account_refresh_status = self.status
                    return
                if tracker is not None and tracker.blocked():
                    return
            reserved = await self.hass.async_add_executor_job(reserve_all)
            if not reserved:
                return
            if any(self.members.get(id) != pair for id, pair in members):
                await self.hass.async_add_executor_job(
                    lambda: [
                        client.cancel_account_token_rotation() for client in reserved
                    ]
                )
                return
            result = await self.hass.async_add_executor_job(
                self.manager.refresh, self.record["generation"]
            )
            record = await self.hass.async_add_executor_job(self.store.read)
            if (
                not record
                or record["refresh_pending"]
                or record["generation"] != result["generation"]
            ):
                raise ValueError("account generation changed")
            if (
                not result["changed"]
                and record["generation"] == self.record["generation"]
            ):
                for client in reserved:
                    client.cancel_account_token_rotation()
                return
            self.record = record
            if not record.get("refresh_token"):
                self.status = "reauth_required"
            self.pending.update(self.members)
            await self._apply_record()
        except Exception as exc:
            self.status = "reauth_required"
            LOGGERFORHA.warning("Account token refresh failed (%s)", type(exc).__name__)
            if reserved:
                await self.hass.async_add_executor_job(
                    lambda: [client.fence_uncertain_account() for client in reserved]
                )
            for _entry, coordinator in self.members.values():
                coordinator.account_refresh_status = self.status
        finally:
            if not self.members:
                self._release()

    async def _apply_record(self):
        try:
            for entry_id in list(self.pending):
                pair = self.members.get(entry_id)
                if pair is None:
                    self.pending.discard(entry_id)
                    continue
                entry, coordinator = pair
                tracker = getattr(coordinator, "_project_dispatch_tracker", None)
                if getattr(coordinator, "_project_dispatch_uncertain", False) or (
                    tracker is not None and tracker.requires_recovery()
                ):
                    self.pending.discard(entry_id)
                    coordinator.account_refresh_status = "human_recovery_required"
                    continue
                if tracker is not None and tracker.blocked():
                    continue
                options = dict(entry.options)
                options["auth_token"] = self.record["access_token"]
                self.hass.config_entries.async_update_entry(entry, options=options)
                outcome = await self.hass.async_add_executor_job(
                    coordinator.client.apply_cloud_account_token,
                    self.username,
                    self.record["access_token"],
                    self.record["generation"],
                )
                if self.members.get(entry_id) != (entry, coordinator):
                    self.pending.discard(entry_id)
                    continue
                if outcome not in ("deferred", "writer_unavailable"):
                    self.pending.discard(entry_id)
                coordinator.account_refresh_status = (
                    "ready" if outcome == "updated" else "reauth_transport_" + outcome
                )
                if outcome == "monitor_restart_required":
                    task = self.hass.async_create_task(
                        self._reload_after_settlement(
                            entry_id,
                            entry,
                            coordinator,
                            self.record["generation"],
                            self.task,
                        )
                    )
                    self.reloads.add(task)
                    task.add_done_callback(self._reload_finished)
        finally:
            if not self.members:
                self._release()

    def _reload_finished(self, task):
        self.reloads.discard(task)
        if not task.cancelled():
            error = task.exception()
            if error is not None:
                LOGGERFORHA.warning(
                    "Account monitor reconnect failed (%s)", type(error).__name__
                )

    async def _reload_after_settlement(
        self, entry_id, entry, coordinator, generation, refresh_task
    ):
        if refresh_task is not None and refresh_task is not asyncio.current_task():
            await asyncio.shield(refresh_task)
        if (
            self.members.get(entry_id) != (entry, coordinator)
            or not self.record
            or self.record["generation"] != generation
            or self.hass.config_entries.async_get_entry(entry_id) is not entry
        ):
            return
        tracker = getattr(coordinator, "_project_dispatch_tracker", None)
        client = coordinator.client
        if (
            getattr(coordinator, "_project_dispatch_uncertain", False)
            or (tracker is not None and tracker.requires_recovery())
            or client._transport_retired
            or client._monitor_retired_event.is_set()
            or client._writer_retired_event.is_set()
        ):
            coordinator.account_refresh_status = "human_recovery_required"
            return
        if tracker is not None and tracker.blocked():
            self.pending.add(entry_id)
            return
        reloaded = await self.hass.config_entries.async_reload(entry_id)
        if reloaded is False and self.members.get(entry_id) == (entry, coordinator):
            # The entry stayed loaded with its old monitor: apply the token again later.
            self.pending.add(entry_id)

    def detach(self, entry_id):
        self.members.pop(entry_id, None)
        self.pending.discard(entry_id)
        if not self.members:
            if self.unsub:
                self.unsub()
                self.unsub = None
            if self.task is None or self.task.done():
                self._release()

    def _release(self):
        registry = self.hass.data.get(_KEY, {})
        if registry.get(self.store.identity) is self:
            registry.pop(self.store.identity, None)


async def attach_account_session(hass, entry, coordinator):
    ref = entry.options.get("account_store_id")
    if not ref:
        return None
    registry = hass.data.setdefault(_KEY, {})
    session = registry.get(ref)
    if session is None:
        session = AccountSession(hass, entry)
        registry[ref] = session
    try:
        await session.attach(entry, coordinator)
    except BaseException:
        session.detach(entry.entry_id)
        raise
    return session


async def async_release_account_record(hass, entry, options) -> None:
    """Remove the saved account record named by ``options`` once no other entry uses it.

    Call it while ``options`` still holds the account's region and username: the record
    can only be found from them, so it must run before an entry forgets the account
    (when it is deleted, or switched to a LAN-only connection).
    """
    from .pybambu.account_store import AccountStoreError

    ref = options.get("account_store_id")
    if not ref:
        return
    region = "china" if options.get("region") == "China" else "global"
    try:
        store = AccountStore(
            hass.config.path(".storage"), region, options.get("username", "")
        )
        if store.identity != ref:
            raise AccountStoreError("account session identity changed")
        refs = {
            e.options.get("account_store_id")
            for e in hass.config_entries.async_entries(DOMAIN)
            if e.entry_id != entry.entry_id
        }
        if hass.data.get(_FLOW_KEY, {}).get(ref):
            refs.add(ref)
        await hass.async_add_executor_job(store.remove_if_unreferenced, refs)
    except (OSError, AccountStoreError) as error:
        LOGGERFORHA.warning(
            "Account credential cleanup was not completed (%s)", type(error).__name__
        )
