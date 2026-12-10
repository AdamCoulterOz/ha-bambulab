"""Scope, session, and broker boundary for signed controls; no network."""

import json
import threading
from unittest.mock import MagicMock

import pytest
from pybambu.bambu_client import BambuClient
from pybambu.const import FansEnum
from pybambu.signing import CommandSigningError


def client_for(**settings):
    config = {
        "host": "192.0.2.1",
        "serial": "TEST",
        "device_type": "X2D",
        "access_code": "access",
        "username": "user",
        "auth_token": "token",
        "region": "Other",
        "enable_signed_controls": True,
    }
    config.update(settings)
    client = BambuClient(config)
    client.client = MagicMock()
    client.client.publish.return_value.rc = 0
    client._writer_ready = True
    client.command_signer = MagicMock()
    client.command_signer.configured = True
    client.command_signer.ready = True
    client.command_signer.sign_print_command.return_value = '{"signed":true}'
    client.get_device().print_fun._encryption_enabled = True
    return client


@pytest.mark.parametrize("model", ["X2D", "A1"])
@pytest.mark.parametrize(
    "command",
    [
        "print_speed",
        "pause",
        "resume",
        "stop",
        "gcode_line",
        "project_file",
        "skip_objects",
        "ams_control",
        "ams_change_filament",
        "ams_filament_setting",
        "ams_get_rfid",
        "ams_filament_drying",
        "print_option",
        "buzzer_ctrl",
        "set_airduct",
    ],
)
def test_signed_print_routes_without_changing_message(command, model):
    client = client_for(device_type=model)
    message = {"print": {"command": command, "param": "test", "url": "test"}}
    assert client.publish(message)
    client.command_signer.sign_print_command.assert_called_once_with(message)
    assert client.client.publish.call_args.args[1] == '{"signed":true}'


@pytest.mark.parametrize(
    "settings",
    [
        {"enable_signed_controls": False},
        {"device_type": "H2D"},
        {"device_type": "A1MINI"},
        {"enable_signed_controls": 1},
        {
            "device_type": "X1C",
            "enable_signed_controls": False,
            "enable_signed_fans": True,
        },
    ],
)
def test_no_generic_authority_without_cloud_scope(settings):
    client = client_for(**settings)
    assert not client.publish({"print": {"command": "pause"}})
    client.command_signer.sign_print_command.assert_not_called()
    client.client.publish.assert_not_called()


def test_legacy_fans_and_x2d_secondary_are_separately_scoped():
    legacy = client_for(
        device_type="X1C", enable_signed_controls=False, enable_signed_fans=True
    )
    legacy.command_signer.sign_fan_command.return_value = "legacy"
    assert legacy.signed_fans_ready and not legacy.signed_controls_ready
    assert legacy.publish_fan(FansEnum.CHAMBER, 20)
    assert not legacy.publish_fan(FansEnum.SECONDARY_AUXILIARY, 20)
    expanded = client_for()
    assert expanded.publish_fan(FansEnum.SECONDARY_AUXILIARY, 20)
    message = expanded.command_signer.sign_print_command.call_args.args[0]
    assert message["print"]["param"] == "M106 P10 S51\n"


def test_signing_and_transport_failure_are_never_replayed_or_unsigned():
    client = client_for()
    client.command_signer.sign_print_command.side_effect = CommandSigningError(
        "private fragment"
    )
    assert not client.publish({"print": {"command": "pause"}})
    client.client.publish.assert_not_called()
    client.command_signer.sign_print_command.side_effect = None
    writer = client.client
    writer.publish.side_effect = RuntimeError("private fragment")
    assert not client.publish({"print": {"command": "pause"}})
    assert writer.publish.call_count == 1
    assert client.client is None
    client.command_signer.reset_session()
    assert writer.publish.call_count == 1


def test_no_client_or_revoked_authority_signs():
    client = client_for()
    client.client = None
    assert not client.publish({"print": {"command": "pause"}})
    client.client = MagicMock()
    client.disable_signing()
    assert not client.publish({"print": {"command": "pause"}})
    client.command_signer.sign_print_command.assert_not_called()
    assert not client.signed_controls_ready


def test_refresh_defers_while_signed_publish_is_waiting_for_receipt(tmp_path):
    from unittest.mock import patch

    client = client_for(signing_path=str(tmp_path))
    entered, release = threading.Event(), threading.Event()
    receipt = client.client.publish.return_value

    def pending():
        entered.set()
        assert release.wait(5)
        return True

    receipt.is_published.side_effect = pending
    with patch("pybambu.signing_refresh.apply_refresh") as apply:
        publisher = threading.Thread(
            target=lambda: client.publish({"print": {"command": "pause"}})
        )
        publisher.start()
        assert entered.wait(5)
        # The receipt observer owns the signing lock during is_published, so
        # release it before the refresh takes the lock and checks the counter.
        # A separate event holds the receipt loop until the check completes.
        release.set()
        publisher.join(5)
        assert not publisher.is_alive()
        assert client._signed_publications_active == 0
        client._signed_publications_active = 1
        assert client.refresh_signing_credentials({}, b"one", {}) == "busy"
        apply.assert_not_called()
        client._signed_publications_active = 0


def test_noop_refresh_does_not_reprovision_or_publish(tmp_path):
    from unittest.mock import patch

    client = client_for(signing_path=str(tmp_path))
    old = client.command_signer
    with patch("pybambu.signing_refresh.apply_refresh", return_value="unchanged"):
        assert client.refresh_signing_credentials({}, b"one", {}) == "unchanged"
    assert client.command_signer is old
    client.client.publish.assert_not_called()


def test_changed_refresh_reprovisions_once_without_replaying_print(tmp_path):
    from unittest.mock import patch

    client = client_for(signing_path=str(tmp_path))
    new_signer = MagicMock()
    new_signer.configured = True
    new_signer.ready = False
    new_signer.build_provision_message.return_value = {
        "security": {"command": "app_cert_install"}
    }
    with (
        patch("pybambu.signing_refresh.apply_refresh", return_value="updated"),
        patch("pybambu.bambu_client.CommandSigner", return_value=new_signer),
    ):
        assert client.refresh_signing_credentials({}, b"one", {}) == "updated"
    assert client.command_signer is new_signer
    assert client.client.publish.call_count == 1
    assert json.loads(client.client.publish.call_args.args[1]) == {
        "security": {"command": "app_cert_install"}
    }


def test_uncertain_refresh_commit_blocks_signer(tmp_path):
    from unittest.mock import patch

    from pybambu.signing_refresh import RefreshError

    client = client_for(signing_path=str(tmp_path))
    with patch(
        "pybambu.signing_refresh.apply_refresh",
        side_effect=RefreshError("commit_uncertain"),
    ):
        with pytest.raises(RefreshError, match="commit_uncertain"):
            client.refresh_signing_credentials({}, b"one", {})
    client.command_signer.disable.assert_called_once()
    assert client._signer_credentials_rejected
    client.client.publish.assert_not_called()


def test_disable_waits_for_inflight_publish_then_blocks_later_signing():
    client = client_for()
    entered, release = threading.Event(), threading.Event()

    def sign(_):
        entered.set()
        assert release.wait(5)
        return "{}"

    client.command_signer.sign_print_command.side_effect = sign
    publishing = threading.Thread(
        target=lambda: client.publish({"print": {"command": "pause"}})
    )
    publishing.start()
    assert entered.wait(5)
    disabling = threading.Thread(target=client.disable_signing)
    disabling.start()
    release.set()
    publishing.join(5)
    disabling.join(5)
    assert not publishing.is_alive() and not disabling.is_alive()
    assert not client.publish({"print": {"command": "stop"}})
    assert client.command_signer.sign_print_command.call_count == 1


def test_disconnect_invalidates_before_shutdown_and_no_replay():
    client = client_for()
    client.client.disconnect.side_effect = lambda: (
        client.command_signer.reset_session.assert_called()
    )
    mqtt = client.client
    client.disconnect()
    assert client.command_signer.reset_session.call_count == 1
    mqtt.publish.assert_not_called()


def test_real_signer_encrypts_gcode_and_project_url_through_transport(tmp_path):
    import base64

    from cryptography.hazmat.primitives.asymmetric import padding
    from test_signing import _make_ready, _test_signer, _write_credentials

    _write_credentials(tmp_path)
    signer = _test_signer(tmp_path)
    key, _ = _make_ready(signer)
    client = client_for()
    client.command_signer = signer
    for command, field, secret in [
        ("gcode_line", "param", "G28\n"),
        ("project_file", "url", "https://example.invalid/job"),
    ]:
        assert client.publish({"print": {"command": command, field: secret}})
        envelope = json.loads(client.client.publish.call_args.args[1])
        assert field not in envelope["print"]
        cipher = base64.b64decode(envelope["print"][field + "_enc"])
        assert key.decrypt(cipher, padding.PKCS1v15()) == secret.encode()


def test_disconnect_serializes_against_inflight_publish():
    client = client_for()
    entered, release = threading.Event(), threading.Event()

    def sign(_):
        entered.set()
        assert release.wait(5)
        return "{}"

    client.command_signer.sign_print_command.side_effect = sign
    publishing = threading.Thread(
        target=lambda: client.publish({"print": {"command": "pause"}})
    )
    publishing.start()
    assert entered.wait(5)
    shutting_down = threading.Thread(target=client.disconnect)
    shutting_down.start()
    release.set()
    publishing.join(5)
    shutting_down.join(5)
    assert not publishing.is_alive() and not shutting_down.is_alive()
    assert not client.publish({"print": {"command": "stop"}})
    assert client.command_signer.sign_print_command.call_count == 1


def test_untrusted_security_report_notifies_immediately_without_replay(
    tmp_path, caplog
):
    from types import SimpleNamespace

    from test_signing import _test_signer, _write_credentials

    _write_credentials(tmp_path)
    signer = _test_signer(tmp_path)
    sequence = signer.build_provision_message()["security"]["sequence_id"]
    client = client_for()
    client.command_signer = signer
    client._callback = MagicMock()
    client._loaded_slicer_settings = True
    client._on_device_confirmed = MagicMock()
    client._last_signer_provision_attempt = 123.0
    secret = "private-invalid-cert-fragment"
    report = {
        "security": {
            "command": "app_cert_install",
            "sequence_id": sequence,
            "result": "SUCCESS",
            "printer_cert": secret,
        }
    }
    client.on_message(None, None, SimpleNamespace(payload=json.dumps(report).encode()))
    events = [call.args[0] for call in client._callback.call_args_list]
    assert events.count("event_printer_signer_unavailable") == 1
    assert signer.status()["reason"] == "device_trust_failed"
    assert not signer.ready
    assert client._last_signer_provision_attempt == 123.0
    client.client.publish.assert_not_called()
    assert secret not in caplog.text


def test_shutdown_status_fails_closed_even_if_signer_reports_ready():
    client = client_for()
    client.disconnect()
    assert not client.signed_controls_configured
    assert not client.signed_controls_ready
    assert not client.signed_fans_configured
    assert not client.signed_fans_ready
    status = client.signing_status()
    assert status["reason"] == "disabled"
    assert not status["configured"] and not status["ready"]


@pytest.mark.parametrize("firmware", ["false", "missing"])
def test_expanded_consent_forces_authorization_without_firmware_flag(firmware):
    client = client_for()
    if firmware == "false":
        client.get_device().print_fun._encryption_enabled = False
    else:
        client.get_device().print_fun = None
    assert client.signed_controls_enabled
    assert client.command_authorization_required
    assert client.publish({"print": {"command": "pause"}})
    client.command_signer.sign_print_command.assert_called_once()
    assert client.client.publish.call_args.args[1] == '{"signed":true}'
    client.command_signer.sign_print_command.side_effect = CommandSigningError(
        "unavailable"
    )
    assert not client.publish({"print": {"command": "stop"}})
    assert client.client.publish.call_count == 1


def test_disabled_or_shut_down_expanded_client_cannot_fall_back_to_plaintext():
    for action in ("disable_signing", "disconnect"):
        client = client_for()
        client.get_device().print_fun._encryption_enabled = False
        mqtt = client.client
        getattr(client, action)()
        assert not client.signed_controls_enabled
        assert client.command_authorization_required
        assert not client.publish({"print": {"command": "pause"}})
        mqtt.publish.assert_not_called()


def test_unopted_unsecured_printer_retains_unsigned_behavior():
    client = client_for(enable_signed_controls=False)
    client.get_device().print_fun._encryption_enabled = False
    assert not client.signed_controls_enabled
    assert not client.command_authorization_required
    message = {"print": {"command": "pause"}}
    assert client.publish(message)
    assert json.loads(client.client.publish.call_args.args[1]) == message
    client.command_signer.sign_print_command.assert_not_called()


def test_issuance_and_manual_import_block_while_publication_settles(tmp_path):
    from unittest.mock import patch

    from pybambu.signing_store import CredentialImportError

    client = client_for(signing_path=str(tmp_path))
    client._signed_publications_active = 1
    with (
        patch("pybambu.signing_store.commit_credentials") as commit,
        patch("pybambu.signing_store.import_credentials") as importer,
    ):
        assert (
            client.provision_signing_credentials(tmp_path, {}, {}, b"generation")
            == "busy"
        )
        with pytest.raises(CredentialImportError, match="signing_publication_busy"):
            client.import_signing_credentials(tmp_path / "archive", tmp_path)
        commit.assert_not_called()
        importer.assert_not_called()


def test_issuance_commit_uncertainty_disables_active_signer(tmp_path):
    from unittest.mock import patch

    from pybambu.signing_store import CredentialImportError

    client = client_for(signing_path=str(tmp_path))
    with patch(
        "pybambu.signing_store.commit_credentials",
        side_effect=CredentialImportError("signing_commit_uncertain"),
    ):
        with pytest.raises(CredentialImportError, match="signing_commit_uncertain"):
            client.provision_signing_credentials(tmp_path, {}, {}, b"generation")
    client.command_signer.disable.assert_called_once()
    assert client._signer_credentials_rejected
