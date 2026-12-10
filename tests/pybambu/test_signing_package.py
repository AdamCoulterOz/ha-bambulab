"""Offline checks of bounded official-package acquisition."""

import asyncio
import hashlib

import pytest
from pybambu.signing_package import REVIEWED_APK_URL, _download_verified

DATA = b"synthetic package"
SHA = hashlib.sha256(DATA).hexdigest()


class Response:
    def __init__(self, body=DATA, status=200, block=False):
        self.body, self.status, self.block = body, status, block
        self.headers = {}
        self.content = self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    async def iter_chunked(self, _size):
        yield self.body
        if self.block:
            await asyncio.Event().wait()


class Session:
    def __init__(self, response):
        self.response = response

    def get(self, url, *, allow_redirects, headers):
        assert url == REVIEWED_APK_URL
        assert allow_redirects is False
        assert headers["Accept-Encoding"] == "identity"
        return self.response


def test_download_verifies_exact_bytes_and_private_mode(tmp_path):
    path = tmp_path / "package"
    asyncio.run(
        _download_verified(Session(Response()), path, size=len(DATA), digest=SHA)
    )
    assert path.read_bytes() == DATA
    assert path.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(
    "response,size,digest",
    [
        (Response(status=302), len(DATA), SHA),
        (Response(), 1, SHA),
        (Response(), len(DATA) + 1, SHA),
        (Response(), len(DATA), "0" * 64),
    ],
)
def test_failure_removes_partial_package(tmp_path, response, size, digest):
    path = tmp_path / "package"
    with pytest.raises(ValueError):
        asyncio.run(
            _download_verified(Session(response), path, size=size, digest=digest)
        )
    assert not path.exists()


def test_cancellation_removes_partial_package(tmp_path):
    async def run():
        path = tmp_path / "package"
        task = asyncio.create_task(
            _download_verified(
                Session(Response(block=True)), path, size=len(DATA), digest=SHA
            )
        )
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not path.exists()

    asyncio.run(run())


def test_symlink_is_refused_without_deleting_target(tmp_path):
    target = tmp_path / "target"
    target.write_bytes(b"safe")
    path = tmp_path / "package"
    path.symlink_to(target)
    with pytest.raises(OSError):
        asyncio.run(
            _download_verified(Session(Response()), path, size=len(DATA), digest=SHA)
        )
    assert target.read_bytes() == b"safe"
    assert path.is_symlink()


def test_acquisition_hands_only_verified_private_file_to_extractor_and_cleans(
    monkeypatch, tmp_path
):
    import tempfile

    from pybambu import signing_package

    original_temporary_directory = tempfile.TemporaryDirectory
    seen = []

    class ClientSession:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

    async def download(_session, path):
        path.write_bytes(b"fixture")
        path.chmod(0o600)
        seen.append(path)

    def extract(path):
        assert path.read_bytes() == b"fixture"
        return b"synthetic", b"certificate"

    monkeypatch.setattr(signing_package.aiohttp, "ClientSession", ClientSession)
    monkeypatch.setattr(signing_package, "_download_verified", download)
    monkeypatch.setattr(signing_package, "extract_reviewed_apk", extract)
    monkeypatch.setattr(
        signing_package.tempfile,
        "TemporaryDirectory",
        lambda **kwargs: original_temporary_directory(dir=tmp_path, **kwargs),
    )
    assert asyncio.run(signing_package.acquire_reviewed_bootstrap()) == (
        b"synthetic",
        b"certificate",
    )
    assert len(seen) == 1 and not seen[0].exists()
    assert list(tmp_path.iterdir()) == []


def test_cancellation_drains_extraction_before_temporary_cleanup(monkeypatch, tmp_path):
    import tempfile

    from pybambu import signing_package

    original_temporary_directory = tempfile.TemporaryDirectory
    paths = []

    class ClientSession:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

    async def download(_session, path):
        path.write_bytes(b"fixture")
        paths.append(path)

    monkeypatch.setattr(signing_package.aiohttp, "ClientSession", ClientSession)
    monkeypatch.setattr(signing_package, "_download_verified", download)
    monkeypatch.setattr(
        signing_package.tempfile,
        "TemporaryDirectory",
        lambda **kwargs: original_temporary_directory(dir=tmp_path, **kwargs),
    )

    async def run():
        entered, release = asyncio.Event(), asyncio.Event()

        async def executor(_fn, path):
            entered.set()
            await release.wait()
            assert path.exists()
            return b"key", b"cert"

        task = asyncio.create_task(
            signing_package.acquire_reviewed_bootstrap(executor=executor)
        )
        await entered.wait()
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done() and paths[0].exists()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not paths[0].exists()

    asyncio.run(run())
