# SPDX-License-Identifier: MIT
"""Generated, independently anchored application-chain negative tests."""

from datetime import UTC, datetime, timedelta

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from pybambu.signing import CommandSigner, CommandSigningError
from test_signing import _write_credentials


def cert(
    key,
    name,
    issuer_key,
    issuer_name,
    *,
    ca=False,
    path_length=None,
    can_sign=True,
    expired=False,
    crl_sign=None,
):
    now = datetime.now(UTC)
    return (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)]))
        .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, issuer_name)]))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=2))
        .not_valid_after(now + timedelta(days=-1 if expired else 10))
        .add_extension(
            x509.BasicConstraints(ca=ca, path_length=path_length), critical=True
        )
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=not ca,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=ca and can_sign,
                crl_sign=(ca and can_sign if crl_sign is None else crl_sign),
                encipher_only=None,
                decipher_only=None,
            ),
            critical=True,
        )
        .sign(issuer_key, hashes.SHA256())
    )


@pytest.fixture
def chain():
    keys = [
        rsa.generate_private_key(public_exponent=65537, key_size=2048) for _ in range(3)
    ]
    root = cert(keys[0], "root", keys[0], "root", ca=True, path_length=1)
    intermediate = cert(
        keys[1], "intermediate", keys[0], "root", ca=True, path_length=0
    )
    leaf = cert(keys[2], "app", keys[1], "intermediate")
    signer = CommandSigner(
        None, trust_roots=root.public_bytes(serialization.Encoding.PEM)
    )
    return signer, [leaf, intermediate, root], keys


def test_complete_path_reaches_independent_anchor(chain):
    signer, certificates, _ = chain
    # Root need not be supplied by the bundle. The independent anchor is used.
    assert signer._validate_app_chain(certificates[:2]) == certificates


def test_untrusted_supplied_root_is_not_an_anchor(chain):
    signer, certificates, keys = chain
    rogue_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    rogue = cert(rogue_key, "rogue", rogue_key, "rogue", ca=True)
    signer._trust_roots = [rogue]
    with pytest.raises(CommandSigningError):
        signer._validate_app_chain(certificates)


def test_incomplete_path_fails(chain):
    signer, certificates, _ = chain
    with pytest.raises(CommandSigningError):
        signer._validate_app_chain(certificates[:1])


@pytest.mark.parametrize(
    "ca,can_sign,expired",
    [(False, True, False), (True, False, False), (True, True, True)],
)
def test_issuer_constraints_and_dates_fail_closed(chain, ca, can_sign, expired):
    signer, certificates, keys = chain
    certificates[1] = cert(
        keys[1],
        "intermediate",
        keys[0],
        "root",
        ca=ca,
        can_sign=can_sign,
        expired=expired,
    )
    with pytest.raises(CommandSigningError):
        signer._validate_app_chain(certificates)


def test_root_path_length_enforced(chain):
    signer, certificates, keys = chain
    root = cert(keys[0], "root", keys[0], "root", ca=True, path_length=0)
    signer._trust_roots = [root]
    with pytest.raises(CommandSigningError):
        signer._validate_app_chain(certificates[:2])


def test_wrong_key_with_same_issuer_name_fails(chain):
    signer, certificates, keys = chain
    impostor_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    certificates[1] = cert(impostor_key, "intermediate", keys[0], "root", ca=True)
    with pytest.raises(CommandSigningError):
        signer._validate_app_chain(certificates)


def test_unrelated_bundle_certificate_is_not_a_crl_issuer(chain):
    signer, certificates, _ = chain
    rogue_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    rogue = cert(rogue_key, "intermediate", rogue_key, "intermediate", ca=True)
    verified = signer._validate_app_chain([certificates[0], rogue, *certificates[1:]])
    assert rogue not in verified
    assert verified == certificates


def test_generated_bundle_is_not_trusted_without_explicit_anchor(tmp_path):
    _write_credentials(tmp_path)
    with pytest.raises(CommandSigningError, match="trusted issuer"):
        CommandSigner(tmp_path)


def test_unhandled_critical_extension_is_refused(chain):
    signer, certificates, keys = chain
    now = datetime.now(UTC)
    root = (
        x509.CertificateBuilder()
        .subject_name(certificates[2].subject)
        .issuer_name(certificates[2].issuer)
        .public_key(keys[0].public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=1), critical=True)
        .add_extension(
            x509.UnrecognizedExtension(x509.ObjectIdentifier("1.2.3.4.5"), b"\x05\x00"),
            critical=True,
        )
        .sign(keys[0], hashes.SHA256())
    )
    signer._trust_roots = [root]
    with pytest.raises(CommandSigningError, match="unsupported critical"):
        signer._validate_app_chain(certificates[:2])


def make_crl(issuer, key, *, revoke=None, extension=None, critical=False):
    now = datetime.now(UTC)
    builder = (
        x509.CertificateRevocationListBuilder()
        .issuer_name(issuer.subject)
        .last_update(now - timedelta(hours=1))
        .next_update(now + timedelta(days=1))
    )
    if revoke is not None:
        builder = builder.add_revoked_certificate(
            x509.RevokedCertificateBuilder()
            .serial_number(revoke.serial_number)
            .revocation_date(now - timedelta(minutes=1))
            .build()
        )
    if extension is not None:
        builder = builder.add_extension(extension, critical=critical)
    return builder.sign(key, hashes.SHA256())


def load_chain_credentials(tmp_path, certificates, keys, crls):
    leaf, intermediate, root = certificates
    (tmp_path / "slicer_key.pem").write_bytes(
        keys[2].private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    (tmp_path / "slicer_cert.pem").write_bytes(
        b"".join(
            c.public_bytes(serialization.Encoding.PEM) for c in (leaf, intermediate)
        )
    )
    (tmp_path / "slicer_crl.pem").write_bytes(
        b"".join(c.public_bytes(serialization.Encoding.PEM) for c in crls)
    )
    for path in tmp_path.iterdir():
        path.chmod(0o600)
    tmp_path.chmod(0o700)
    return CommandSigner(
        tmp_path, trust_roots=root.public_bytes(serialization.Encoding.PEM)
    )


def test_all_issuer_crls_required_and_fully_covered_chain_accepted(tmp_path, chain):
    _, certificates, keys = chain
    leaf, intermediate, root = certificates
    root_crl = make_crl(root, keys[0])
    intermediate_crl = make_crl(intermediate, keys[1])
    with pytest.raises(CommandSigningError, match="coverage"):
        load_chain_credentials(tmp_path, certificates, keys, [root_crl])
    with pytest.raises(CommandSigningError, match="coverage"):
        load_chain_credentials(tmp_path, certificates, keys, [intermediate_crl])
    assert load_chain_credentials(
        tmp_path, certificates, keys, [root_crl, intermediate_crl]
    ).configured


@pytest.mark.parametrize("revoked_index", [0, 1])
def test_revoked_leaf_or_intermediate_fails(tmp_path, chain, revoked_index):
    _, certificates, keys = chain
    leaf, intermediate, root = certificates
    crls = [
        make_crl(root, keys[0], revoke=intermediate if revoked_index == 1 else None),
        make_crl(intermediate, keys[1], revoke=leaf if revoked_index == 0 else None),
    ]
    with pytest.raises(CommandSigningError, match="revoked"):
        load_chain_credentials(tmp_path, certificates, keys, crls)


def test_crl_signing_key_usage_is_required_when_present(tmp_path, chain):
    _, certificates, keys = chain
    certificates[1] = cert(
        keys[1], "intermediate", keys[0], "root", ca=True, crl_sign=False
    )
    leaf, intermediate, root = certificates
    with pytest.raises(CommandSigningError, match="issuer usage"):
        load_chain_credentials(
            tmp_path,
            certificates,
            keys,
            [make_crl(root, keys[0]), make_crl(intermediate, keys[1])],
        )


@pytest.mark.parametrize(
    "extension,critical",
    [
        (x509.DeltaCRLIndicator(1), True),
        (x509.DeltaCRLIndicator(1), False),
        (
            x509.IssuingDistributionPoint(
                full_name=None,
                relative_name=None,
                only_contains_user_certs=True,
                only_contains_ca_certs=False,
                only_some_reasons=None,
                indirect_crl=False,
                only_contains_attribute_certs=False,
            ),
            False,
        ),
        (
            x509.IssuingDistributionPoint(
                full_name=None,
                relative_name=None,
                only_contains_user_certs=False,
                only_contains_ca_certs=False,
                only_some_reasons=None,
                indirect_crl=True,
                only_contains_attribute_certs=False,
            ),
            True,
        ),
        (
            x509.UnrecognizedExtension(x509.ObjectIdentifier("1.2.3.4.5"), b"\x05\x00"),
            True,
        ),
    ],
)
def test_partial_or_unsupported_crls_rejected(tmp_path, chain, extension, critical):
    _, certificates, keys = chain
    _, intermediate, root = certificates
    with pytest.raises(CommandSigningError, match="unsupported CRL extension"):
        load_chain_credentials(
            tmp_path,
            certificates,
            keys,
            [
                make_crl(root, keys[0]),
                make_crl(intermediate, keys[1], extension=extension, critical=critical),
            ],
        )
