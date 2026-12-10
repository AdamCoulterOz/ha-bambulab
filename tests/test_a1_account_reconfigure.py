"""Offline coverage for converting an existing LAN A1 entry to account mode."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytest.importorskip("homeassistant")
from homeassistant.data_entry_flow import FlowResultType

from custom_components.bambu_lab.config_flow import BambuOptionsFlowHandler


def default(form, name):
    return next(
        marker.default() for marker in form["data_schema"].schema if str(marker) == name
    )


def fixture():
    entry = SimpleNamespace(
        entry_id="existing-id",
        domain="bambu_lab",
        data={"serial": "A1-SERIAL", "device_type": "A1", "keep": "data"},
        options={
            "region": "",
            "email": "",
            "username": "",
            "auth_token": "",
            "host": "old-host",
            "access_code": "old-code",
            "local_mqtt": True,
            "usage_hours": 42,
            "print_cache_count": 7,
            "timelapse_cache_count": 3,
            "disable_ssl_verify": False,
            "enable_firmware_update": True,
            "unrelated": "preserved",
        },
    )
    flow = BambuOptionsFlowHandler(entry)
    hass = MagicMock()

    async def executor(fn, *args):
        return fn(*args)

    hass.async_add_executor_job = AsyncMock(side_effect=executor)
    hass.config_entries.async_reload = AsyncMock(return_value=True)
    hass.config_entries.async_entries.return_value = []
    flow.hass, flow.context = hass, {}
    cloud = MagicMock(username="account-user", auth_token="account-token")
    cloud.peek_login_credentials.return_value = None
    cloud.get_device_list.return_value = [
        {"dev_id": "OTHER", "name": "Other", "dev_access_code": "other-code"},
        {"dev_id": "A1-SERIAL", "name": "A1", "dev_access_code": "fresh-code"},
    ]
    client = MagicMock()
    client.try_connection = AsyncMock(return_value=0)
    client.get_device.return_value.info.ip_address = "new-host"
    return entry, flow, hass, cloud, client


def test_explicit_account_login_preserves_entry_and_local_monitoring():
    async def run():
        entry, flow, hass, cloud, client = fixture()
        original_data, original_options = dict(entry.data), dict(entry.options)
        with (
            patch(
                "custom_components.bambu_lab.config_flow.BambuCloud", return_value=cloud
            ),
            patch(
                "custom_components.bambu_lab.config_flow.BambuClient",
                return_value=client,
            ),
        ):
            selection = await flow.async_step_connection()
            assert selection["step_id"] == "connection"
            await flow.async_step_connection({"printer_mode": "bambu"})
            form = await flow.async_step_Bambu(
                {
                    "region": "Other",
                    "email": "user@example.invalid",
                    "password": "password-fixture",
                }
            )
            assert default(form, "access_code") == "fresh-code"
            assert default(form, "serial") == "A1-SERIAL"
            assert default(form, "local_mqtt") is True
            submitted = {
                "host": "new-host",
                "serial": "A1-SERIAL",
                "local_mqtt": True,
                "access_code": default(form, "access_code"),
                "usage_hours": "42",
                "print_cache_count": "7",
                "timelapse_cache_count": "3",
                "advanced": {
                    "disable_ssl_verify": False,
                    "enable_firmware_update": True,
                },
            }
            result = await flow.async_step_Bambu_Lan(submitted)
        assert result["type"] == FlowResultType.CREATE_ENTRY and result["data"] is None
        update = hass.config_entries.async_update_entry.call_args.kwargs
        assert update["entry"] is entry and update["data"] == original_data
        assert update["options"] == {
            **original_options,
            "region": "Other",
            "email": "user@example.invalid",
            "username": "account-user",
            "auth_token": "account-token",
            "name": "A1",
            "host": "new-host",
            "access_code": "fresh-code",
            "force_ip": False,
            "print_cache_max_mb": 0,
            "register_cards": True,
        }
        hass.config_entries.async_reload.assert_awaited_once_with("existing-id")
        assert "password-fixture" not in repr(update)

    asyncio.run(run())


def test_fresh_login_saves_private_reference_without_exposing_refresh():
    async def run():
        from custom_components.bambu_lab.pybambu.account_refresh import (
            AccountCredentials,
        )
        from custom_components.bambu_lab.pybambu.account_store import AccountStore

        entry, flow, hass, cloud, client = fixture()
        cloud.peek_login_credentials.return_value = AccountCredentials(
            "account-token", "private-fixture-refresh", 300, 600
        )
        hass.config.path.return_value = "/private/storage"
        hass.data = {}
        cloud.username = "u_123"
        ref = AccountStore("/private/storage", "global", "u_123").identity
        with (
            patch(
                "custom_components.bambu_lab.config_flow.BambuCloud", return_value=cloud
            ),
            patch(
                "custom_components.bambu_lab.config_flow.BambuClient",
                return_value=client,
            ),
            patch(
                "custom_components.bambu_lab.config_flow.establish_login",
                return_value=ref,
            ) as establish,
        ):
            await flow.async_step_connection({"printer_mode": "bambu"})
            form = await flow.async_step_Bambu(
                {
                    "region": "Other",
                    "email": "user@example.invalid",
                    "password": "password-fixture",
                }
            )
            submitted = {
                "host": "new-host",
                "serial": "A1-SERIAL",
                "local_mqtt": True,
                "access_code": default(form, "access_code"),
                "usage_hours": "42",
                "print_cache_count": "7",
                "timelapse_cache_count": "3",
                "advanced": {
                    "disable_ssl_verify": False,
                    "enable_firmware_update": True,
                },
            }
            result = await flow.async_step_Bambu_Lan(submitted)
        assert (
            result["type"] == FlowResultType.CREATE_ENTRY and establish.call_count == 1
        )
        assert (
            hass.config_entries.async_update_entry.call_args.kwargs["options"][
                "account_store_id"
            ]
            == ref
        )
        assert "private-fixture-refresh" not in repr(
            hass.config_entries.async_update_entry.call_args
        )

    asyncio.run(run())


@pytest.mark.parametrize(
    "cloud_code,expected",
    [("fresh-code", "fresh-code"), ("", "old-code"), (None, "old-code")],
)
def test_code_fallback_and_retry_preserves_user_input(cloud_code, expected):
    async def run():
        entry, flow, hass, cloud, client = fixture()
        cloud.get_device_list.return_value[-1]["dev_access_code"] = cloud_code
        flow._bambu_cloud = cloud
        flow._explicit_account_login = True
        with patch(
            "custom_components.bambu_lab.config_flow.BambuClient", return_value=client
        ):
            form = await flow.async_step_Bambu_Lan()
            assert default(form, "access_code") == expected
            client.try_connection.return_value = 5
            retry = await flow.async_step_Bambu_Lan(
                {
                    "host": "new-host",
                    "access_code": "user-code",
                    "print_cache_count": "7",
                    "timelapse_cache_count": "3",
                    "usage_hours": "42",
                }
            )
            assert default(retry, "access_code") == "user-code"
        hass.config_entries.async_update_entry.assert_not_called()

    asyncio.run(run())


def test_wrong_account_and_failed_login_leave_entry_untouched(caplog):
    async def run():
        entry, flow, hass, cloud, client = fixture()
        flow._bambu_cloud = cloud
        cloud.get_device_list.return_value = [
            {"dev_id": "OTHER", "name": "Other", "dev_access_code": "other-code"}
        ]
        # A printer missing from the list is still tried over cloud MQTT; this account can't reach it.
        client.try_connection.return_value = 5
        with patch(
            "custom_components.bambu_lab.config_flow.BambuClient", return_value=client
        ):
            result = await flow.async_step_Bambu(
                {
                    "region": "Other",
                    "email": "user@example.invalid",
                    "password": "password-fixture",
                }
            )
        assert result["reason"] == "device_not_found"
        cloud.login.side_effect = RuntimeError("password-fixture")
        result = await flow.async_step_Bambu(
            {
                "region": "Other",
                "email": "user@example.invalid",
                "password": "password-fixture",
            }
        )
        assert result["errors"]["base"] == "cannot_connect"
        assert next(
            m for m in result["data_schema"].schema if str(m) == "password"
        ).description == {"suggested_value": ""}
        assert "password-fixture" not in caplog.text
        hass.config_entries.async_update_entry.assert_not_called()
        hass.config_entries.async_reload.assert_not_awaited()

    asyncio.run(run())


def test_failed_persist_keeps_login_material_for_retry(tmp_path, monkeypatch):
    from homeassistant.exceptions import HomeAssistantError

    import custom_components.bambu_lab.pybambu.account_store as store_module
    from custom_components.bambu_lab.config_flow import _persist_account_login
    from custom_components.bambu_lab.pybambu.account_refresh import AccountCredentials
    from custom_components.bambu_lab.pybambu.account_store import AccountStore
    from custom_components.bambu_lab.pybambu.bambu_cloud import BambuCloud

    async def run():
        cloud = BambuCloud("", "", "", "")
        cloud._username = "u_123"
        credentials = AccountCredentials(
            "opaque-access",
            "private-fixture-refresh",
            300,
            600,
            login_issued_ns=100_000_000_000,
        )
        cloud._last_login_credentials = credentials
        hass = MagicMock()
        hass.data = {}
        hass.config.path.return_value = str(tmp_path)

        async def execute(fn, *args):
            return fn(*args)

        hass.async_add_executor_job = execute
        verify = MagicMock(side_effect=[False, True])
        monkeypatch.setattr(store_module, "verify_account_identity", verify)
        with pytest.raises(HomeAssistantError):
            await _persist_account_login(hass, cloud, "Other")
        assert cloud.peek_login_credentials() is credentials
        ref, marker = await _persist_account_login(hass, cloud, "Other")
        store = AccountStore(tmp_path, "global", "u_123")
        record = store.read()
        assert ref == store.identity and marker and record["generation"] == 0
        assert (
            record["refresh_token"] == "private-fixture-refresh"
            and record["login_issued_ns"] == credentials.login_issued_ns
        )
        assert cloud.peek_login_credentials() is None

    asyncio.run(run())
