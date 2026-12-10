# SPDX-License-Identifier: MIT
"""Refresh public certificate material for an existing operator-owned key."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.x509.oid import NameOID

from .signing import CommandSigner, CommandSigningError
from .signing_store import BUNDLE_FILE, MAX_PEM, PEM_FILES, credential_commit_lock

MAX_RESPONSE = 1024 * 1024
STATUS_HOST = "https://api.bambulab.com"


class RefreshError(ValueError):
    """A bounded, secret-free refresh failure."""


def read_generation(directory: Path) -> tuple[dict[str, str], bytes]:
    """Read one authoritative generation; never substitute legacy files."""
    if (
        directory.is_symlink()
        or directory.stat().st_uid != os.geteuid()
        or directory.stat().st_mode & 0o077
    ):
        raise RefreshError("invalid_storage")
    snapshot = directory / BUNDLE_FILE
    if snapshot.exists() or snapshot.is_symlink():
        before = snapshot.lstat()
        raw = CommandSigner._read_private(snapshot)
        after = snapshot.lstat()
        before_identity = (
            before.st_dev,
            before.st_ino,
            before.st_mtime_ns,
            before.st_size,
        )
        after_identity = (after.st_dev, after.st_ino, after.st_mtime_ns, after.st_size)
        if before_identity != after_identity:
            raise RefreshError("generation_changed")
        try:
            item = json.loads(raw)
            files = item["files"]
            if (
                type(item["version"]) is not int
                or item["version"] != 1
                or item.get("revocation_hold", False) is not False
                or not isinstance(files, dict)
                or set(files) != set(PEM_FILES)
                or any(not isinstance(value, str) for value in files.values())
            ):
                raise ValueError
        except ValueError, KeyError, TypeError:
            raise RefreshError("invalid_storage") from None
        generation = hashlib.sha256(raw + repr(after_identity).encode()).digest()
    else:
        files = {
            name: CommandSigner._read_private(directory / name).decode("ascii")
            for name in PEM_FILES
        }
        generation = hashlib.sha256(json.dumps(files, sort_keys=True).encode()).digest()
    if any(not value or len(value) > MAX_PEM for value in files.values()):
        raise RefreshError("invalid_storage")
    return files, generation


def status_url(files: dict[str, str], *, trust_roots: bytes | None = None) -> str:
    """Build the fixed-host status lookup from the existing certificate CN."""
    try:
        chain = x509.load_pem_x509_certificates(
            files["slicer_cert.pem"].encode("ascii")
        )
        CommandSigner(None, trust_roots=trust_roots)._validate_app_chain(chain)
        names = chain[0].subject.get_attributes_for_oid(NameOID.COMMON_NAME)
        if len(names) != 1 or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", names[0].value):
            raise ValueError
        key = serialization.load_pem_private_key(
            files["slicer_key.pem"].encode("ascii"), password=None
        )
        if key.public_key().public_numbers() != chain[0].public_key().public_numbers():
            raise ValueError
    except (
        CommandSigningError,
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        AttributeError,
    ):
        raise RefreshError("invalid_existing_identity") from None
    return f"{STATUS_HOST}/v1/iot-service/api/user/applications/{quote(names[0].value, safe='')}/status"


def _field(response: dict, name: str) -> str:
    value = response.get(name)
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        value = "".join(value)
    if not isinstance(value, str) or not value or len(value) > MAX_PEM:
        raise RefreshError("invalid_response")
    return value


def apply_refresh(
    directory: Path,
    original: dict[str, str],
    generation: bytes,
    response: dict,
    *,
    trust_roots: bytes | None = None,
) -> str:
    """Validate replacement and commit only if the original generation remains active."""
    if not isinstance(response, dict) or response.get("code", 0) not in (0, "0"):
        raise RefreshError("invalid_response")
    cert = _field(response, "cert")
    crl = _field(response, "crl")
    candidate = dict(original, **{"slicer_cert.pem": cert, "slicer_crl.pem": crl})
    try:
        old_chain = x509.load_pem_x509_certificates(
            original["slicer_cert.pem"].encode()
        )
        new_chain = x509.load_pem_x509_certificates(cert.encode())
        old_cert, new_cert = old_chain[0], new_chain[0]
        pattern = r"-----BEGIN X509 CRL-----.*?-----END X509 CRL-----"
        old_crls = [
            x509.load_pem_x509_crl(block.encode())
            for block in re.findall(pattern, original["slicer_crl.pem"], re.DOTALL)
        ]
        new_crls = [
            x509.load_pem_x509_crl(block.encode())
            for block in re.findall(pattern, crl, re.DOTALL)
        ]
        if not old_crls or not new_crls:
            raise RefreshError("invalid_response")
        now = datetime.now(UTC)
        if any(
            item.next_update_utc is None
            or not item.last_update_utc <= now < item.next_update_utc
            for item in new_crls
        ):
            raise RefreshError("stale_revocation_data")
        if (
            len(new_chain) < len(old_chain)
            or old_cert.subject != new_cert.subject
            or old_cert.issuer != new_cert.issuer
            or old_cert.public_key().public_numbers()
            != new_cert.public_key().public_numbers()
            or new_cert.not_valid_before_utc < old_cert.not_valid_before_utc
            or new_cert.not_valid_after_utc < old_cert.not_valid_after_utc
        ):
            raise RefreshError("identity_or_expiry_mismatch")
        for old in old_crls:
            matching = [item for item in new_crls if item.issuer == old.issuer]
            if (
                not matching
                or old.next_update_utc is None
                or not any(
                    item.next_update_utc is not None
                    and item.last_update_utc >= old.last_update_utc
                    and item.next_update_utc >= old.next_update_utc
                    for item in matching
                )
            ):
                raise RefreshError("revocation_rollback")
        with tempfile.TemporaryDirectory(
            prefix=".refresh-", dir=directory
        ) as temporary:
            stage = Path(temporary)
            for name, value in candidate.items():
                fd = os.open(stage / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w") as stream:
                    stream.write(value)
            revoked = False
            try:
                signer = CommandSigner(stage, trust_roots=trust_roots)
                if not signer.configured:
                    raise RefreshError("credentials_rejected")
            except CommandSigningError as error:
                if str(error) != "app certificate is revoked":
                    raise
                revoked = True
            snapshot = stage / BUNDLE_FILE
            fd = os.open(snapshot, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as stream:
                material = {"version": 1, "files": candidate}
                if revoked:
                    material["revocation_hold"] = True
                json.dump(material, stream)
                stream.flush()
                os.fsync(stream.fileno())
            with credential_commit_lock(directory):
                _, current_generation = read_generation(directory)
                if current_generation != generation:
                    raise RefreshError("generation_changed")
                if candidate == original and not revoked:
                    return "unchanged"
                os.replace(snapshot, directory / BUNDLE_FILE)
                try:
                    fd = os.open(
                        directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                    )
                    try:
                        os.fsync(fd)
                    finally:
                        os.close(fd)
                except OSError:
                    raise RefreshError("commit_uncertain") from None
        return "revoked" if revoked else "updated"
    except (
        CommandSigningError,
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        AttributeError,
        OSError,
    ) as error:
        if isinstance(error, RefreshError):
            raise
        raise RefreshError("credentials_rejected") from None
