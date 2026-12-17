"""Renewing an account's Bambu Cloud sign-in before it expires.

Run in a Home Assistant Python environment; skips when Home Assistant is absent.
"""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

pytest.importorskip("homeassistant")

from homeassistant.config_entries import ConfigEntryState

from custom_components.bambu_lab import account_token_refresh as module
from custom_components.bambu_lab.const import DOMAIN, ENTRY_TYPE, ENTRY_TYPE_MAKERWORLD

DAY = 24 * 3600


def sign_in(username="u_1", token="old", refresh="refresh-1", expires_in=DAY):
    values = {
        "region": "Europe",
        "email": "user@example.com",
        "username": username,
        "auth_token": token,
    }
    if refresh is not None:
        values["refresh_token"] = refresh
        values["token_expires_at"] = time.time() + expires_in
    return values


def printer(entry_id, options):
    return SimpleNamespace(
        entry_id=entry_id,
        data={"serial": entry_id},
        options=options,
        state=ConfigEntryState.LOADED,
    )


def makerworld(entry_id, data):
    return SimpleNamespace(
        entry_id=entry_id,
        data={ENTRY_TYPE: ENTRY_TYPE_MAKERWORLD, **data},
        options={},
        state=ConfigEntryState.LOADED,
    )


class FakeCloud:
    """Stands in for BambuCloud; records each renewal."""

    renewals = []
    fail = False

    def __init__(self, region, email, username, auth_token, **kwargs):
        self.username = username
        self.auth_token = auth_token
        self.refresh_token = kwargs["refresh_token"]
        self.token_expires_at = kwargs["token_expires_at"]

    def refresh_authentication(self):
        if FakeCloud.fail:
            raise PermissionError(400, "Refresh token rejected")
        FakeCloud.renewals.append((self.username, self.refresh_token))
        self.auth_token = "new"
        self.refresh_token = "refresh-2"
        self.token_expires_at = 1e12


@pytest.fixture
def hass(monkeypatch):
    FakeCloud.renewals = []
    FakeCloud.fail = False
    monkeypatch.setattr(module, "BambuCloud", FakeCloud)

    entries = []

    def update_entry(entry, data=None, options=None):
        if data is not None:
            entry.data = data
        if options is not None:
            entry.options = options

    async def run(func, *args):
        return func(*args)

    fake = SimpleNamespace(
        data={DOMAIN: {}},
        entries=entries,
        async_add_executor_job=run,
        config_entries=SimpleNamespace(
            async_entries=lambda domain: list(entries),
            async_update_entry=MagicMock(side_effect=update_entry),
            async_schedule_reload=MagicMock(),
        ),
    )
    return fake


def renew(hass):
    asyncio.run(module.async_renew_expiring_sign_ins(hass))


def test_expiring_sign_in_is_renewed_once_for_every_entry_on_the_account(hass):
    client = MagicMock()
    a = printer("A", sign_in())
    b = printer("B", sign_in(refresh=None))
    world = makerworld("W", sign_in(refresh=None))
    other = printer("O", sign_in(username="u_2", token="other"))
    other.options["token_expires_at"] = time.time() + 60 * DAY
    hass.entries.extend([a, b, world, other])
    hass.data[DOMAIN]["A"] = SimpleNamespace(client=client)

    renew(hass)

    assert FakeCloud.renewals == [("u_1", "refresh-1")]
    for entry in (a, b):
        assert entry.options["auth_token"] == "new"
        assert entry.options["refresh_token"] == "refresh-2"
    assert world.data["auth_token"] == "new"
    assert world.data[ENTRY_TYPE] == ENTRY_TYPE_MAKERWORLD
    assert other.options["auth_token"] == "other"
    client.renew_auth_token.assert_called_once_with("new")
    hass.config_entries.async_schedule_reload.assert_called_once_with("W")


def test_sign_in_far_from_expiry_is_left_alone(hass):
    hass.entries.append(printer("A", sign_in(expires_in=60 * DAY)))
    renew(hass)
    assert FakeCloud.renewals == []
    hass.config_entries.async_update_entry.assert_not_called()


def test_sign_in_without_refresh_token_or_expiry_is_left_alone(hass):
    entry = printer("A", sign_in(refresh=None))
    hass.entries.append(entry)
    renew(hass)
    assert FakeCloud.renewals == []
    assert entry.options["auth_token"] == "old"


def test_failed_renewal_keeps_the_old_sign_in(hass):
    FakeCloud.fail = True
    entry = printer("A", sign_in())
    hass.entries.append(entry)
    renew(hass)
    assert entry.options["auth_token"] == "old"
    assert entry.options["refresh_token"] == "refresh-1"
    hass.config_entries.async_update_entry.assert_not_called()


def test_lan_only_printer_is_ignored(hass):
    hass.entries.append(printer("A", {"access_code": "12345678"}))
    renew(hass)
    assert FakeCloud.renewals == []
