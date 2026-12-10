# SPDX-License-Identifier: MIT
"""Offline signing contract tests using generated, independent credentials."""

import base64
import copy
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from pybambu import commands
from pybambu.signing import CommandSigningError
from pybambu.signing_policy import SIGNED_CONTROL_MODELS, signing_scope
from test_signing import _device_certificate, _test_signer, _write_credentials


@pytest.fixture
def ready(tmp_path):
    app = _write_credentials(tmp_path)
    signer = _test_signer(tmp_path)
    printer = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    provision = signer.build_provision_message()["security"]
    assert signer.handle_security_report(
        {
            "command": "app_cert_install",
            "sequence_id": provision["sequence_id"],
            "result": "SUCCESS",
            "printer_cert": _device_certificate(printer)
            .public_bytes(serialization.Encoding.PEM)
            .decode(),
        }
    )
    return signer, app, printer


def decrypt_blocks(key, value):
    encrypted = base64.b64decode(value)
    size = key.key_size // 8
    return b"".join(
        key.decrypt(encrypted[i : i + size], padding.PKCS1v15())
        for i in range(0, len(encrypted), size)
    ).decode("utf-8")


def verify(app, result):
    message = json.loads(result)
    signed = (
        '{"print":'
        + json.dumps(
            message["print"], separators=(",", ":"), sort_keys=True, ensure_ascii=False
        )
        + "}"
    ).encode("utf-8")
    assert message["header"]["payload_len"] == len(signed)
    app.public_key().verify(
        base64.b64decode(message["header"]["sign_string"]),
        signed,
        padding.PKCS1v15(),
        hashes.SHA256(),
    )
    return message["print"]


@pytest.mark.parametrize(
    "name,field", [("gcode_line", "param"), ("project_file", "url")]
)
def test_multiblock_utf8_encrypt_and_exact_signature(ready, name, field):
    signer, app, printer = ready
    text = "abé打印🔧" * 100
    message = {
        "print": {
            "command": name,
            "sequence_id": "placeholder",
            field: text,
            "note": "é",
            "nested": [1, {"text": "打印"}],
        }
    }
    original = copy.deepcopy(message)
    signed = verify(app, signer.sign_print_command(message))
    assert message == original
    assert field not in signed
    assert decrypt_blocks(printer, signed[field + "_enc"]) == text
    assert signed["sequence_id"] != "placeholder"
    assert signed["nested"] == original["print"]["nested"]


TEMPLATES = [
    commands.SPEED_PROFILE_TEMPLATE,
    commands.PAUSE,
    commands.RESUME,
    commands.STOP,
    commands.SEND_GCODE_TEMPLATE,
    commands.PRINT_PROJECT_FILE_TEMPLATE,
    commands.SKIP_OBJECTS_TEMPLATE,
    commands.RETRY_LOAD_FILAMENT_TEMPLATE,
    commands.SWITCH_AMS_TEMPLATE,
    commands.AMS_FILAMENT_SETTING_TEMPLATE,
    commands.AMS_READ_RFID_TEMPLATE,
    commands.AMS_FILAMENT_DRYING_TEMPLATE,
    commands.PROMPT_SOUND_ENABLE,
    commands.BUZZER_SET_SILENT,
    commands.AIRDUCT_SET_MODE_TEMPLATE,
]


@pytest.mark.parametrize("message", TEMPLATES, ids=lambda m: m["print"]["command"])
def test_all_existing_command_shapes_preserved(ready, message):
    signer, app, printer = ready
    template = copy.deepcopy(message)
    signed = verify(app, signer.sign_print_command(message))
    assert message == template
    expected = copy.deepcopy(template["print"])
    expected["sequence_id"] = signed["sequence_id"]
    field = {"gcode_line": "param", "project_file": "url"}.get(expected["command"])
    if field:
        assert decrypt_blocks(printer, signed.pop(field + "_enc")) == expected.pop(
            field
        )
    assert signed == expected


@pytest.mark.parametrize(
    "message",
    [
        None,
        [],
        {},
        {"print": []},
        {"print": {"command": "pause"}, "system": {}},
        {"header": {}, "print": {"command": "pause"}},
        {"print": {"command": "unknown"}},
        {"print": {"command": []}},
        {"print": {"command": "gcode_line"}},
        {"print": {"command": "project_file", "url": 3}},
        {"print": {"command": "pause", "param_enc": "already"}},
        {"print": {"command": "pause", "nested": {"url_enc": "already"}}},
        {"print": {"command": "pause", "header": {}}},
        {"print": {"command": "pause", "value": float("nan")}},
        {"print": {"command": "pause", "value": float("inf")}},
        {"print": {"command": "pause", "value": "x" * (1024 * 1024)}},
        {"print": {"command": "gcode_line", "param": "x" * 800000}},
        {"print": {"command": "pause", "value": "\ud800"}},
        {"print": {"command": "pause", "value": {1: "bad"}}},
        {"print": {"command": "pause", "value": (1, 2)}},
    ],
)
def test_invalid_messages_fail_before_sequence_reservation(ready, message):
    signer, _, _ = ready
    before = (signer._credentials_dir / "sequence.json").read_bytes()
    with pytest.raises(CommandSigningError):
        signer.sign_print_command(message)
    assert (signer._credentials_dir / "sequence.json").read_bytes() == before


def test_concurrent_sequences_are_unique_and_durable(ready):
    signer, app, printer = ready
    second = _test_signer(signer._credentials_dir)
    provision = second.build_provision_message()["security"]
    assert second.handle_security_report(
        {
            "command": "app_cert_install",
            "sequence_id": provision["sequence_id"],
            "result": "SUCCESS",
            "printer_cert": _device_certificate(printer)
            .public_bytes(serialization.Encoding.PEM)
            .decode(),
        }
    )
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(
            pool.map(
                lambda i: (signer if i % 2 else second).sign_print_command(
                    {"print": {"command": "pause"}}
                ),
                range(40),
            )
        )
    ids = [int(verify(app, text)["sequence_id"]) for text in results]
    assert len(set(ids)) == 40
    assert (
        json.loads((signer._credentials_dir / "sequence.json").read_text())["next"]
        == max(ids) + 1
    )


def test_policy_requires_explicit_scope_and_respects_legacy():
    assert SIGNED_CONTROL_MODELS == frozenset({"X1C", "X2D", "A1"})
    assert (
        signing_scope({"device_type": "x2d", "enable_signed_controls": True})
        == "controls"
    )
    assert (
        signing_scope({"device_type": "X1C", "enable_signed_controls": True})
        == "controls"
    )
    assert (
        signing_scope(
            {"device_type": "X2D", "enable_signed_controls": True, "local_mqtt": True}
        )
        == "controls"
    )
    assert (
        signing_scope({"device_type": "A1", "enable_signed_controls": True})
        == "controls"
    )
    assert (
        signing_scope(
            {"device_type": "A1", "enable_signed_controls": True, "local_mqtt": True}
        )
        == "controls"
    )
    assert (
        signing_scope({"device_type": "A1MINI", "enable_signed_controls": True})
        == "disabled"
    )
    assert (
        signing_scope({"device_type": "A1", "enable_signed_fans": True}) == "disabled"
    )
    assert (
        signing_scope({"device_type": "H2D", "enable_signed_controls": True})
        == "disabled"
    )
    assert (
        signing_scope(
            {"device_type": "X1C", "enable_signed_fans": True, "local_mqtt": True}
        )
        == "fans"
    )
    assert (
        signing_scope({"device_type": "X2D", "enable_signed_fans": True}) == "disabled"
    )
    assert (
        signing_scope({"device_type": "X1C", "signing_path": "/tmp/test"}) == "disabled"
    )
    assert (
        signing_scope({"device_type": "X1C", "enable_signed_controls": 1}) == "disabled"
    )


def test_device_expiry_does_not_expire_app_or_block_rotation(ready, monkeypatch):
    from datetime import datetime, timedelta

    import pybambu.signing as signing
    from cryptography import x509
    from cryptography.x509.oid import NameOID
    from test_signing import DEVICE_CA_KEY, DEVICE_CA_NAME

    signer, _, printer = ready
    now = datetime.now(UTC)
    short = (
        x509.CertificateBuilder()
        .subject_name(
            x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "TEST-SERIAL")])
        )
        .issuer_name(DEVICE_CA_NAME)
        .public_key(printer.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(hours=1))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(DEVICE_CA_KEY, hashes.SHA256())
    )
    provision = signer.build_provision_message()["security"]
    assert signer.handle_security_report(
        {
            "command": "app_cert_install",
            "result": "SUCCESS",
            "sequence_id": provision["sequence_id"],
            "printer_cert": short.public_bytes(serialization.Encoding.PEM).decode(),
        }
    )
    app_expiry = signer._valid_until
    assert signer.ready and signer._device_valid_until < app_expiry

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return now + timedelta(hours=2)

    monkeypatch.setattr(signing, "datetime", Later)
    assert signer.configured and not signer.ready
    signer.reset_session()
    assert signer.configured and signer._valid_until == app_expiry
    assert signer.status()["valid_until"] == app_expiry.isoformat()
    provision = signer.build_provision_message()["security"]
    assert signer.handle_security_report(
        {
            "command": "app_cert_install",
            "result": "SUCCESS",
            "sequence_id": provision["sequence_id"],
            "printer_cert": _device_certificate(printer)
            .public_bytes(serialization.Encoding.PEM)
            .decode(),
        }
    )
    assert signer.ready and signer._valid_until == app_expiry
