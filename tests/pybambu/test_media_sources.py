"""Tests for remote media source helper behavior."""

import unittest
from datetime import UTC, datetime

import pytest
from pybambu.media_sources import (
    Ftps990MediaSource,
    RemoteMediaFile,
    Tcp6000MediaSource,
    canonical_storage,
    dedupe_remote_files,
    storage_cache_segment,
)


class FakeClient:
    tcp6000_media_supported = True
    tcp6000_media_storages = []


class TestRemoteMediaSources(unittest.TestCase):
    def test_dedupe_preserves_distinct_storage_volumes(self):
        files = [
            RemoteMediaFile(
                name="video_2026-08-05_09-00-00.mp4",
                path="/timelapse/video_2026-08-05_09-00-00.mp4",
                size=123,
                media_type="timelapse",
                source=Tcp6000MediaSource.name,
                storage="internal",
                modified=datetime(2026, 8, 5, 1, 0, tzinfo=UTC),
            ),
            RemoteMediaFile(
                name="video_2026-08-05_09-00-00.mp4",
                path="/timelapse/video_2026-08-05_09-00-00.mp4",
                size=123,
                media_type="timelapse",
                source=Tcp6000MediaSource.name,
                storage="udisk",
                modified=datetime(2026, 8, 5, 2, 0, tzinfo=UTC),
            ),
        ]

        result = dedupe_remote_files(files)

        self.assertEqual(2, len(result))
        self.assertEqual({"internal", "external"}, {canonical_storage(file.storage) for file in result})

    def test_dedupe_prefers_tcp6000_for_same_external_file_alias(self):
        files = [
            RemoteMediaFile(
                name="model.3mf",
                path="/cache/model.3mf",
                size=456,
                media_type="model",
                source=Tcp6000MediaSource.name,
                storage="udisk",
                modified=datetime(2026, 8, 5, 1, 0, tzinfo=UTC),
            ),
            RemoteMediaFile(
                name="model.3mf",
                path="/cache/model.3mf",
                size=456,
                media_type="model",
                source=Ftps990MediaSource.name,
                storage="external",
                modified=datetime(2026, 8, 5, 2, 0, tzinfo=UTC),
            ),
        ]

        result = dedupe_remote_files(files)

        self.assertEqual(1, len(result))
        self.assertEqual(Tcp6000MediaSource.name, result[0].source)

    def test_tcp6000_storage_candidates_cover_internal_and_external(self):
        source = Tcp6000MediaSource(FakeClient())
        source._ability_storages = ["internal"]

        candidates = source._storage_candidates("timelapse")

        self.assertIn("internal", candidates)
        self.assertIn("emmc", candidates)
        self.assertIn("udisk", candidates)
        self.assertIn("sdcard", candidates)
        self.assertIn("", candidates)

    def test_storage_cache_segment_groups_known_storage_aliases(self):
        self.assertEqual("internal", storage_cache_segment("emmc"))
        self.assertEqual("external", storage_cache_segment("udisk"))

    def test_tcp6000_download_request_uses_relative_path_with_directories(self):
        remote_file = RemoteMediaFile(
            name="video.jpg",
            path="thumbnail/video.jpg",
            size=0,
            media_type="timelapse",
            source=Tcp6000MediaSource.name,
            storage="internal",
        )

        request = Tcp6000MediaSource._download_request(remote_file)

        self.assertEqual({"path": "thumbnail/video.jpg", "offset": 0}, request)


if __name__ == "__main__":
    unittest.main()


def test_tcp6000_frame_validation_and_opaque_header():
    import struct

    import pytest
    from pybambu.media_sources import RemoteMediaError

    class Socket:
        def __init__(self, value):
            self.value = value

        def settimeout(self, _value):
            pass

        def recv(self, size):
            data, self.value = self.value[: min(size, 3)], self.value[min(size, 3) :]
            return data

    source = Tcp6000MediaSource(FakeClient())
    source._ssl = Socket(struct.pack("<IIII", 4, 0xA501013F, 0, 0xDEADBEEF) + bytes(4))
    assert source._read_frame(1) == (0x0001013F, 0, bytes(4))
    source._ssl = Socket(struct.pack("<IIII", 1024 * 1024 + 1, 0x0001013F, 0, 0))
    with pytest.raises(RemoteMediaError):
        source._read_frame(1)
    source._ssl = Socket(struct.pack("<IIII", 0, 0x0003013F, 0, 0))
    with pytest.raises(RemoteMediaError):
        source._read_frame(1)


def test_tcp6000_login_requires_success_ack():
    import pytest
    from pybambu.media_sources import RemoteMediaError

    source = Tcp6000MediaSource(FakeClient())
    source._client._access_code = "dummy"
    source._send_frame = lambda *_: None
    source._read_frame = lambda **_: (0x0001013F, 0, b"\x01\0\0\0")
    with pytest.raises(RemoteMediaError):
        source._handshake()


def test_storage_context_is_strict_and_tls12():
    import ssl
    from pathlib import Path

    from pybambu.media_sources import _strict_storage_context

    context = ssl.create_default_context()
    path = (
        Path(__file__).parents[2]
        / "custom_components/bambu_lab/pybambu/certs/bambu.cert"
    )
    context.load_verify_locations(cafile=str(path))

    class Client:
        local_tls_context = context

    original_hostname = context.check_hostname
    original_verify = context.verify_mode
    cloned = _strict_storage_context(Client())
    assert (
        context.check_hostname == original_hostname
        and context.verify_mode == original_verify
    )
    assert cloned is not context
    assert cloned.check_hostname and cloned.verify_mode == ssl.CERT_REQUIRED
    assert cloned.minimum_version == cloned.maximum_version == ssl.TLSVersion.TLSv1_2
    assert set(cloned.get_ca_certs(binary_form=True)).issubset(
        set(context.get_ca_certs(binary_form=True))
    )


def test_valid_handshake_accepts_opaque_header_words():
    import json
    import struct

    def frame(magic, payload):
        return struct.pack("<IIII", len(payload), magic | 0xD3000000, 9, 123) + payload

    setup = json.dumps({"mtype": 12291, "sequence": 0, "result": 0}).encode()

    class Socket:
        def __init__(self):
            self.incoming = frame(0x0001013F, bytes(4)) + frame(0x0002013F, setup)

        def settimeout(self, _value):
            pass

        def recv(self, size):
            part, self.incoming = self.incoming[:size], self.incoming[size:]
            return part

        def sendall(self, _data):
            pass

    source = Tcp6000MediaSource(FakeClient())
    source._client._access_code = "dummy"
    source._ssl = Socket()
    source._handshake()


def test_storage_context_excludes_application_signing_ca():
    import hashlib
    import ssl
    from pathlib import Path

    from pybambu.media_sources import _APP_SIGNING_CA_SHA256, _strict_storage_context

    context = ssl.create_default_context()
    path = (
        Path(__file__).parents[2]
        / "custom_components/bambu_lab/pybambu/certs/bambu_app.cert"
    )
    context.load_verify_locations(cafile=str(path))

    class Client:
        local_tls_context = context

    assert any(
        hashlib.sha256(c).hexdigest() == _APP_SIGNING_CA_SHA256
        for c in context.get_ca_certs(binary_form=True)
    )
    assert all(
        hashlib.sha256(c).hexdigest() != _APP_SIGNING_CA_SHA256
        for c in _strict_storage_context(Client()).get_ca_certs(binary_form=True)
    )


def test_frame_total_deadline_even_when_bytes_keep_arriving(monkeypatch):
    import struct

    import pybambu.media_sources as media
    import pytest

    class SlowSocket:
        def __init__(self):
            self.value = struct.pack("<IIII", 4, 0x0001013F, 0, 0) + bytes(4)

        def settimeout(self, _value):
            pass

        def recv(self, _size):
            data, self.value = self.value[:1], self.value[1:]
            return data

    ticks = iter(i / 10 for i in range(100))
    monkeypatch.setattr(media.time, "monotonic", lambda: next(ticks))
    source = Tcp6000MediaSource(FakeClient())
    source._ssl = SlowSocket()
    with pytest.raises(media.RemoteMediaError, match="timed out"):
        source._read_frame(0.5)


@pytest.mark.parametrize("field", ["sequence", "cmdtype", "mtype", "result"])
def test_reply_boolean_metadata_rejected(field):
    import json

    import pytest
    from pybambu.media_sources import RemoteMediaError

    reply = {"sequence": 1, "cmdtype": 7, "mtype": 12289, "result": 0}
    reply[field] = False
    source = Tcp6000MediaSource(FakeClient())
    source._read_frame = lambda **_: (0x0002013F, 0, json.dumps(reply).encode())
    with pytest.raises(RemoteMediaError):
        source._read_matching_reply(7, 1, 1)
