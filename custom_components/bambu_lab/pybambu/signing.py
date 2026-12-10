# SPDX-License-Identifier: MIT
"""Signed MQTT command support for authorization-protected Bambu printers.

The protocol is implemented independently from public wire documentation. It
does not contain or download Bambu application credentials; an operator must
place their own credential files in the configured directory.
"""

from __future__ import annotations

import base64
import copy
import fcntl
import json
import math
import os
import re
import stat
import tempfile
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from cryptography import x509
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import NameOID


class CommandSigningError(RuntimeError):
    """Raised when a privileged command cannot be signed safely."""


# A vendor revocation or rotation of this CA requires a reviewed package
# update; unknown issuers fail closed. This is only an application anchor.
_APPLICATION_CA_SHA256 = (
    "0569df45e97c9e5b3ea1eaa0c73b0d1f65f33579f1542870ec5845a134747978"
)


def _default_application_anchor() -> list[x509.Certificate]:
    try:
        raw = (Path(__file__).parent / "certs" / "bambu_app.cert").read_bytes()
        certs = x509.load_pem_x509_certificates(raw)
        if (
            len(certs) != 1
            or certs[0].fingerprint(hashes.SHA256()).hex() != _APPLICATION_CA_SHA256
        ):
            raise ValueError("application anchor fingerprint mismatch")
        cert = certs[0]
        constraints = cert.extensions.get_extension_for_class(
            x509.BasicConstraints
        ).value
        usage = cert.extensions.get_extension_for_class(x509.KeyUsage).value
        now = datetime.now(UTC)
        if (
            not constraints.ca
            or not usage.key_cert_sign
            or not cert.not_valid_before_utc <= now < cert.not_valid_after_utc
        ):
            raise ValueError("application anchor is invalid")
        return certs
    except OSError, ValueError, x509.ExtensionNotFound:
        raise CommandSigningError(
            "default application trust anchor is invalid"
        ) from None


def _cert_id(certificate: x509.Certificate) -> str:
    serial = format(certificate.serial_number, "x")
    if len(serial) % 2:
        serial = "0" + serial
    return serial + certificate.issuer.rfc4514_string()


def _encrypt_blocks(public_key: rsa.RSAPublicKey, plaintext: str) -> str:
    data = plaintext.encode("utf-8")
    block_size = public_key.key_size // 8 - 11
    chunks = [
        data[index : index + block_size] for index in range(0, len(data), block_size)
    ]
    if not chunks:
        chunks = [b""]
    ciphertext = b"".join(
        public_key.encrypt(chunk, padding.PKCS1v15()) for chunk in chunks
    )
    return base64.b64encode(ciphertext).decode("ascii")


class CommandSigner:
    """Provision printer trust and sign authorization-protected commands."""

    def __init__(
        self,
        credentials_dir: str | os.PathLike[str] | None,
        *,
        trust_roots: bytes | None = None,
        expected_serial: str | None = None,
        device_trust_roots: bytes | None = None,
    ) -> None:
        self._credentials_dir = Path(credentials_dir) if credentials_dir else None
        # Application and device trust anchors are independent. Uploaded chains
        # and provisioning replies never add anchors. Tests may inject their own.
        # Disabled and credential-free clients must remain usable even if the
        # optional application anchor is missing or invalid. Load the default
        # only when validating an application chain.
        self._trust_roots = (
            x509.load_pem_x509_certificates(trust_roots)
            if trust_roots is not None
            else None
        )
        self._device_trust_roots = x509.load_pem_x509_certificates(
            device_trust_roots
            if device_trust_roots is not None
            else (Path(__file__).parent / "certs" / "bambu.cert").read_bytes()
        )
        self._expected_serial = expected_serial
        self._device_trust_failed = False
        self._lock = threading.RLock()
        self._private_key: rsa.RSAPrivateKey | None = None
        self._app_certificate_pem = ""
        self._crl_pem = ""
        self._cert_id = ""
        self._device_public_key: rsa.RSAPublicKey | None = None
        self._provisioned = False
        self._pending_sequence: str | None = None
        self._pending_commands: list[str] = []
        self._valid_from: datetime | None = None
        self._valid_until: datetime | None = None
        self._device_valid_until: datetime | None = None
        self.crl_stale = False
        try:
            self._load_credentials()
        except (
            ValueError,
            TypeError,
            IndexError,
            InvalidSignature,
            UnsupportedAlgorithm,
        ):
            raise CommandSigningError(
                "signing material failed cryptographic validation"
            ) from None

    @property
    def configured(self) -> bool:
        """Return whether a valid app key, certificate and CRL were loaded."""
        with self._lock:
            return bool(
                self._private_key
                and self._app_certificate_pem
                and self._crl_pem
                and self._cert_id
                and self._valid_from <= datetime.now(UTC) < self._valid_until
            )

    @property
    def ready(self) -> bool:
        """Return whether this MQTT session can send privileged commands."""
        with self._lock:
            return (
                self.configured
                and self._provisioned
                and self._device_public_key is not None
                and self._device_valid_until is not None
                and datetime.now(UTC) < self._device_valid_until
            )

    def status(self) -> dict[str, Any]:
        """Allowlisted lifecycle diagnostics; never export credential objects."""
        with self._lock:
            now = datetime.now(UTC)
            if self._credentials_dir is None:
                reason = "disabled"
            elif not self._private_key:
                reason = "credentials_missing"
            elif not self.configured:
                reason = "credentials_expired"
            elif self._device_trust_failed:
                reason = "device_trust_failed"
            elif not self.ready:
                reason = "provisioning_required"
            else:
                reason = "ready"
            valid_until = (
                min(self._valid_until, self._device_valid_until)
                if (self._valid_until and self._device_valid_until)
                else self._valid_until
            )
            return {
                "reason": reason,
                "configured": self.configured,
                "ready": self.ready,
                "crl_stale": self.crl_stale,
                "valid_until": valid_until.isoformat() if valid_until else None,
                "review_due": bool(
                    valid_until and valid_until - now <= timedelta(days=7)
                ),
            }

    def _load_credentials(self) -> None:
        if self._credentials_dir is None:
            return
        key_path = self._credentials_dir / "slicer_key.pem"
        cert_path = self._credentials_dir / "slicer_cert.pem"
        crl_path = self._credentials_dir / "slicer_crl.pem"
        snapshot = self._credentials_dir / "credentials.json"
        if (
            not snapshot.exists()
            and not snapshot.is_symlink()
            and not all(path.exists() for path in (key_path, cert_path, crl_path))
        ):
            return
        if (
            self._credentials_dir.is_symlink()
            or self._credentials_dir.stat().st_uid != os.geteuid()
            or self._credentials_dir.stat().st_mode & 0o077
        ):
            raise CommandSigningError(
                "signing directory must be private and not a symlink"
            )

        if snapshot.exists() or snapshot.is_symlink():
            # One atomic, complete credential generation. Never combine it with
            # legacy PEMs or fall back if a managed snapshot is corrupt.
            try:
                bundle = json.loads(self._read_private(snapshot))
                if not isinstance(bundle, dict):
                    raise ValueError
                files = bundle["files"]
                if (
                    not isinstance(files, dict)
                    or type(bundle["version"]) is not int
                    or bundle["version"] != 1
                    or bundle.get("revocation_hold", False) is not False
                    or set(files)
                    != {"slicer_key.pem", "slicer_cert.pem", "slicer_crl.pem"}
                    or any(not isinstance(value, str) for value in files.values())
                ):
                    raise ValueError
                key_bytes, cert_pem, crl_bytes = (
                    files[name].encode("ascii")
                    for name in ("slicer_key.pem", "slicer_cert.pem", "slicer_crl.pem")
                )
            except ValueError, KeyError, TypeError:
                raise CommandSigningError(
                    "invalid managed credential snapshot"
                ) from None
        else:
            key_bytes, cert_pem, crl_bytes = (
                self._read_private(path) for path in (key_path, cert_path, crl_path)
            )
        key = serialization.load_pem_private_key(key_bytes, password=None)
        if not isinstance(key, rsa.RSAPrivateKey):
            raise CommandSigningError("slicer key is not RSA")
        chain = x509.load_pem_x509_certificates(cert_pem)
        certificate = chain[0]
        chain = self._validate_app_chain(chain)
        try:
            if not certificate.extensions.get_extension_for_class(
                x509.KeyUsage
            ).value.digital_signature:
                raise CommandSigningError(
                    "application certificate cannot sign commands"
                )
        except x509.ExtensionNotFound:
            pass
        cert_public_key = certificate.public_key()
        if not isinstance(cert_public_key, rsa.RSAPublicKey):
            raise CommandSigningError("slicer certificate key is not RSA")
        if key.public_key().public_numbers() != cert_public_key.public_numbers():
            raise CommandSigningError("slicer key does not match slicer certificate")

        crl_pem = crl_bytes.decode("utf-8")
        crl_blocks = re.findall(
            r"-----BEGIN X509 CRL-----.*?-----END X509 CRL-----", crl_pem, re.DOTALL
        )
        if not crl_blocks:
            raise CommandSigningError("CRL file contains no PEM CRL")
        crls = [x509.load_pem_x509_crl(block.encode()) for block in crl_blocks]
        covered_issuers = set()
        for crl in crls:
            # Delta, distribution-point scoped and indirect CRLs are not
            # complete lists. Unknown critical extensions cannot be ignored.
            for extension in crl.extensions:
                if extension.critical or isinstance(
                    extension.value,
                    (x509.DeltaCRLIndicator, x509.IssuingDistributionPoint),
                ):
                    raise CommandSigningError("unsupported CRL extension")
            issuers = [cert for cert in chain if cert.subject == crl.issuer]
            matching = []
            for issuer in issuers:
                try:
                    usage = issuer.extensions.get_extension_for_class(
                        x509.KeyUsage
                    ).value
                    if not usage.crl_sign:
                        continue
                except x509.ExtensionNotFound:
                    pass
                if crl.is_signature_valid(issuer.public_key()):
                    matching.append(issuer)
            if not matching:
                raise CommandSigningError(
                    "CRL signature or issuer usage cannot be verified"
                )
            for revoked in crl:
                for extension in revoked.extensions:
                    if (
                        extension.critical
                        or isinstance(extension.value, x509.CertificateIssuer)
                        or (
                            isinstance(extension.value, x509.CRLReason)
                            and extension.value.reason
                            == x509.ReasonFlags.remove_from_crl
                        )
                    ):
                        raise CommandSigningError("unsupported CRL entry extension")
            for issuer in matching:
                covered_issuers.add(issuer.fingerprint(hashes.SHA256()))
                for cert in chain:
                    if (
                        cert.issuer == issuer.subject
                        and crl.get_revoked_certificate_by_serial_number(
                            cert.serial_number
                        )
                    ):
                        raise CommandSigningError("app certificate is revoked")
        # Every non-anchor certificate needs its own issuing CA's complete,
        # authenticated CRL. A self-signed leaf used as a test trust anchor
        # still requires the submitted CRL and its revocation check above.
        for issuer in chain[1:]:
            if issuer.fingerprint(hashes.SHA256()) not in covered_issuers:
                raise CommandSigningError("application chain lacks issuer CRL coverage")
        for cert in chain:
            issuer = next((c for c in chain if c.subject == cert.issuer), None)
            if issuer is not None:
                cert.verify_directly_issued_by(issuer)
        starts = [cert.not_valid_before_utc for cert in chain]
        ends = [cert.not_valid_after_utc for cert in chain]
        starts.extend(crl.last_update_utc for crl in crls)
        if any(crl.next_update_utc is None for crl in crls):
            raise CommandSigningError("CRL has no expiry")
        now = datetime.now(UTC)
        crl_end = min(crl.next_update_utc for crl in crls)
        self.crl_stale = crl_end <= now
        if self.crl_stale:
            raise CommandSigningError("signing material requires fresh CRLs")
        ends.append(crl_end)
        if not max(starts) <= now < min(ends):
            raise CommandSigningError("signing material is expired or not yet valid")

        with self._lock:
            self._private_key = key
            self._app_certificate_pem = cert_pem.decode("utf-8")
            self._crl_pem = crl_pem
            self._cert_id = _cert_id(certificate)
            self._valid_from, self._valid_until = max(starts), min(ends)

    def _validate_app_chain(
        self,
        chain: list[x509.Certificate],
        *,
        anchors: list[x509.Certificate] | None = None,
    ) -> list[x509.Certificate]:
        """Require a bounded, constrained path to an independently trusted CA."""
        if not chain or len(chain) > 8:
            raise CommandSigningError("invalid certificate chain length")
        if anchors is not None:
            roots = anchors
        elif self._trust_roots is not None:
            roots = self._trust_roots
        else:
            roots = _default_application_anchor()
        now = datetime.now(UTC)
        trusted = {cert.fingerprint(hashes.SHA256()) for cert in roots}
        current = chain[0]
        path = []
        seen = set()
        ca_below = 0
        for _ in range(8):
            fingerprint = current.fingerprint(hashes.SHA256())
            if fingerprint in seen:
                raise CommandSigningError(
                    "application certificate chain contains a cycle"
                )
            seen.add(fingerprint)
            path.append(current)
            if any(
                extension.critical
                and not isinstance(
                    extension.value, (x509.BasicConstraints, x509.KeyUsage)
                )
                for extension in current.extensions
            ):
                raise CommandSigningError(
                    "application certificate has an unsupported critical extension"
                )
            if not current.not_valid_before_utc <= now < current.not_valid_after_utc:
                raise CommandSigningError(
                    "application certificate chain is expired or not yet valid"
                )
            if fingerprint in trusted:
                return path
            issuers = [
                cert
                for cert in chain[1:] + roots
                if cert.subject == current.issuer
                and cert.fingerprint(hashes.SHA256()) not in seen
            ]
            issuer = None
            for candidate in issuers:
                try:
                    current.verify_directly_issued_by(candidate)
                    issuer = candidate
                    break
                except ValueError, TypeError, InvalidSignature:
                    continue
            if issuer is None:
                raise CommandSigningError(
                    "application certificate chain has no trusted issuer"
                )
            try:
                constraints = issuer.extensions.get_extension_for_class(
                    x509.BasicConstraints
                ).value
                if not constraints.ca or (
                    constraints.path_length is not None
                    and ca_below > constraints.path_length
                ):
                    raise CommandSigningError(
                        "application issuer CA constraints are invalid"
                    )
                try:
                    usage = issuer.extensions.get_extension_for_class(
                        x509.KeyUsage
                    ).value
                    if not usage.key_cert_sign:
                        raise CommandSigningError(
                            "application issuer cannot sign certificates"
                        )
                except x509.ExtensionNotFound:
                    pass
            except x509.ExtensionNotFound:
                raise CommandSigningError(
                    "application issuer has no CA constraints"
                ) from None
            ca_below += 1
            current = issuer
        raise CommandSigningError("application certificate chain is too long")

    @staticmethod
    def _read_private(path: Path) -> bytes:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > 1024 * 1024:
                raise CommandSigningError("invalid signing file type or size")
            if info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise CommandSigningError(
                    "signing files require owner-only permissions"
                )
            return stream.read(1024 * 1024 + 1)

    def reset_session(self) -> None:
        """Require fresh printer trust provisioning after a disconnect."""
        with self._lock:
            self._provisioned = False
            self._pending_sequence = None
            self._device_public_key = None
            self._device_valid_until = None
            self._pending_commands.clear()

    def disable(self) -> None:
        """Stop future signing/provisioning even if an HA reload later fails."""
        with self._lock:
            self.reset_session()
            self._credentials_dir = None
            self._private_key = None
            self._app_certificate_pem = ""
            self._crl_pem = ""
            self._cert_id = ""

    def _next_sequence_id(self) -> str:
        with self._lock:
            if self._credentials_dir is None:
                raise CommandSigningError("sequence storage is unavailable")
            # One durable counter across reconnects, HA restarts and processes.
            # Never use epoch milliseconds: firmware has signed-32-bit paths.
            path = self._credentials_dir / "sequence.json"
            lock_path = self._credentials_dir / "sequence.lock"
            fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "r+") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                try:
                    value = (
                        json.loads(self._read_private(path))["next"]
                        if path.exists()
                        else 20000
                    )
                    if type(value) is not int or not 20000 <= value <= 2147483647:
                        raise ValueError
                    out, temporary = tempfile.mkstemp(
                        prefix="sequence-", dir=self._credentials_dir
                    )
                    try:
                        with os.fdopen(out, "w") as stream:
                            json.dump({"next": value + 1}, stream)
                            stream.flush()
                            os.fsync(stream.fileno())
                        os.replace(temporary, path)
                    finally:
                        if os.path.exists(temporary):
                            os.unlink(temporary)
                    directory = os.open(self._credentials_dir, os.O_RDONLY)
                    try:
                        os.fsync(directory)
                    finally:
                        os.close(directory)
                    return str(value)
                except OSError, ValueError, KeyError, TypeError:
                    raise CommandSigningError(
                        "sequence storage is invalid or exhausted"
                    ) from None

    def build_provision_message(self) -> dict[str, Any]:
        """Build the unsigned security command that installs app trust."""
        if not self.configured:
            raise CommandSigningError("slicer credentials are not configured")
        with self._lock:
            self._provisioned = False
            self._device_public_key = None
            self._device_valid_until = None
            self._pending_sequence = self._next_sequence_id()
            return {
                "security": {
                    "sequence_id": self._pending_sequence,
                    "command": "app_cert_install",
                    "app_cert": self._app_certificate_pem,
                    "crl": self._crl_pem,
                }
            }

    def handle_security_report(self, report: dict[str, Any]) -> bool:
        """Authenticate a correlated device reply before accepting its public key."""
        with self._lock:
            try:
                return self._handle_security_report_locked(report)
            except (
                CommandSigningError,
                ValueError,
                TypeError,
                InvalidSignature,
                UnsupportedAlgorithm,
            ):
                self.reset_session()
                self._device_trust_failed = True
                raise CommandSigningError(
                    "printer certificate trust validation failed"
                ) from None

    def _handle_security_report_locked(self, report: dict[str, Any]) -> bool:
        if report.get("command") != "app_cert_install":
            return False
        if not self.configured or self._pending_sequence is None:
            return False
        if str(report.get("sequence_id")) != self._pending_sequence:
            return False
        if str(report.get("result")).upper() != "SUCCESS" or not report.get(
            "printer_cert"
        ):
            self.reset_session()
            return False

        printer_pem = report["printer_cert"]
        if not isinstance(printer_pem, str) or len(printer_pem) > 64 * 1024:
            raise CommandSigningError("invalid printer certificate response")
        chain = self._validate_app_chain(
            x509.load_pem_x509_certificates(printer_pem.encode("ascii")),
            anchors=self._device_trust_roots,
        )
        certificate = chain[0]
        names = certificate.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
        if (
            not self._expected_serial
            or len(names) != 1
            or names[0].value != self._expected_serial
        ):
            raise CommandSigningError("printer certificate identity mismatch")
        try:
            if certificate.extensions.get_extension_for_class(
                x509.BasicConstraints
            ).value.ca:
                raise CommandSigningError("printer certificate must be a leaf")
        except x509.ExtensionNotFound:
            pass
        try:
            if not certificate.extensions.get_extension_for_class(
                x509.KeyUsage
            ).value.key_encipherment:
                raise CommandSigningError("printer certificate cannot encrypt commands")
        except x509.ExtensionNotFound:
            pass
        public_key = certificate.public_key()
        if not isinstance(public_key, rsa.RSAPublicKey):
            raise CommandSigningError("printer certificate key is not RSA")

        with self._lock:
            self._device_public_key = public_key
            self._device_trust_failed = False
            self._provisioned = True
            self._pending_sequence = None
            self._device_valid_until = min(cert.not_valid_after_utc for cert in chain)
        return True

    def sign_fan_command(self, fan_id: int, percentage: float) -> str:
        """Sign a canonical legacy fan command using the common signing path."""
        if type(fan_id) is not int or fan_id not in (1, 2, 3):
            raise CommandSigningError("unsupported signed fan")
        if (
            type(percentage) not in (int, float)
            or not 0 <= percentage <= 100
            or not math.isfinite(percentage)
        ):
            raise CommandSigningError(
                "fan percentage must be finite and between 0 and 100"
            )
        speed = math.ceil(255 * (round(percentage / 10) * 10) / 100)
        return self.sign_print_command(
            {"print": {"command": "gcode_line", "param": f"M106 P{fan_id} S{speed}\n"}}
        )

    def sign_print_command(self, message: dict) -> str:
        """Sign an allowed print message without modifying the caller's template.

        This is a cryptographic boundary, not an authorization decision. Callers
        must independently enforce the configured signing scope and transport.
        """
        allowed = {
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
        }
        if (
            type(message) is not dict
            or set(message) != {"print"}
            or type(message["print"]) is not dict
        ):
            raise CommandSigningError("expected one print namespace")
        data = message["print"]
        command = data.get("command")
        if type(command) is not str or command not in allowed:
            raise CommandSigningError("unsupported print command")
        encrypted_field = {"gcode_line": "param", "project_file": "url"}.get(command)
        if encrypted_field and type(data.get(encrypted_field)) is not str:
            raise CommandSigningError("encrypted command field must be a string")

        # Require actual JSON values, reject reserved wire fields at every depth,
        # and enforce a bound before consuming a durable sequence or encrypting.
        def validate(value, depth=0):
            if depth > 64:
                raise ValueError("nesting limit")
            if type(value) is dict:
                for key, child in value.items():
                    if type(key) is not str or key in (
                        "header",
                        "param_enc",
                        "url_enc",
                    ):
                        raise ValueError("reserved or invalid key")
                    validate(child, depth + 1)
            elif type(value) is list:
                for child in value:
                    validate(child, depth + 1)
            elif value is None or type(value) in (str, bool, int):
                pass
            elif type(value) is float and math.isfinite(value):
                pass
            else:
                raise ValueError("invalid JSON value")

        try:
            validate(data)
            raw = json.dumps(
                message, separators=(",", ":"), ensure_ascii=False, allow_nan=False
            ).encode("utf-8")
            if len(raw) > 1024 * 1024:
                raise ValueError("message too large")
            print_data = copy.deepcopy(data)
        except ValueError, TypeError, OverflowError, RecursionError, UnicodeError:
            raise CommandSigningError("invalid print message") from None

        with self._lock:
            if not self.ready:
                raise CommandSigningError(
                    "command signer is not ready for this MQTT session"
                )
            assert self._device_public_key is not None
            if encrypted_field:
                plain_size = len(print_data[encrypted_field].encode("utf-8"))
                key_size = self._device_public_key.key_size // 8
                blocks = max(1, (plain_size + key_size - 12) // (key_size - 11))
                if 4 * ((blocks * key_size + 2) // 3) > 1024 * 1024:
                    raise CommandSigningError("signed envelope exceeds size limit")
                print_data[encrypted_field + "_enc"] = _encrypt_blocks(
                    self._device_public_key, print_data.pop(encrypted_field)
                )
            # Size the final envelope before reserving a sequence. The maximum
            # sequence width and actual RSA signature width give an upper bound.
            assert self._private_key is not None
            print_data["sequence_id"] = "2147483647"
            preview_print = json.dumps(
                print_data,
                separators=(",", ":"),
                sort_keys=True,
                ensure_ascii=False,
                allow_nan=False,
            )
            signature_size = (self._private_key.key_size + 7) // 8
            preview_header = json.dumps(
                {
                    "cert_id": self._cert_id,
                    "payload_len": 1048576,
                    "sign_alg": "RSA_SHA256",
                    "sign_string": "A" * (4 * ((signature_size + 2) // 3)),
                    "sign_ver": "v1.0",
                },
                separators=(",", ":"),
                sort_keys=True,
                ensure_ascii=False,
            )
            if (
                len(
                    (
                        '{"header":'
                        + preview_header
                        + ',"print":'
                        + preview_print
                        + "}"
                    ).encode("utf-8")
                )
                > 1024 * 1024
            ):
                raise CommandSigningError("signed envelope exceeds size limit")
            print_data["sequence_id"] = self._next_sequence_id()
            print_text = json.dumps(
                print_data,
                separators=(",", ":"),
                sort_keys=True,
                ensure_ascii=False,
                allow_nan=False,
            )
            signed_bytes = ('{"print":' + print_text + "}").encode("utf-8")
            assert self._private_key is not None
            signature = self._private_key.sign(
                signed_bytes, padding.PKCS1v15(), hashes.SHA256()
            )
            header = {
                "cert_id": self._cert_id,
                "payload_len": len(signed_bytes),
                "sign_alg": "RSA_SHA256",
                "sign_string": base64.b64encode(signature).decode("ascii"),
                "sign_ver": "v1.0",
            }
            header_text = json.dumps(
                header, separators=(",", ":"), sort_keys=True, ensure_ascii=False
            )
            self._pending_commands.append(print_data["sequence_id"])
            self._pending_commands = self._pending_commands[-32:]
            return '{"header":' + header_text + ',"print":' + print_text + "}"

    def handle_print_report(self, report: dict[str, Any]) -> bool:
        """Invalidate trust on our own verification rejection, never replay motion."""
        with self._lock:
            sequence = str(report.get("sequence_id"))
            if sequence not in self._pending_commands:
                return False
            self._pending_commands.remove(sequence)
            try:
                code = int(report.get("err_code", 0))
            except TypeError, ValueError:
                return False
            if 84033543 <= code <= 84033548:
                self.reset_session()
                return True
            return False
