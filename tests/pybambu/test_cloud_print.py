"""Offline cloud workflow and HTTP proof tests using generated credentials."""

import base64
import hashlib
import json
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from cryptography import x509
from pybambu.cloud_print import (
    CloudPrintError,
    handy_headers,
    http_proof,
    submit_cloud_print,
)
from pybambu.project_inspection import ProjectInspectionError
from pybambu.project_jobs import ProjectAuthority
from pybambu.signing import CommandSigner
from test_cloud_project_media import project
from test_signing import _write_credentials


class Response:
    def __init__(self, payload=None, status=200):
        self.status_code = status
        self.payload = json.dumps(payload or {}).encode()

    def iter_content(self, _):
        yield self.payload

    def close(self):
        pass


class Session:
    def __init__(self, *, fail_task=False):
        self.cookies = SimpleNamespace(clear=lambda: None)
        self.calls = []
        self.fail_task = fail_task

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        if url.endswith("/my/task"):
            return Response({"id": 42}, 500 if self.fail_task else 200)
        if url.endswith("/project"):
            return Response(
                {
                    "project_id": "1",
                    "model_id": "2",
                    "profile_id": "3",
                    "upload_ticket": "ticket",
                    "upload_url": "https://s3.amazonaws.com/a",
                }
            )
        if "notification?action=" in url:
            return Response({"message": "success"})
        if "/upload?models=" in url:
            return Response({"urls": [{"url": "https://s3.amazonaws.com/b"}]})
        return Response()

    def put(self, url, **kwargs):
        self.calls.append(("UPLOAD", url, kwargs))
        assert "Authorization" not in kwargs["headers"]
        return Response()


def test_proof_validates_identity_and_encodes_pkcs1_raw_timestamp(tmp_path):
    key = _write_credentials(tmp_path)
    cert = x509.load_pem_x509_certificate((tmp_path / "slicer_cert.pem").read_bytes())

    def factory(p):
        return CommandSigner(p, trust_roots=(tmp_path / "slicer_cert.pem").read_bytes())

    import ctypes
    import ctypes.util

    actual = ctypes.CDLL(ctypes.util.find_library("crypto"))

    class Version:
        def __call__(self):
            return 0x30000000

    class ProviderProxy:
        OpenSSL_version_num = Version()

        def __getattr__(self, name):
            return getattr(actual, name)

    # The dev Mac has OpenSSL 4; exercise the same EVP ABI here. The isolated
    # HA image is separately verified with its actual OpenSSL 3 provider.
    with (
        patch("pybambu.cloud_print.CommandSigner", side_effect=factory),
        patch("pybambu.native_rsa.ctypes.CDLL", return_value=ProviderProxy()),
    ):
        proof = http_proof(tmp_path, 1700000000000)
    assert proof[
        "X-BBL-App-Certification-Id"
    ] == cert.issuer.rfc4514_string() + ":" + format(cert.serial_number, "x")
    signature = base64.b64decode(proof["X-BBL-Device-Security-Sign"])
    numbers = key.public_key().public_numbers()
    decoded = pow(int.from_bytes(signature, "big"), numbers.e, numbers.n).to_bytes(
        len(signature), "big"
    )
    assert decoded.startswith(b"\x00\x01\xff") and decoded.endswith(
        b"\x001700000000000"
    )


def test_private_device_id_is_stable(tmp_path):
    a = handy_headers(tmp_path, "14")
    b = handy_headers(tmp_path, "14")
    assert a["X-BBL-Device-ID"] == b["X-BBL-Device-ID"]
    assert (tmp_path / "handy-device-id").stat().st_mode & 0o077 == 0
    with pytest.raises(CloudPrintError):
        handy_headers(tmp_path, "bad/value")


@pytest.mark.parametrize("fail_task", [False, True])
def test_one_cloud_task_post_and_no_retry(tmp_path, fail_task):
    data, _ = project()
    path = tmp_path / "project"
    path.write_bytes(data)
    plan = SimpleNamespace(
        size=len(data), sha256=hashlib.sha256(data).hexdigest(), plate=2
    )
    session = Session(fail_task=fail_task)
    final = []
    guards = []

    def before():
        final.append("checked")
        return "state"

    def guard(state):
        guards.append(state)
        return nullcontext()

    kwargs = dict(
        config={
            "region": "Europe",
            "username": "u_123",
            "auth_token": "token",
            "handy_os_version": "14",
        },
        directory=tmp_path,
        snapshot=path,
        plan=plan,
        filename="part.gcode.3mf",
        task={"title": "part"},
        authority=ProjectAuthority(),
        before_dispatch=before,
        dispatch_guard=guard,
        settle_dispatch=lambda: None,
        session_factory=lambda: session,
    )
    with patch("pybambu.cloud_print.http_proof", return_value={"proof": "fixture"}):
        if fail_task:
            with pytest.raises(CloudPrintError):
                submit_cloud_print(**kwargs)
        else:
            assert submit_cloud_print(**kwargs) == {
                "project_id": "1",
                "task_id": "42",
                "dispatch": "unconfirmed",
                "cover_source": "selected_plate_config",
                "cover_processing": "unconfirmed",
            }
    posts = [item for item in session.calls if item[1].endswith("/my/task")]
    assert len(posts) == 1 and posts[0][2]["json"]["mode"] == "cloud_file"
    assert final == ["checked"] and guards == ["state"]
    uploads = [item for item in session.calls if item[0] == "UPLOAD"]
    assert len(uploads) == 2
    assert uploads[1][2]["data"] == data and uploads[0][2]["data"] != data
    import io
    import zipfile

    with (
        zipfile.ZipFile(io.BytesIO(data)) as source,
        zipfile.ZipFile(io.BytesIO(uploads[0][2]["data"])) as config_zip,
    ):
        assert config_zip.read("Metadata/plate_2.png") == source.read(
            "Metadata/plate_2.png"
        )
        assert "Metadata/plate_1.png" not in config_zip.namelist()
        assert "Metadata/plate_2.gcode" not in config_zip.namelist()
    assert all(item[2].get("allow_redirects") is False for item in session.calls)


def test_cancellation_after_preflight_never_posts_task(tmp_path):
    data, _ = project()
    snapshot = tmp_path / "project"
    snapshot.write_bytes(data)
    plan = SimpleNamespace(
        size=len(data), sha256=hashlib.sha256(data).hexdigest(), plate=2
    )
    authority, session = ProjectAuthority(), Session()

    def cancel_before():
        authority.cancel()
        return "state"

    with patch("pybambu.cloud_print.http_proof", return_value={}):
        with pytest.raises(ProjectInspectionError, match="cancelled"):
            submit_cloud_print(
                config={
                    "region": "Europe",
                    "username": "u_123",
                    "auth_token": "x",
                    "handy_os_version": "14",
                },
                directory=tmp_path,
                snapshot=snapshot,
                plan=plan,
                filename="p.gcode.3mf",
                task={},
                authority=authority,
                before_dispatch=cancel_before,
                dispatch_guard=lambda _: nullcontext(),
                settle_dispatch=lambda: None,
                session_factory=lambda: session,
            )
    assert not [item for item in session.calls if item[1].endswith("/my/task")]


def test_untrusted_upload_host_never_gets_project_data(tmp_path):
    class Untrusted(Session):
        def request(self, method, url, **kwargs):
            result = super().request(method, url, **kwargs)
            if url.endswith("/project"):
                return Response(
                    {
                        "project_id": "1",
                        "model_id": "2",
                        "profile_id": "3",
                        "upload_ticket": "ticket",
                        "upload_url": "https://amazonaws.com.attacker.invalid/file",
                    }
                )
            return result

    data, _ = project()
    snapshot = tmp_path / "project"
    snapshot.write_bytes(data)
    plan = SimpleNamespace(
        size=len(data), sha256=hashlib.sha256(data).hexdigest(), plate=2
    )
    session = Untrusted()
    with patch("pybambu.cloud_print.http_proof", return_value={}):
        with pytest.raises(CloudPrintError):
            submit_cloud_print(
                config={
                    "region": "Other",
                    "username": "u_123",
                    "auth_token": "x",
                    "handy_os_version": "14",
                },
                directory=tmp_path,
                snapshot=snapshot,
                plan=plan,
                filename="p.gcode.3mf",
                task={},
                authority=ProjectAuthority(),
                before_dispatch=lambda: None,
                dispatch_guard=lambda _: nullcontext(),
                settle_dispatch=lambda: None,
                session_factory=lambda: session,
            )
    assert not [item for item in session.calls if item[0] == "UPLOAD"]


def test_native_signing_fails_closed_without_supported_provider(tmp_path):
    from pybambu.native_rsa import NativeRsaError, raw_pkcs1_sign

    key = _write_credentials(tmp_path)
    with patch("pybambu.native_rsa.ctypes.util.find_library", return_value=None):
        with pytest.raises(NativeRsaError, match="native_provider_unavailable"):
            raw_pkcs1_sign(key, b"1700000000000")


def test_missing_selected_preview_refuses_before_any_cloud_project(tmp_path):
    data, _ = project(lambda parts: parts.pop("Metadata/plate_2.png"))
    snapshot = tmp_path / "project"
    snapshot.write_bytes(data)
    plan = SimpleNamespace(
        size=len(data), sha256=hashlib.sha256(data).hexdigest(), plate=2
    )
    session = Session()
    with patch("pybambu.cloud_print.http_proof", return_value={}):
        with pytest.raises(CloudPrintError, match="selected_plate_config_invalid"):
            submit_cloud_print(
                config={
                    "region": "Other",
                    "username": "u_123",
                    "auth_token": "x",
                    "handy_os_version": "14",
                },
                directory=tmp_path,
                snapshot=snapshot,
                plan=plan,
                filename="p.gcode.3mf",
                task={},
                authority=ProjectAuthority(),
                before_dispatch=lambda: None,
                dispatch_guard=lambda _: nullcontext(),
                settle_dispatch=lambda: None,
                session_factory=lambda: session,
            )
    assert session.calls == []


def test_malformed_selected_metadata_refuses_before_any_cloud_project(tmp_path):
    data, _ = project(
        lambda parts: parts.update(
            {
                "Metadata/slice_info.config": b'<!DOCTYPE config [<!ENTITY x "bad">]><config/>'
            }
        )
    )
    snapshot = tmp_path / "project"
    snapshot.write_bytes(data)
    plan = SimpleNamespace(
        size=len(data), sha256=hashlib.sha256(data).hexdigest(), plate=2
    )
    session = Session()
    with patch("pybambu.cloud_print.http_proof", return_value={}):
        with pytest.raises(CloudPrintError, match="selected_plate_config_invalid"):
            submit_cloud_print(
                config={
                    "region": "Other",
                    "username": "u_123",
                    "auth_token": "x",
                    "handy_os_version": "14",
                },
                directory=tmp_path,
                snapshot=snapshot,
                plan=plan,
                filename="p.gcode.3mf",
                task={},
                authority=ProjectAuthority(),
                before_dispatch=lambda: None,
                dispatch_guard=lambda _: nullcontext(),
                settle_dispatch=lambda: None,
                session_factory=lambda: session,
            )
    assert session.calls == []
