# SPDX-License-Identifier: MIT
"""Real HA form/repair classes with mocked transport; no accounts or hardware."""

import asyncio
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytest.importorskip("homeassistant")
from homeassistant.data_entry_flow import FlowResultType

from custom_components.bambu_lab.config_flow import (
    BambuLabFlowHandler,
    BambuOptionsFlowHandler,
)
from custom_components.bambu_lab.pybambu.bambu_cloud import (
    CodeExpiredError,
    CodeIncorrectError,
    CodeRequiredError,
    TfaCodeRequiredError,
)
from custom_components.bambu_lab.pybambu.signing_store import CredentialImportError
from custom_components.bambu_lab.repairs import SigningRepairFlow, async_create_fix_flow


@pytest.fixture
def entry():
    return SimpleNamespace(
        entry_id="entry-test",
        domain="bambu_lab",
        data={"serial": "TEST", "device_type": "X1C"},
        options={
            "region": "Europe",
            "email": "fixture@example.invalid",
            "username": "fixture",
            "auth_token": "fixture-token",
            "host": "fixture.invalid",
            "access_code": "fixture-code",
            "local_mqtt": True,
            "disable_ssl_verify": False,
            "enable_signed_fans": False,
        },
    )


def setup_flow(flow, tmp_path):
    hass = MagicMock()
    hass.data = {}

    async def executor(fn, *args):
        return fn(*args)

    hass.async_add_executor_job = AsyncMock(side_effect=executor)
    hass.config.path.side_effect = lambda *args: str(tmp_path.joinpath(*args))
    hass.config_entries.async_reload = AsyncMock(return_value=True)
    flow.hass = hass
    flow.context = {}
    return hass


def test_options_menu_does_not_attempt_login(entry, tmp_path):
    async def run():
        flow = BambuOptionsFlowHandler(entry)
        setup_flow(flow, tmp_path)
        flow._bambu_cloud.test_authentication = MagicMock(
            side_effect=AssertionError("network")
        )
        result = await flow.async_step_init()
        assert result["type"] == FlowResultType.MENU
        assert result["menu_options"] == [
            "connection",
            "signed_controls",
            "signed_fans",
        ]
        form = await flow.async_step_signing_import()
        assert set(form["description_placeholders"]) == {"extractor_url", "docs_url"}

    asyncio.run(run())


def test_refresh_is_opt_in_and_persisted_by_retry(entry, tmp_path):
    async def run():
        flow = BambuOptionsFlowHandler(entry)
        hass = setup_flow(flow, tmp_path)
        form = await flow.async_step_signing_retry()
        keys = {str(key): key for key in form["data_schema"].schema}
        assert keys["automatic_signing_refresh"].default() is False
        flow._signing_status = AsyncMock(
            return_value={"configured": True, "crl_stale": False}
        )
        await flow.async_step_signing_retry(
            {"consent": True, "automatic_signing_refresh": True}
        )
        options = hass.config_entries.async_update_entry.call_args.kwargs["options"]
        assert options["automatic_signing_refresh"] is True

    asyncio.run(run())


@pytest.mark.parametrize("flow_type", [BambuOptionsFlowHandler, SigningRepairFlow])
@pytest.mark.parametrize("consent", [True, False, "true", 1])
def test_import_consent_cleanup_and_preserved_connection(
    entry, tmp_path, flow_type, consent
):
    async def run():
        flow = flow_type(entry)
        hass = setup_flow(flow, tmp_path)
        seen = []

        @contextmanager
        def uploaded(hass, file_id):
            assert file_id == "opaque-id"
            try:
                yield tmp_path / "fixture.zip"
            finally:
                seen.append("cleaned")

        hass.data = {"bambu_lab": {entry.entry_id: SimpleNamespace(client=MagicMock())}}
        with (
            patch(
                "custom_components.bambu_lab.signing_flow.process_uploaded_file",
                uploaded,
            ),
            patch.object(
                hass.data["bambu_lab"][entry.entry_id].client,
                "import_signing_credentials",
            ) as importer,
        ):
            result = await flow.async_step_signing_import(
                {"credential_bundle": "opaque-id", "consent": consent}
            )
        assert seen == ["cleaned"]
        if consent is True:
            importer.assert_called_once()
            options = hass.config_entries.async_update_entry.call_args.kwargs["options"]
            assert options == {**entry.options, "enable_signed_fans": True}
            hass.config_entries.async_reload.assert_awaited_once_with(entry.entry_id)
            assert result["type"] == FlowResultType.CREATE_ENTRY
            # None is deliberate: OptionsFlow must not replace the entry with {}.
            assert result["data"] is None
        else:
            importer.assert_not_called()
            hass.config_entries.async_update_entry.assert_not_called()
            assert result["errors"] == {"base": "signing_consent_required"}

    asyncio.run(run())


def test_failed_import_leaves_enabled_entry_and_options_untouched(entry, tmp_path):
    async def run():
        entry.options["enable_signed_fans"] = True
        flow = BambuOptionsFlowHandler(entry)
        hass = setup_flow(flow, tmp_path)

        @contextmanager
        def uploaded(*args):
            yield tmp_path / "fixture.zip"

        hass.data = {"bambu_lab": {entry.entry_id: SimpleNamespace(client=MagicMock())}}
        with (
            patch(
                "custom_components.bambu_lab.signing_flow.process_uploaded_file",
                uploaded,
            ),
            patch.object(
                hass.data["bambu_lab"][entry.entry_id].client,
                "import_signing_credentials",
                side_effect=CredentialImportError("signing_credentials_rejected"),
            ),
        ):
            result = await flow.async_step_signing_import(
                {"credential_bundle": "id", "consent": True}
            )
        assert result["errors"] == {"base": "signing_credentials_rejected"}
        hass.config_entries.async_update_entry.assert_not_called()
        hass.config_entries.async_reload.assert_not_called()

    asyncio.run(run())


@pytest.mark.parametrize("configured,stale", [(False, False), (True, True)])
def test_retry_refuses_invalid_or_stale_material(entry, tmp_path, configured, stale):
    async def run():
        flow = BambuOptionsFlowHandler(entry)
        hass = setup_flow(flow, tmp_path)
        flow._signing_status = AsyncMock(
            return_value={"configured": configured, "crl_stale": stale}
        )
        result = await flow.async_step_signing_retry({"consent": True})
        assert result["errors"] == {"base": "signing_credentials_rejected"}
        hass.config_entries.async_reload.assert_not_called()

    asyncio.run(run())


def test_disable_preserves_connection_and_credentials(entry, tmp_path):
    async def run():
        flow = BambuOptionsFlowHandler(entry)
        hass = setup_flow(flow, tmp_path)
        with patch(
            "custom_components.bambu_lab.signing_flow.ir.async_delete_issue"
        ) as delete:
            await flow.async_step_signing_disable({})
        assert hass.config_entries.async_update_entry.call_args.kwargs["options"] == {
            **entry.options,
            "enable_signed_controls": False,
        }
        delete.assert_called_once_with(hass, "bambu_lab", "signing_entry-test")
        assert not list(tmp_path.iterdir())

    asyncio.run(run())


def test_unsupported_model_cannot_import(entry, tmp_path):
    async def run():
        entry.data["device_type"] = "P1S"
        flow = BambuOptionsFlowHandler(entry)
        hass = setup_flow(flow, tmp_path)
        result = await flow.async_step_signing_import(
            {"credential_bundle": "id", "consent": True}
        )
        assert result["reason"] == "signing_unsupported"
        hass.async_add_executor_job.assert_not_called()

    asyncio.run(run())


def test_repair_owned_by_exact_entry(entry):
    async def run():
        hass = MagicMock()
        hass.config_entries.async_get_entry.return_value = entry
        assert isinstance(
            await async_create_fix_flow(
                hass, "signing_entry-test", {"entry_id": entry.entry_id}
            ),
            SigningRepairFlow,
        )
        assert (
            await async_create_fix_flow(
                hass, "signing_other", {"entry_id": entry.entry_id}
            )
            is None
        )

    asyncio.run(run())


def test_cloud_printer_missing_does_not_select_last_device(entry, tmp_path):
    async def run():
        flow = BambuOptionsFlowHandler(entry)
        hass = setup_flow(flow, tmp_path)
        flow._bambu_cloud.get_device_list = MagicMock(
            return_value=[
                {"dev_id": "OTHER", "name": "Other", "dev_access_code": "fixture"}
            ]
        )
        with patch("custom_components.bambu_lab.config_flow.BambuClient") as client:
            # The printer is missing from the list, so only its own saved details are
            # tried over cloud MQTT, never the other printer's.
            client.return_value.try_connection = AsyncMock(return_value=-1)
            result = await flow.async_step_Bambu_Lan()
        assert result["type"] == FlowResultType.ABORT
        assert result["reason"] == "device_not_found"
        client.assert_called_once()
        assert client.call_args.args[0]["serial"] == entry.data["serial"]
        hass.config_entries.async_update_entry.assert_not_called()

    asyncio.run(run())


@pytest.mark.parametrize("flow_type", [BambuLabFlowHandler, BambuOptionsFlowHandler])
@pytest.mark.parametrize(
    "challenge,field",
    [(CodeRequiredError, "verifyCode"), (TfaCodeRequiredError, "tfaCode")],
)
def test_login_requests_challenge_and_continues(
    entry, tmp_path, flow_type, challenge, field
):
    async def run():
        flow = flow_type(entry) if flow_type is BambuOptionsFlowHandler else flow_type()
        setup_flow(flow, tmp_path)
        flow._bambu_cloud.login = MagicMock(side_effect=challenge())
        next_step = (
            "async_step_Bambu_Lan"
            if flow_type is BambuOptionsFlowHandler
            else "async_step_Bambu_Choose_Device"
        )
        setattr(flow, next_step, AsyncMock(return_value={"next": True}))
        result = await flow.async_step_Bambu(
            {
                "region": "Europe",
                "email": "fixture@example.invalid",
                "password": "SENSITIVE-fixture",
            }
        )
        assert result["errors"]["base"] == field
        assert "password" not in result["data_schema"].schema
        method = (
            "login_with_verification_code"
            if field == "verifyCode"
            else "login_with_2fa_code"
        )
        setattr(flow._bambu_cloud, method, MagicMock())
        result = await flow.async_step_Bambu({field: "123456"})
        assert result == {"next": True}

    asyncio.run(run())


@pytest.mark.parametrize(
    "error,reason",
    [(CodeIncorrectError, "code_incorrect"), (CodeExpiredError, "code_expired")],
)
def test_code_failure_can_request_new_code(entry, tmp_path, error, reason):
    async def run():
        flow = BambuOptionsFlowHandler(entry)
        setup_flow(flow, tmp_path)
        flow.authentication_type = "verifyCode"
        flow._bambu_cloud.login_with_verification_code = MagicMock(side_effect=error())
        result = await flow.async_step_Bambu({"verifyCode": "123456"})
        assert result["errors"]["base"] == reason
        flow._bambu_cloud.request_new_code = MagicMock()
        result = await flow.async_step_Bambu({"newCode": True})
        flow._bambu_cloud.request_new_code.assert_called_once()
        assert result["step_id"] == "Bambu"

    asyncio.run(run())


@pytest.mark.parametrize("flow_type", [BambuLabFlowHandler, BambuOptionsFlowHandler])
def test_failed_login_does_not_echo_password_or_exception(
    entry, tmp_path, flow_type, caplog
):
    async def run():
        flow = flow_type(entry) if flow_type is BambuOptionsFlowHandler else flow_type()
        setup_flow(flow, tmp_path)
        flow._bambu_cloud.login = MagicMock(
            side_effect=RuntimeError("SENSITIVE-fixture")
        )
        result = await flow.async_step_Bambu(
            {
                "region": "Europe",
                "email": "fixture@example.invalid",
                "password": "SENSITIVE-fixture",
            }
        )
        assert result["errors"]["base"] == "cannot_connect"
        password_marker = next(
            k for k in result["data_schema"].schema if str(k) == "password"
        )
        assert password_marker.description == {"suggested_value": ""}
        assert "SENSITIVE-fixture" not in caplog.text

    asyncio.run(run())


def test_unsupported_existing_entry_still_offers_disable(entry, tmp_path):
    async def run():
        entry.data["device_type"] = "P1S"
        entry.options["enable_signed_fans"] = True
        flow = BambuOptionsFlowHandler(entry)
        setup_flow(flow, tmp_path)
        flow._signing_status = AsyncMock(
            return_value={"configured": False, "reason": "credentials_missing"}
        )
        result = await flow.async_step_signed_fans()
        assert result["menu_options"] == ["signing_disable"]

    asyncio.run(run())


def test_failed_reload_is_reported_and_disable_applies_beforehand(entry, tmp_path):
    async def run():
        flow = BambuOptionsFlowHandler(entry)
        hass = setup_flow(flow, tmp_path)
        client = MagicMock()
        hass.data = {"bambu_lab": {entry.entry_id: SimpleNamespace(client=client)}}

        async def reload(entry_id):
            client.disable_signing.assert_called_once()
            return False

        hass.config_entries.async_reload.side_effect = reload
        with (
            patch("custom_components.bambu_lab.signing_flow.ir.async_delete_issue"),
            patch(
                "custom_components.bambu_lab.signing_flow.ir.async_create_issue"
            ) as create,
        ):
            result = await flow.async_step_signing_disable({})
        assert result["type"] == FlowResultType.ABORT
        assert result["reason"] == "signing_reload_failed"
        assert create.call_args.kwargs["is_fixable"]
        client.publish.assert_not_called()

    asyncio.run(run())


@pytest.mark.parametrize(
    "model,local,allowed",
    [
        ("X2D", False, True),
        ("X1C", False, True),
        ("X2D", True, True),
        ("A1", False, True),
        ("A1", True, True),
        ("H2D", False, False),
        ("A1MINI", False, False),
    ],
)
def test_broad_flow_supported_models_for_both_monitor_modes(
    entry, tmp_path, model, local, allowed
):
    async def run():
        entry.data["device_type"] = model
        entry.options["local_mqtt"] = local
        flow = BambuOptionsFlowHandler(entry)
        hass = setup_flow(flow, tmp_path)
        flow._signing_status = AsyncMock(
            return_value={"configured": True, "crl_stale": False, "valid_until": None}
        )
        menu = await flow.async_step_signed_controls()
        assert ("signing_retry" in menu["menu_options"]) is allowed
        result = await flow.async_step_signing_retry(
            {"consent": True, "signed_write_transport": "cloud"}
        )
        if allowed:
            assert result["type"] == FlowResultType.CREATE_ENTRY
            opts = hass.config_entries.async_update_entry.call_args.kwargs["options"]
            assert opts["enable_signed_controls"] is True
            assert opts["signed_write_transport"] == "cloud"
            assert opts["enable_signed_fans"] is False
            assert opts["host"] == "fixture.invalid"
        else:
            assert result["reason"] == "signing_unsupported"
            hass.config_entries.async_update_entry.assert_not_called()

    asyncio.run(run())


@pytest.mark.parametrize("model", ["X2D", "A1"])
@pytest.mark.parametrize(
    "monitor,transport",
    [(False, "cloud"), (False, "local"), (True, "cloud"), (True, "local")],
)
def test_broad_transport_is_selected_without_changing_monitor(
    entry, tmp_path, model, monitor, transport
):
    async def run():
        entry.data["device_type"] = model
        entry.options["local_mqtt"] = monitor
        flow = BambuOptionsFlowHandler(entry)
        hass = setup_flow(flow, tmp_path)
        flow._signing_status = AsyncMock(
            return_value={"configured": True, "crl_stale": False, "valid_until": None}
        )
        await flow.async_step_signed_controls()
        result = await flow.async_step_signing_retry(
            {"consent": True, "signed_write_transport": transport}
        )
        assert result["type"] == FlowResultType.CREATE_ENTRY
        options = hass.config_entries.async_update_entry.call_args.kwargs["options"]
        assert options == {
            **entry.options,
            "signed_write_transport": transport,
            "enable_signed_controls": True,
        }
        hass.config_entries.async_reload.assert_awaited_once_with(entry.entry_id)

    asyncio.run(run())


@pytest.mark.parametrize(
    "transport,missing,error",
    [
        (None, None, "signing_transport_required"),
        ("local", "access_code", "signing_local_credentials_missing"),
        ("local", "host", "signing_local_credentials_missing"),
        ("cloud", "username", "signing_cloud_credentials_missing"),
        ("cloud", "auth_token", "signing_cloud_credentials_missing"),
    ],
)
def test_broad_transport_requires_explicit_choice_and_credentials(
    entry, tmp_path, transport, missing, error
):
    async def run():
        if missing:
            entry.options[missing] = ""
        flow = BambuOptionsFlowHandler(entry)
        hass = setup_flow(flow, tmp_path)
        flow._signing_status = AsyncMock(
            return_value={"configured": True, "crl_stale": False, "valid_until": None}
        )
        await flow.async_step_signed_controls()
        result = await flow.async_step_signing_retry(
            {"consent": True, "signed_write_transport": transport}
        )
        assert result["errors"] == {"base": error}
        hass.config_entries.async_update_entry.assert_not_called()
        hass.config_entries.async_reload.assert_not_awaited()

    asyncio.run(run())


def test_change_writer_revokes_old_session_before_reload_without_command(
    entry, tmp_path
):
    async def run():
        entry.options.update(
            enable_signed_controls=True, signed_write_transport="local"
        )
        flow = BambuOptionsFlowHandler(entry)
        hass = setup_flow(flow, tmp_path)
        client = MagicMock()
        hass.data = {"bambu_lab": {entry.entry_id: SimpleNamespace(client=client)}}
        flow._signing_status = AsyncMock(
            return_value={"configured": True, "crl_stale": False, "valid_until": None}
        )

        async def reload(_):
            client.disable_signing.assert_called_once()
            client.publish.assert_not_called()
            return True

        hass.config_entries.async_reload.side_effect = reload
        await flow.async_step_signed_controls()
        await flow.async_step_signing_retry(
            {"consent": True, "signed_write_transport": "cloud"}
        )

    asyncio.run(run())


def test_invalid_broad_import_cleans_upload_without_replacing_bundle(entry, tmp_path):
    async def run():
        flow = BambuOptionsFlowHandler(entry)
        hass = setup_flow(flow, tmp_path)
        flow._signing_status = AsyncMock(
            return_value={"configured": False, "reason": "credentials_missing"}
        )
        seen = []

        @contextmanager
        def uploaded(*args):
            try:
                yield tmp_path / "fixture.zip"
            finally:
                seen.append("cleaned")

        await flow.async_step_signed_controls()
        hass.data = {"bambu_lab": {entry.entry_id: SimpleNamespace(client=MagicMock())}}
        with (
            patch(
                "custom_components.bambu_lab.signing_flow.process_uploaded_file",
                uploaded,
            ),
            patch.object(
                hass.data["bambu_lab"][entry.entry_id].client,
                "import_signing_credentials",
            ) as importer,
        ):
            result = await flow.async_step_signing_import(
                {"credential_bundle": "opaque-id", "consent": True}
            )
        assert result["errors"] == {"base": "signing_transport_required"}
        assert seen == ["cleaned"]
        importer.assert_not_called()
        hass.config_entries.async_update_entry.assert_not_called()
        hass.config_entries.async_reload.assert_not_awaited()

    asyncio.run(run())


def test_provision_requires_consent_and_uses_explicit_local_package(entry, tmp_path):
    async def run():
        flow = BambuOptionsFlowHandler(entry)
        hass = setup_flow(flow, tmp_path)
        client = MagicMock()
        client.provision_signing_credentials.return_value = "updated"
        hass.data = {"bambu_lab": {entry.entry_id: SimpleNamespace(client=client)}}
        hass.config.is_allowed_path.return_value = True
        path = str(tmp_path / "fixture.apk")
        with (
            patch(
                "custom_components.bambu_lab.signing_flow.extract_reviewed_apk",
                return_value=(b"key", b"cert"),
            ) as extract,
            patch(
                "custom_components.bambu_lab.signing_flow.capture_generation",
                return_value=b"generation",
            ),
            patch(
                "custom_components.bambu_lab.signing_flow.encode_bootstrap",
                return_value={"private": "fixture"},
            ),
            patch(
                "custom_components.bambu_lab.signing_flow.request_credentials",
                new=AsyncMock(return_value={"issued": "fixture"}),
            ) as request,
        ):
            denied = await flow.async_step_signing_provision(
                {"app_package_path": path, "consent": False}
            )
            assert denied["errors"]["base"] == "signing_consent_required"
            request.assert_not_awaited()
            result = await flow.async_step_signing_provision(
                {"app_package_path": path, "consent": True}
            )
        assert result["type"] == FlowResultType.CREATE_ENTRY
        extract.assert_called_once_with(Path(path))
        request.assert_awaited_once_with(b"key", b"cert", "Europe")
        assert client.provision_signing_credentials.call_args.args[1:] == (
            {"issued": "fixture"},
            {"private": "fixture"},
            b"generation",
        )
        assert (
            hass.config_entries.async_update_entry.call_args.kwargs["options"][
                "automatic_signing_refresh"
            ]
            is True
        )

    asyncio.run(run())


@pytest.mark.parametrize("flow_type", [BambuOptionsFlowHandler, SigningRepairFlow])
def test_automatic_setup_is_explicit_and_needs_no_package_path(
    entry, tmp_path, flow_type
):
    async def run():
        flow = flow_type(entry)
        hass = setup_flow(flow, tmp_path)
        client = MagicMock()
        client.provision_signing_credentials.return_value = "updated"
        hass.data = {"bambu_lab": {entry.entry_id: SimpleNamespace(client=client)}}
        with (
            patch(
                "custom_components.bambu_lab.signing_flow.acquire_reviewed_bootstrap",
                new=AsyncMock(return_value=(b"key", b"cert")),
            ) as acquire,
            patch(
                "custom_components.bambu_lab.signing_flow.capture_generation",
                return_value=b"generation",
            ),
            patch(
                "custom_components.bambu_lab.signing_flow.encode_bootstrap",
                return_value={"private": "fixture"},
            ),
            patch(
                "custom_components.bambu_lab.signing_flow.request_credentials",
                new=AsyncMock(return_value={"issued": "fixture"}),
            ) as request,
        ):
            form = await flow.async_step_signing_automatic()
            assert form["type"] == FlowResultType.FORM
            assert "app_package_path" not in {
                str(key) for key in form["data_schema"].schema
            }
            acquire.assert_not_awaited()
            denied = await flow.async_step_signing_automatic({"consent": False})
            assert denied["errors"]["base"] == "signing_consent_required"
            acquire.assert_not_awaited()
            result = await flow.async_step_signing_automatic({"consent": True})
        assert result["type"] == FlowResultType.CREATE_ENTRY
        acquire.assert_awaited_once_with(executor=hass.async_add_executor_job)
        request.assert_awaited_once_with(b"key", b"cert", "Europe")
        assert client.provision_signing_credentials.call_args.args[1:] == (
            {"issued": "fixture"},
            {"private": "fixture"},
            b"generation",
        )
        assert (
            hass.config_entries.async_update_entry.call_args.kwargs["options"][
                "automatic_signing_refresh"
            ]
            is True
        )

    asyncio.run(run())


def test_automatic_download_failure_preserves_options(entry, tmp_path):
    async def run():
        flow = BambuOptionsFlowHandler(entry)
        hass = setup_flow(flow, tmp_path)
        with (
            patch(
                "custom_components.bambu_lab.signing_flow.acquire_reviewed_bootstrap",
                new=AsyncMock(side_effect=ValueError("network")),
            ) as acquire,
            patch(
                "custom_components.bambu_lab.signing_flow.request_credentials",
                new=AsyncMock(),
            ) as request,
        ):
            result = await flow.async_step_signing_automatic({"consent": True})
        assert result["errors"]["base"] == "signing_provision_failed"
        acquire.assert_awaited_once()
        request.assert_not_awaited()
        hass.config_entries.async_update_entry.assert_not_called()

    asyncio.run(run())


def test_cancel_during_publication_drains_executor_before_return(entry, tmp_path):
    async def run():
        flow = BambuOptionsFlowHandler(entry)
        hass = setup_flow(flow, tmp_path)
        client = MagicMock()
        client.provision_signing_credentials.return_value = "updated"
        hass.data = {"bambu_lab": {entry.entry_id: SimpleNamespace(client=client)}}
        entered, release = asyncio.Event(), asyncio.Event()

        async def executor(fn, *args):
            if fn == client.provision_signing_credentials:
                entered.set()
                await release.wait()
            return fn(*args)

        hass.async_add_executor_job = AsyncMock(side_effect=executor)
        with (
            patch(
                "custom_components.bambu_lab.signing_flow.acquire_reviewed_bootstrap",
                new=AsyncMock(return_value=(b"key", b"cert")),
            ),
            patch(
                "custom_components.bambu_lab.signing_flow.capture_generation",
                return_value=b"generation",
            ),
            patch(
                "custom_components.bambu_lab.signing_flow.encode_bootstrap",
                return_value={"private": "fixture"},
            ),
            patch(
                "custom_components.bambu_lab.signing_flow.request_credentials",
                new=AsyncMock(return_value={"issued": "fixture"}),
            ),
        ):
            task = asyncio.create_task(
                flow.async_step_signing_automatic({"consent": True})
            )
            await entered.wait()
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
        client.provision_signing_credentials.assert_called_once()
        hass.config_entries.async_update_entry.assert_not_called()

    asyncio.run(run())


def test_automatic_broad_controls_validate_transport_before_download(entry, tmp_path):
    async def run():
        flow = BambuOptionsFlowHandler(entry)
        hass = setup_flow(flow, tmp_path)
        flow._signing_option = "enable_signed_controls"
        entry.options["username"] = ""
        with patch(
            "custom_components.bambu_lab.signing_flow.acquire_reviewed_bootstrap",
            new=AsyncMock(),
        ) as acquire:
            result = await flow.async_step_signing_automatic(
                {"consent": True, "signed_write_transport": "cloud"}
            )
        assert result["errors"]["base"] == "signing_cloud_credentials_missing"
        acquire.assert_not_awaited()
        hass.config_entries.async_update_entry.assert_not_called()

    asyncio.run(run())
