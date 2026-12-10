"""Offline tests for the operator-provided application bootstrap protocol."""

import base64
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.x509.oid import NameOID
from pybambu.signing_provision import (
    ProvisionError,
    decode_response,
    prepare_request,
)


def test_protocol_roundtrip():
    wrapping = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "fixture")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(wrapping.public_key())
        .serial_number(1)
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .sign(wrapping, hashes.SHA256())
    )
    pem = cert.public_bytes(serialization.Encoding.PEM)
    url, key = prepare_request(
        b"fixture-key",
        pem,
        expected_fingerprint=cert.fingerprint(hashes.SHA256()).hex(),
    )
    parsed = urlsplit(url)
    assert parsed.hostname == "api.bambulab.com"
    cn_url, _ = prepare_request(
        b"fixture-key",
        pem,
        region="China",
        expected_fingerprint=cert.fingerprint(hashes.SHA256()).hex(),
    )
    assert urlsplit(cn_url).hostname == "api.lunkuocorp.cn"
    with pytest.raises(ProvisionError):
        prepare_request(
            b"fixture-key",
            pem,
            region="invalid",
            expected_fingerprint=cert.fingerprint(hashes.SHA256()).hex(),
        )
    assert (
        wrapping.decrypt(
            base64.urlsafe_b64decode(parse_qs(parsed.query)["aes256"][0]),
            padding.PKCS1v15(),
        )
        == key
    )
    encrypted = base64.urlsafe_b64decode(unquote(parsed.path.split("/")[-2]))
    assert (
        AESGCM(key).decrypt(encrypted[:12], encrypted[12:], None)
        == b"GLOF3813734089-fixture-key"
    )
    issued = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    raw = issued.private_bytes(
        serialization.Encoding.DER,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    iv = b"a" * 12
    payload = {
        "code": 0,
        "cert": "certificate",
        "crl": ["crl"],
        "key": base64.b64encode(iv + AESGCM(key).encrypt(iv, raw, None)).decode(),
    }
    result = decode_response(payload, key)
    decoded = serialization.load_pem_private_key(
        result["slicer_key.pem"].encode(), None
    )
    assert decoded.public_key().public_numbers() == issued.public_key().public_numbers()
    assert result["slicer_crl.pem"] == "crl"
    with pytest.raises(ProvisionError, match="invalid_response"):
        decode_response(payload, bytes(32))
    with pytest.raises(ProvisionError, match="invalid_bootstrap"):
        prepare_request(b"fixture-key", pem)
