"""Renew Bambu Cloud sign-ins before they expire, once per account.

A sign-in made with a password or an email code comes with a refresh token and an
expiry. A little before the expiry this swaps the refresh token for a new login and
gives it to every entry on that account: printers, MakerWorld and filament
inventory. Without this the sign-in runs out and every entry raises the
authentication_failed repair until the user signs in again.
"""

from __future__ import annotations

import time
from datetime import timedelta

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_call_later, async_track_time_interval

from .const import (
    DOMAIN,
    ENTRY_TYPE,
    ENTRY_TYPE_FILAMENT_INVENTORY,
    ENTRY_TYPE_MAKERWORLD,
    LOGGER,
)
from .log_redaction import register_auth_token
from .pybambu.bambu_cloud import BambuCloud

# Renew this long before the login expires.
RENEW_BEFORE_EXPIRY = timedelta(days=14)
CHECK_INTERVAL = timedelta(hours=6)
FIRST_CHECK_DELAY = timedelta(minutes=5)

_DATA_KEY = f"{DOMAIN}_token_refresh"


def _keeps_sign_in_in_data(entry: ConfigEntry) -> bool:
    """MakerWorld and filament inventory entries keep the sign-in in data, printers in options."""
    return entry.data.get(ENTRY_TYPE) in (
        ENTRY_TYPE_MAKERWORLD,
        ENTRY_TYPE_FILAMENT_INVENTORY,
    )


def _sign_in(entry: ConfigEntry):
    return entry.data if _keeps_sign_in_in_data(entry) else entry.options


async def async_renew_expiring_sign_ins(hass: HomeAssistant) -> None:
    """Renew each account's sign-in that expires soon, and hand it to its entries."""
    accounts: dict[tuple[str, str], list[ConfigEntry]] = {}
    for entry in hass.config_entries.async_entries(DOMAIN):
        sign_in = _sign_in(entry)
        region, username = sign_in.get("region", ""), sign_in.get("username", "")
        if region and username and sign_in.get("auth_token"):
            accounts.setdefault((region, username), []).append(entry)

    now = time.time()
    for (region, username), entries in accounts.items():
        # The entry with the newest renewable sign-in speaks for the account.
        renewable = [
            entry
            for entry in entries
            if _sign_in(entry).get("refresh_token")
            and _sign_in(entry).get("token_expires_at")
        ]
        if not renewable:
            continue
        owner = max(renewable, key=lambda entry: _sign_in(entry)["token_expires_at"])
        sign_in = _sign_in(owner)
        if sign_in["token_expires_at"] - now > RENEW_BEFORE_EXPIRY.total_seconds():
            continue

        cloud = BambuCloud(
            region,
            sign_in.get("email", ""),
            username,
            sign_in["auth_token"],
            refresh_token=sign_in["refresh_token"],
            token_expires_at=sign_in["token_expires_at"],
        )
        try:
            await hass.async_add_executor_job(cloud.refresh_authentication)
        except Exception as err:
            # The old login still works until it expires; the next check tries again.
            LOGGER.warning(f"Could not renew the Bambu Cloud sign-in: {err}")
            continue

        register_auth_token(cloud.auth_token)
        register_auth_token(cloud.refresh_token)
        renewed = {
            "auth_token": cloud.auth_token,
            "refresh_token": cloud.refresh_token,
            "token_expires_at": cloud.token_expires_at,
        }
        for entry in entries:
            _hand_over(hass, entry, renewed)
        LOGGER.info(f"Renewed the Bambu Cloud sign-in for {len(entries)} entries")


@callback
def _hand_over(hass: HomeAssistant, entry: ConfigEntry, renewed: dict) -> None:
    if _keeps_sign_in_in_data(entry):
        hass.config_entries.async_update_entry(entry, data={**entry.data, **renewed})
        # Their coordinators hold the old login; a reload is cheap and has no printer link.
        if entry.state is ConfigEntryState.LOADED:
            hass.config_entries.async_schedule_reload(entry.entry_id)
        return

    hass.config_entries.async_update_entry(entry, options={**entry.options, **renewed})
    # A printer keeps its open connection, which the old login still covers, and
    # uses the new one from its next connection on.
    coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    client = getattr(coordinator, "client", None)
    if client is not None:
        client.renew_auth_token(renewed["auth_token"])


@callback
def async_start_sign_in_renewal(hass: HomeAssistant) -> None:
    """Start the shared renewal check, once for the whole integration (async_setup)."""
    if _DATA_KEY in hass.data:
        return

    async def _check(_now=None) -> None:
        await async_renew_expiring_sign_ins(hass)

    hass.data[_DATA_KEY] = [
        async_call_later(hass, FIRST_CHECK_DELAY, _check),
        async_track_time_interval(hass, _check, CHECK_INTERVAL),
    ]
