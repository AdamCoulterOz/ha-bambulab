# SPDX-License-Identifier: MIT
"""Application anchor pin and generated pinned-chain behavior; no vendor secrets."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pybambu.signing as signing
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from pybambu.bambu_client import BambuClient
from pybambu.signing import CommandSigner, CommandSigningError
from test_application_trust import cert, make_crl
from test_signing import _write_credentials

PIN = "0569df45e97c9e5b3ea1eaa0c73b0d1f65f33579f1542870ec5845a134747978"
RESOURCE = Path(signing.__file__).parent / "certs" / "bambu_app.cert"


def test_shipped_public_anchor_fingerprint_and_constraints():
    anchors = x509.load_pem_x509_certificates(RESOURCE.read_bytes())
    assert len(anchors) == 1
    anchor = anchors[0]
    assert anchor.fingerprint(hashes.SHA256()).hex() == PIN
    assert (
        anchor.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value
        == "GLOF3813734089.bambulab.com"
    )
    assert anchor.not_valid_before_utc.isoformat() == "2024-08-02T09:05:20+00:00"
    assert anchor.not_valid_after_utc.isoformat() == "2034-07-31T09:05:20+00:00"
    assert anchor.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
    assert anchor.extensions.get_extension_for_class(x509.KeyUsage).value.key_cert_sign
    signer = CommandSigner(None)
    assert signer._trust_roots is None
    assert signing._default_application_anchor() == anchors
    assert signer._device_trust_roots == x509.load_pem_x509_certificates(
        (RESOURCE.parent / "bambu.cert").read_bytes()
    )


def patch_anchor(monkeypatch, pem, fingerprint=None):
    original = Path.read_bytes
    monkeypatch.setattr(
        Path, "read_bytes", lambda path: pem if path == RESOURCE else original(path)
    )
    if fingerprint is not None:
        monkeypatch.setattr(signing, "_APPLICATION_CA_SHA256", fingerprint)


def test_default_anchor_refuses_substitution_and_extra_cert(monkeypatch):
    pem = RESOURCE.read_bytes()
    patch_anchor(monkeypatch, pem + pem)
    with pytest.raises(CommandSigningError, match="anchor"):
        signing._default_application_anchor()
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    wrong = cert(key, "other", key, "other", ca=True)
    patch_anchor(monkeypatch, wrong.public_bytes(serialization.Encoding.PEM))
    with pytest.raises(CommandSigningError, match="anchor"):
        signing._default_application_anchor()


@pytest.mark.parametrize(
    "ca,can_sign,expired",
    [(False, True, False), (True, False, False), (True, True, True)],
)
def test_pinned_anchor_constraints_rejected(monkeypatch, ca, can_sign, expired):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    anchor = cert(key, "pin", key, "pin", ca=ca, can_sign=can_sign, expired=expired)
    patch_anchor(
        monkeypatch,
        anchor.public_bytes(serialization.Encoding.PEM),
        anchor.fingerprint(hashes.SHA256()).hex(),
    )
    with pytest.raises(CommandSigningError, match="anchor"):
        signing._default_application_anchor()


@pytest.fixture
def generated_pin(tmp_path, monkeypatch):
    root_key, pin_key, leaf_key = [
        rsa.generate_private_key(public_exponent=65537, key_size=2048) for _ in range(3)
    ]
    root = cert(
        root_key, "uploaded-root", root_key, "uploaded-root", ca=True, path_length=1
    )
    pin = cert(pin_key, "pin", root_key, "uploaded-root", ca=True, path_length=0)
    leaf = cert(leaf_key, "application", pin_key, "pin")
    pem = pin.public_bytes(serialization.Encoding.PEM)
    patch_anchor(monkeypatch, pem, pin.fingerprint(hashes.SHA256()).hex())
    tmp_path.chmod(0o700)
    (tmp_path / "slicer_key.pem").write_bytes(
        leaf_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    full_chain = b"".join(
        c.public_bytes(serialization.Encoding.PEM) for c in (leaf, pin, root)
    )
    (tmp_path / "slicer_cert.pem").write_bytes(full_chain)
    for path in tmp_path.iterdir():
        path.chmod(0o600)
    return tmp_path, root_key, pin_key, leaf_key, root, pin, leaf, full_chain


def load_with_crl(generated_pin, crl):
    path, *_ = generated_pin
    crlpath = path / "slicer_crl.pem"
    crlpath.write_bytes(crl.public_bytes(serialization.Encoding.PEM))
    crlpath.chmod(0o600)
    return CommandSigner(path, expected_serial="TEST-SERIAL")


def test_pinned_intermediate_only_requires_leaf_issuer_crl_and_keeps_full_bundle(
    generated_pin,
):
    path, _, pin_key, _, _, pin, _, full_chain = generated_pin
    signer = load_with_crl(generated_pin, make_crl(pin, pin_key))
    assert signer.configured
    assert (
        signer.build_provision_message()["security"]["app_cert"].encode() == full_chain
    )


def test_pinned_chain_missing_crl_is_not_configured(generated_pin):
    path, *_ = generated_pin
    assert not CommandSigner(path).configured


def test_pinned_leaf_revoked_and_bad_crl_signature_fail(generated_pin):
    _, _, pin_key, _, _, pin, leaf, _ = generated_pin
    with pytest.raises(CommandSigningError, match="revoked"):
        load_with_crl(generated_pin, make_crl(pin, pin_key, revoke=leaf))
    rogue = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    with pytest.raises(CommandSigningError, match="CRL signature"):
        load_with_crl(generated_pin, make_crl(pin, rogue))


def test_pinned_stale_crl_fails(generated_pin):
    _, _, pin_key, _, _, pin, _, _ = generated_pin
    now = datetime.now(UTC)
    stale = (
        x509.CertificateRevocationListBuilder()
        .issuer_name(pin.subject)
        .last_update(now - timedelta(days=2))
        .next_update(now - timedelta(days=1))
        .sign(pin_key, hashes.SHA256())
    )
    with pytest.raises(CommandSigningError, match="fresh CRL"):
        load_with_crl(generated_pin, stale)


def test_same_dn_wrong_key_and_uploaded_root_cannot_add_trust(generated_pin):
    path, root_key, pin_key, leaf_key, root, pin, _, _ = generated_pin
    rogue_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    rogue = cert(rogue_key, "pin", root_key, "uploaded-root", ca=True)
    leaf = cert(leaf_key, "application", rogue_key, "pin")
    (path / "slicer_cert.pem").write_bytes(
        b"".join(
            c.public_bytes(serialization.Encoding.PEM) for c in (leaf, rogue, root)
        )
    )
    with pytest.raises(CommandSigningError, match="trusted issuer"):
        load_with_crl(generated_pin, make_crl(rogue, rogue_key))


def test_application_anchor_is_not_added_to_device_trust(generated_pin):
    _, _, pin_key, _, _, pin, _, _ = generated_pin
    signer = load_with_crl(generated_pin, make_crl(pin, pin_key))
    printer_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    fake_device = cert(printer_key, "TEST-SERIAL", pin_key, "pin")
    provision = signer.build_provision_message()["security"]
    with pytest.raises(CommandSigningError, match="printer certificate trust"):
        signer.handle_security_report(
            {
                "command": "app_cert_install",
                "result": "SUCCESS",
                "sequence_id": provision["sequence_id"],
                "printer_cert": fake_device.public_bytes(
                    serialization.Encoding.PEM
                ).decode(),
            }
        )
    assert not signer.ready
    assert signer._device_trust_roots == x509.load_pem_x509_certificates(
        (RESOURCE.parent / "bambu.cert").read_bytes()
    )


@pytest.mark.parametrize("problem", ["missing", "mismatched", "expired"])
def test_invalid_app_pin_blocks_signing_without_blocking_client(
    tmp_path, monkeypatch, problem
):
    _write_credentials(tmp_path)
    original = Path.read_bytes
    if problem == "missing":

        def read(path):
            if path == RESOURCE:
                raise FileNotFoundError("missing app trust anchor")
            return original(path)

        monkeypatch.setattr(Path, "read_bytes", read)
    else:
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        anchor = cert(
            key, "bad-pin", key, "bad-pin", ca=True, expired=problem == "expired"
        )
        patch_anchor(
            monkeypatch,
            anchor.public_bytes(serialization.Encoding.PEM),
            anchor.fingerprint(hashes.SHA256()).hex() if problem == "expired" else None,
        )

    disabled = CommandSigner(None)
    assert not disabled.configured and not disabled.ready
    unsigned = BambuClient({"host": "", "serial": "TEST-SERIAL"})
    assert not unsigned.command_signer.configured and not unsigned.command_signer.ready
    with pytest.raises(CommandSigningError, match="application trust anchor"):
        CommandSigner(tmp_path, expected_serial="TEST-SERIAL")
    enabled = BambuClient(
        {
            "host": "",
            "serial": "TEST-SERIAL",
            "device_type": "X1C",
            "enable_signed_fans": True,
            "signing_path": str(tmp_path),
        }
    )
    assert enabled._signer_credentials_rejected
    assert not enabled.command_signer.configured and not enabled.command_signer.ready
