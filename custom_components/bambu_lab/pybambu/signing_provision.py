# SPDX-License-Identifier: MIT
"""Explicit operator-provided Android application bootstrap interoperability.

No bootstrap value is distributed here. All network I/O is owned by the caller.
"""

from __future__ import annotations

import base64
import binascii
import os
from datetime import UTC, datetime
from urllib.parse import quote

from cryptography import x509
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .signing_store import MAX_PEM

HOSTS = {
    "China": "https://api.lunkuocorp.cn",
    "AsiaPacific": "https://api.bambulab.com",
    "Europe": "https://api.bambulab.com",
    "NorthAmerica": "https://api.bambulab.com",
    "Other": "https://api.bambulab.com",
}
WRAPPING_CERT_SHA256 = (
    "2a5e9b8fd6a3b3642b5d9f4d1fd1cd354d0d5cb2caa76e66ed76f2bb97a6d5bb"
)


class ProvisionError(ValueError):
    """Sanitized provisioning failure; never includes request or key material."""


def prepare_request(
    bootstrap: bytes,
    wrapping_cert: bytes,
    *,
    region="Other",
    expected_fingerprint=WRAPPING_CERT_SHA256,
):
    """Return fixed-host URL and in-memory response decryption key."""
    try:
        if region not in HOSTS:
            raise ValueError
        if not isinstance(bootstrap, bytes) or not 1 <= len(bootstrap) <= 256:
            raise ValueError
        if any(c < 33 or c > 126 for c in bootstrap):
            raise ValueError
        if not isinstance(wrapping_cert, bytes) or len(wrapping_cert) > MAX_PEM:
            raise ValueError
        cert = x509.load_pem_x509_certificate(wrapping_cert)
        if cert.fingerprint(hashes.SHA256()).hex() != expected_fingerprint:
            raise ValueError
        now = datetime.now(UTC)
        if not cert.not_valid_before_utc <= now < cert.not_valid_after_utc:
            raise ValueError
        public = cert.public_key()
        if not isinstance(public, rsa.RSAPublicKey) or public.key_size != 2048:
            raise ValueError
        key, iv = os.urandom(32), os.urandom(12)
        encrypted = base64.urlsafe_b64encode(
            iv + AESGCM(key).encrypt(iv, b"GLOF3813734089-" + bootstrap, None)
        ).decode("ascii")
        wrapped = base64.urlsafe_b64encode(
            public.encrypt(key, padding.PKCS1v15())
        ).decode("ascii")
        url = f"{HOSTS[region]}/v1/iot-service/api/user/applications/{quote(encrypted, safe='')}/cert?aes256={quote(wrapped, safe='')}"
        return url, key
    except ValueError, TypeError, AttributeError:
        raise ProvisionError("invalid_bootstrap") from None


def decode_response(payload: dict, key: bytes) -> dict[str, str]:
    """Decode issuance response for subsequent full pinned bundle validation."""
    try:
        if (
            not isinstance(payload, dict)
            or type(payload.get("code")) is not int
            or payload["code"] != 0
        ):
            raise ValueError
        cert, crl, encoded = payload["cert"], payload["crl"], payload["key"]
        if isinstance(crl, list) and all(isinstance(item, str) for item in crl):
            crl = "\n".join(crl)
        if any(
            not isinstance(item, str) or not item or len(item) > MAX_PEM
            for item in (cert, crl, encoded)
        ):
            raise ValueError
        blob = base64.b64decode(encoded, validate=True)
        if len(blob) <= 28:
            raise ValueError
        plain = AESGCM(key).decrypt(blob[:12], blob[12:], None)
        try:
            private = serialization.load_pem_private_key(plain, password=None)
        except ValueError:
            private = serialization.load_der_private_key(plain, password=None)
        if not isinstance(private, rsa.RSAPrivateKey) or private.key_size != 2048:
            raise ValueError
        normalized = private.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode("ascii")
        return {
            "slicer_key.pem": normalized,
            "slicer_cert.pem": cert,
            "slicer_crl.pem": crl,
        }
    except ValueError, KeyError, TypeError, InvalidTag, binascii.Error:
        raise ProvisionError("invalid_response") from None


# Recognize one independently reviewed package; no app bootstrap is shipped.
REVIEWED_APK_SHA256 = "88548d4d993741e95727d1675e8d997bb92586f732f1ef72ada0281921f76506"
REVIEWED_BOOTSTRAP_SHA256 = (
    "0711bdbef23b3f59dcb8eb3d6b04d0e0cb9d22425c4015b6c0a726eae1359ae3"
)
MAX_APK = 300 * 1024 * 1024
MAX_DEX_TOTAL = 200 * 1024 * 1024


def extract_reviewed_apk(path):
    """Extract only the two identified values from the exact reviewed APK.

    DEX strings are scanned in memory and never logged or written individually.
    """
    import hashlib
    import re
    import stat
    import struct
    import zipfile

    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError
            digest = hashlib.sha256()
            size = 0
            while chunk := stream.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_APK:
                    raise ValueError
                digest.update(chunk)
            if digest.hexdigest() != REVIEWED_APK_SHA256:
                raise ProvisionError("unrecognized_app_package")
            stream.seek(0)
            with zipfile.ZipFile(stream) as apk:
                entries = [
                    entry
                    for entry in apk.infolist()
                    if re.fullmatch(
                        r"classes(?:[2-9]|[1-9][0-9]+)?\.dex", entry.filename
                    )
                ]
                if not entries or sum(e.file_size for e in entries) > MAX_DEX_TOTAL:
                    raise ValueError
                bootstrap, wrapping = set(), set()
                for entry in entries:
                    dex = apk.read(entry)
                    if len(dex) < 112 or dex[:4] != b"dex\n":
                        raise ValueError
                    count, offset = struct.unpack_from("<II", dex, 56)
                    if count > 2_000_000 or offset + count * 4 > len(dex):
                        raise ValueError
                    for (position,) in struct.iter_unpack(
                        "<I", dex[offset : offset + count * 4]
                    ):
                        if position >= len(dex):
                            raise ValueError
                        # DEX string_data begins with an unsigned LEB128 length.
                        for _ in range(5):
                            byte = dex[position]
                            position += 1
                            if not byte & 0x80:
                                break
                        else:
                            raise ValueError
                        end = dex.find(
                            b"\0", position, min(len(dex), position + MAX_PEM + 1)
                        )
                        if end < 0:
                            continue
                        value = dex[position:end]
                        if (
                            len(value) <= 256
                            and hashlib.sha256(value).hexdigest()
                            == REVIEWED_BOOTSTRAP_SHA256
                        ):
                            bootstrap.add(value)
                        if b"-----BEGIN CERTIFICATE-----" in value:
                            try:
                                cert = x509.load_pem_x509_certificate(value)
                                if (
                                    cert.fingerprint(hashes.SHA256()).hex()
                                    == WRAPPING_CERT_SHA256
                                ):
                                    wrapping.add(value)
                            except ValueError:
                                pass
                if len(bootstrap) != 1 or len(wrapping) != 1:
                    raise ValueError
                return bootstrap.pop(), wrapping.pop()
    except ProvisionError:
        raise
    except OSError, ValueError, IndexError, struct.error, zipfile.BadZipFile:
        raise ProvisionError("invalid_app_package") from None


def encode_bootstrap(bootstrap: bytes, wrapping_cert: bytes) -> dict[str, str]:
    """Encode private renewal material inside the same protected generation."""
    # Also checks pin and usable material before persisting it.
    prepare_request(bootstrap, wrapping_cert)
    return {
        "version": 1,
        "app_key": base64.b64encode(bootstrap).decode("ascii"),
        "wrapping_cert": wrapping_cert.decode("ascii"),
    }


def read_bootstrap(directory):
    """Read renewal material from the authoritative private snapshot."""
    import json

    from .signing import CommandSigner
    from .signing_store import BUNDLE_FILE

    try:
        snapshot = directory / BUNDLE_FILE
        if not snapshot.exists() and not snapshot.is_symlink():
            return None
        data = json.loads(CommandSigner._read_private(snapshot))
        if "bootstrap" not in data:
            return None
        item = data["bootstrap"]
        if (
            not isinstance(item, dict)
            or set(item) != {"version", "app_key", "wrapping_cert"}
            or type(item["version"]) is not int
            or item["version"] != 1
        ):
            raise ValueError
        key = base64.b64decode(item["app_key"], validate=True)
        cert = item["wrapping_cert"].encode("ascii")
        return key, cert
    except OSError, ValueError, KeyError, TypeError, AttributeError, binascii.Error:
        raise ProvisionError("invalid_bootstrap_storage") from None


async def request_credentials(bootstrap: bytes, wrapping_cert: bytes, region="Other"):
    """Perform one bounded issuance request, with no redirects, cookies or retry."""
    import json

    import aiohttp

    url, key = prepare_request(bootstrap, wrapping_cert, region=region)
    try:
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=30),
            cookie_jar=aiohttp.DummyCookieJar(),
            trust_env=False,
        ) as session:
            async with session.get(url, allow_redirects=False) as response:
                if response.status != 200:
                    raise ProvisionError(f"http_{response.status}")
                raw = bytearray()
                async for chunk in response.content.iter_chunked(16384):
                    raw.extend(chunk)
                    if len(raw) > 1024 * 1024:
                        raise ProvisionError("response_too_large")

        def unique(pairs):
            result = {}
            for name, value in pairs:
                if name in result:
                    raise ProvisionError("invalid_response")
                result[name] = value
            return result

        return decode_response(json.loads(raw, object_pairs_hook=unique), key)
    except ProvisionError:
        raise
    except aiohttp.ClientError, TimeoutError, ValueError, TypeError:
        raise ProvisionError("request_failed") from None


def renewal_due(files: dict[str, str]) -> bool:
    """Renew within seven days of leaf or revocation expiry, including expired."""
    import re
    from datetime import timedelta

    try:
        leaf = x509.load_pem_x509_certificates(
            files["slicer_cert.pem"].encode("ascii")
        )[0]
        blocks = re.findall(
            r"-----BEGIN X509 CRL-----.*?-----END X509 CRL-----",
            files["slicer_crl.pem"],
            re.DOTALL,
        )
        crls = [x509.load_pem_x509_crl(item.encode("ascii")) for item in blocks]
        if not crls or any(item.next_update_utc is None for item in crls):
            raise ValueError
        cutoff = datetime.now(UTC) + timedelta(days=7)
        return leaf.not_valid_after_utc <= cutoff or any(
            item.next_update_utc <= cutoff for item in crls
        )
    except ValueError, TypeError, KeyError, IndexError:
        raise ProvisionError("invalid_existing_credentials") from None
