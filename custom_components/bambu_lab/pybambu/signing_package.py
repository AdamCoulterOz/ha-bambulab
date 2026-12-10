# SPDX-License-Identifier: MIT
"""Opt-in acquisition of the exact reviewed official Handy package.

No application secret or vendor library is included. The public APK is treated
as untrusted data until its full length and SHA-256 match the reviewed bytes.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import tempfile
from pathlib import Path

import aiohttp

from .signing_provision import REVIEWED_APK_SHA256, ProvisionError, extract_reviewed_apk

REVIEWED_APK_URL = (
    "https://public-cdn.bblmw.cn/upgrade/app/software/4.4.1/app_zh_release.apk"
)
REVIEWED_APK_SIZE = 185_964_655


async def _download_verified(
    session, path: Path, *, size=REVIEWED_APK_SIZE, digest=REVIEWED_APK_SHA256
):
    """Download one fixed URL; overrides exist only for synthetic tests."""
    created = False
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        created = True
        with os.fdopen(fd, "wb") as target:
            checksum = hashlib.sha256()
            count = 0
            async with session.get(
                REVIEWED_APK_URL,
                allow_redirects=False,
                headers={"Accept-Encoding": "identity"},
            ) as response:
                if (
                    response.status != 200
                    or response.headers.get("Content-Encoding", "identity").lower()
                    != "identity"
                ):
                    raise ProvisionError("signing_package_download_failed")
                async for chunk in response.content.iter_chunked(64 * 1024):
                    count += len(chunk)
                    if count > size:
                        raise ProvisionError("signing_package_invalid")
                    checksum.update(chunk)
                    target.write(chunk)
            if count != size or checksum.hexdigest() != digest:
                raise ProvisionError("signing_package_invalid")
            target.flush()
            os.fsync(target.fileno())
    except BaseException:
        if created:
            path.unlink(missing_ok=True)
        raise


async def acquire_reviewed_bootstrap(*, executor=None):
    """Fetch and extract the reviewed package, removing all temporary files.

    ``executor`` can be Home Assistant's async_add_executor_job. A configured
    account and explicit credential issuance remain separate operations.
    """
    try:
        with tempfile.TemporaryDirectory(prefix="bambu-signing-source-") as directory:
            path = Path(directory) / "handy.apk"
            timeout = aiohttp.ClientTimeout(total=600, sock_connect=30, sock_read=60)
            async with aiohttp.ClientSession(
                timeout=timeout,
                cookie_jar=aiohttp.DummyCookieJar(),
                trust_env=False,
                auto_decompress=False,
            ) as session:
                await _download_verified(session, path)
            work = asyncio.ensure_future(
                asyncio.to_thread(extract_reviewed_apk, path)
                if executor is None
                else executor(extract_reviewed_apk, path)
            )
            try:
                return await asyncio.shield(work)
            except asyncio.CancelledError:
                # Drain the reader before removing the temporary file.
                try:
                    await work
                except Exception:
                    pass
                raise
    except asyncio.CancelledError:
        raise
    except ProvisionError:
        raise
    except OSError, aiohttp.ClientError, TimeoutError:
        raise ProvisionError("signing_package_download_failed") from None
