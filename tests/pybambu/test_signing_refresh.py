# SPDX-License-Identifier: MIT
"""Signing refresh uses generated certificates and never accesses a printer."""

import os
import stat
import zipfile
from datetime import UTC, datetime, timedelta

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from pybambu.signing import CommandSigner, CommandSigningError
from pybambu.signing_refresh import (
    RefreshError,
    apply_refresh,
    read_generation,
    status_url,
)
from pybambu.signing_store import (
    BUNDLE_FILE,
    PEM_FILES,
    CredentialImportError,
    import_credentials,
)
from test_signing import _write_credentials


@pytest.fixture
def context(tmp_path):
    source = tmp_path / "source"
    key = _write_credentials(source)
    archive = tmp_path / "bundle.zip"
    with zipfile.ZipFile(archive, "w") as output:
        for name in PEM_FILES:
            output.write(source / name, name)
    target = tmp_path / "managed" / "printer"
    trust = (source / "slicer_cert.pem").read_bytes()
    import_credentials(archive, target, trust_roots=trust)
    return source, target, key, archive, trust


def renewed(context, *, revoked=False, stale=False):
    source, _, key, _, _ = context
    cert = x509.load_pem_x509_certificate((source / "slicer_cert.pem").read_bytes())
    now = datetime.now(UTC)
    builder = (
        x509.CertificateRevocationListBuilder()
        .issuer_name(cert.issuer)
        .last_update(now - timedelta(days=1))
        .next_update(now + timedelta(days=-1 if stale else 25))
    )
    if revoked:
        builder = builder.add_revoked_certificate(
            x509.RevokedCertificateBuilder()
            .serial_number(cert.serial_number)
            .revocation_date(now - timedelta(hours=1))
            .build()
        )
    crl = (
        builder.sign(key, hashes.SHA256())
        .public_bytes(serialization.Encoding.PEM)
        .decode()
    )
    return {"cert": (source / "slicer_cert.pem").read_text(), "crl": crl}


def test_refresh_replaces_only_crl_and_preserves_sequence(context):
    source, target, _, _, trust = context
    signer = CommandSigner(target, trust_roots=trust)
    signer.build_provision_message()
    sequence = (target / "sequence.json").read_bytes()
    old, generation = read_generation(target)
    assert status_url(old, trust_roots=trust).endswith("/test-app/status")
    assert (
        apply_refresh(target, old, generation, renewed(context), trust_roots=trust)
        == "updated"
    )
    current, _ = read_generation(target)
    assert current["slicer_key.pem"] == old["slicer_key.pem"]
    assert current["slicer_cert.pem"] == old["slicer_cert.pem"]
    assert current["slicer_crl.pem"] != old["slicer_crl.pem"]
    assert (target / "sequence.json").read_bytes() == sequence
    assert stat.S_IMODE((target / ".credential-commit.lock").stat().st_mode) == 0o600
    assert CommandSigner(target, trust_roots=trust).configured


def test_unchanged_and_invalid_refresh_preserve_generation(context):
    _, target, _, _, trust = context
    old, generation = read_generation(target)
    before = (target / BUNDLE_FILE).read_bytes()
    assert (
        apply_refresh(
            target,
            old,
            generation,
            {"cert": old["slicer_cert.pem"], "crl": old["slicer_crl.pem"]},
            trust_roots=trust,
        )
        == "unchanged"
    )
    for response in (
        renewed(context, stale=True),
        {"cert": "garbage", "crl": "garbage"},
    ):
        with pytest.raises(RefreshError):
            apply_refresh(target, old, generation, response, trust_roots=trust)
    assert (target / BUNDLE_FILE).read_bytes() == before


def test_untrusted_crl_and_different_key_are_rejected(context, tmp_path):
    source, target, _, _, trust = context
    old, generation = read_generation(target)
    before = (target / BUNDLE_FILE).read_bytes()
    other = tmp_path / "other"
    other_key = _write_credentials(other)
    response = renewed(context)
    response["cert"] = (other / "slicer_cert.pem").read_text()
    with pytest.raises(RefreshError, match="identity_or_expiry_mismatch"):
        apply_refresh(target, old, generation, response, trust_roots=trust)
    cert = x509.load_pem_x509_certificate((source / "slicer_cert.pem").read_bytes())
    now = datetime.now(UTC)
    wrong_crl = (
        x509.CertificateRevocationListBuilder()
        .issuer_name(cert.issuer)
        .last_update(now - timedelta(days=1))
        .next_update(now + timedelta(days=25))
        .sign(other_key, hashes.SHA256())
        .public_bytes(serialization.Encoding.PEM)
        .decode()
    )
    with pytest.raises(RefreshError, match="credentials_rejected"):
        apply_refresh(
            target,
            old,
            generation,
            {"cert": old["slicer_cert.pem"], "crl": wrong_crl},
            trust_roots=trust,
        )
    assert (target / BUNDLE_FILE).read_bytes() == before


def test_lookup_does_not_require_fresh_old_crl(tmp_path):
    source = tmp_path / "stale"
    _write_credentials(source, expired=True)
    files, _ = read_generation(source)
    trust = (source / "slicer_cert.pem").read_bytes()
    assert status_url(files, trust_roots=trust).endswith("/test-app/status")


def test_new_certificate_for_same_key_and_chain_is_accepted(tmp_path):
    from cryptography.hazmat.primitives.asymmetric import rsa
    from test_application_trust import cert, load_chain_credentials, make_crl

    keys = [
        rsa.generate_private_key(public_exponent=65537, key_size=2048) for _ in range(3)
    ]
    root = cert(keys[0], "root", keys[0], "root", ca=True, path_length=1)
    intermediate = cert(
        keys[1], "intermediate", keys[0], "root", ca=True, path_length=0
    )
    leaf = cert(keys[2], "app", keys[1], "intermediate")
    source = tmp_path / "chain"
    source.mkdir(mode=0o700)
    load_chain_credentials(
        source,
        [leaf, intermediate, root],
        keys,
        [make_crl(intermediate, keys[1]), make_crl(root, keys[0])],
    )
    files, generation = read_generation(source)
    renewed_leaf = cert(keys[2], "app", keys[1], "intermediate")
    now = datetime.now(UTC)
    new_crls = []
    for issuer, key in ((intermediate, keys[1]), (root, keys[0])):
        new_crls.append(
            x509.CertificateRevocationListBuilder()
            .issuer_name(issuer.subject)
            .last_update(now)
            .next_update(now + timedelta(days=2))
            .sign(key, hashes.SHA256())
        )
    response = {
        "cert": b"".join(
            item.public_bytes(serialization.Encoding.PEM)
            for item in (renewed_leaf, intermediate)
        ).decode(),
        "crl": b"".join(
            item.public_bytes(serialization.Encoding.PEM) for item in new_crls
        ).decode(),
    }
    trust = root.public_bytes(serialization.Encoding.PEM)
    assert (
        apply_refresh(source, files, generation, response, trust_roots=trust)
        == "updated"
    )
    assert CommandSigner(source, trust_roots=trust).configured


def test_manual_import_wins_concurrent_refresh(context):
    _, target, _, archive, trust = context
    old, generation = read_generation(target)
    snapshot = target / BUNDLE_FILE
    import_credentials(archive, target, trust_roots=trust)
    before = snapshot.read_bytes()
    with pytest.raises(RefreshError, match="generation_changed"):
        apply_refresh(target, old, generation, renewed(context), trust_roots=trust)
    assert snapshot.read_bytes() == before


def test_revoked_credential_cannot_be_restored_by_old_import(context, tmp_path):
    _, target, _, archive, trust = context
    old, generation = read_generation(target)
    assert (
        apply_refresh(
            target, old, generation, renewed(context, revoked=True), trust_roots=trust
        )
        == "revoked"
    )
    with pytest.raises(CommandSigningError):
        CommandSigner(target, trust_roots=trust)
    with pytest.raises(CredentialImportError, match="signing_credentials_rejected"):
        import_credentials(archive, target, trust_roots=trust)
    with pytest.raises(CommandSigningError):
        CommandSigner(target, trust_roots=trust)
    replacement = tmp_path / "replacement"
    _write_credentials(replacement)
    with zipfile.ZipFile(archive, "w") as output:
        for name in PEM_FILES:
            output.write(replacement / name, name)
    new_trust = (replacement / "slicer_cert.pem").read_bytes()
    import_credentials(archive, target, trust_roots=new_trust)
    assert CommandSigner(target, trust_roots=new_trust).configured


def test_legacy_files_are_read_with_private_permissions(context):
    source, _, _, _, trust = context
    files, generation = read_generation(source)
    assert status_url(files, trust_roots=trust).endswith("/test-app/status")
    assert (
        apply_refresh(source, files, generation, renewed(context), trust_roots=trust)
        == "updated"
    )
    assert stat.S_IMODE((source / ".credential-commit.lock").stat().st_mode) == 0o600
    assert os.stat(source / BUNDLE_FILE).st_mode & 0o077 == 0
