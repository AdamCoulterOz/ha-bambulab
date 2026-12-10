# SPDX-License-Identifier: MIT
"""Refresh scheduling tests use mock HTTP and generated placeholder values."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytest.importorskip("homeassistant")
from custom_components.bambu_lab.coordinator import BambuDataUpdateCoordinator


class Response:
    def __init__(self, status, body=b"{}"):
        self.status = status
        self.content = self
        self.body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def iter_chunked(self, size):
        yield self.body


class Session:
    def __init__(self, response):
        self.response = response
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.response


def coordinator(tmp_path):
    result = BambuDataUpdateCoordinator.__new__(BambuDataUpdateCoordinator)
    result._hass = MagicMock()
    result._hass.config.path.return_value = str(tmp_path)

    async def executor(fn, *args):
        return fn(*args)

    result._hass.async_add_executor_job = AsyncMock(side_effect=executor)
    result._entry = SimpleNamespace(data={"serial": "TEST"}, options={})
    result.client = MagicMock()
    result._shutdown = False
    result._signing_refresh_next = 0.0
    result._sync_signing_issue = MagicMock()
    return result


def test_403_stops_polling_and_preserves_installed_signer(tmp_path):
    async def run():
        obj = coordinator(tmp_path)
        session = Session(Response(403))
        with (
            patch(
                "custom_components.bambu_lab.coordinator.read_generation",
                return_value=({}, b"one"),
            ),
            patch(
                "custom_components.bambu_lab.coordinator.status_url",
                return_value="https://fixture.invalid/status",
            ),
            patch(
                "custom_components.bambu_lab.coordinator.aiohttp.ClientSession",
                return_value=session,
            ),
        ):
            await obj._async_signing_refresh()
        assert session.calls == [
            ("https://fixture.invalid/status", {"allow_redirects": False})
        ]
        assert obj._signing_refresh_next == float("inf")
        obj.client.refresh_signing_credentials.assert_not_called()
        obj.client.set_signing_refresh_status.assert_called_once_with("http_403")

    asyncio.run(run())


def test_oversized_response_never_reaches_signer(tmp_path):
    async def run():
        obj = coordinator(tmp_path)
        session = Session(Response(200, b"x" * (1024 * 1024 + 1)))
        with (
            patch(
                "custom_components.bambu_lab.coordinator.read_generation",
                return_value=({}, b"one"),
            ),
            patch(
                "custom_components.bambu_lab.coordinator.status_url",
                return_value="https://fixture.invalid/status",
            ),
            patch(
                "custom_components.bambu_lab.coordinator.aiohttp.ClientSession",
                return_value=session,
            ),
        ):
            await obj._async_signing_refresh()
        obj.client.refresh_signing_credentials.assert_not_called()
        obj.client.set_signing_refresh_status.assert_called_once_with(
            "response_too_large"
        )

    asyncio.run(run())


def test_shutdown_prevents_late_refresh_commit(tmp_path):
    async def run():
        obj = coordinator(tmp_path)
        session = Session(Response(200, b"{}"))

        async def stop_during_response(size):
            obj._shutdown = True
            yield b"{}"

        session.response.iter_chunked = stop_during_response
        with (
            patch(
                "custom_components.bambu_lab.coordinator.read_generation",
                return_value=({}, b"one"),
            ),
            patch(
                "custom_components.bambu_lab.coordinator.status_url",
                return_value="https://fixture.invalid/status",
            ),
            patch(
                "custom_components.bambu_lab.coordinator.aiohttp.ClientSession",
                return_value=session,
            ),
        ):
            await obj._async_signing_refresh()
        obj.client.refresh_signing_credentials.assert_not_called()

    asyncio.run(run())


def test_bootstrap_renewal_is_due_and_generation_checked(tmp_path):
    async def run():
        obj = coordinator(tmp_path)
        obj.client.provision_signing_credentials.return_value = "updated"
        with (
            patch(
                "custom_components.bambu_lab.coordinator.read_generation",
                return_value=({"fixture": "x"}, b"gen"),
            ),
            patch(
                "custom_components.bambu_lab.coordinator.read_bootstrap",
                return_value=(b"key", b"cert"),
            ),
            patch(
                "custom_components.bambu_lab.coordinator.renewal_due", return_value=True
            ),
            patch(
                "custom_components.bambu_lab.coordinator.request_credentials",
                new=AsyncMock(return_value={"fixture": "issued"}),
            ) as request,
            patch(
                "custom_components.bambu_lab.coordinator.encode_bootstrap",
                return_value={"fixture": "private"},
            ),
        ):
            await obj._async_signing_refresh()
        request.assert_awaited_once_with(b"key", b"cert", "Other")
        args = obj.client.provision_signing_credentials.call_args.args
        assert args[1:] == ({"fixture": "issued"}, {"fixture": "private"}, b"gen")
        obj.client.set_signing_refresh_status.assert_called_once_with("updated")

    asyncio.run(run())


def test_bootstrap_renewal_never_issues_when_not_due(tmp_path):
    async def run():
        obj = coordinator(tmp_path)
        with (
            patch(
                "custom_components.bambu_lab.coordinator.read_generation",
                return_value=({}, b"gen"),
            ),
            patch(
                "custom_components.bambu_lab.coordinator.read_bootstrap",
                return_value=(b"key", b"cert"),
            ),
            patch(
                "custom_components.bambu_lab.coordinator.renewal_due",
                return_value=False,
            ),
            patch(
                "custom_components.bambu_lab.coordinator.request_credentials",
                new=AsyncMock(),
            ) as request,
        ):
            await obj._async_signing_refresh()
        request.assert_not_awaited()
        obj.client.provision_signing_credentials.assert_not_called()

    asyncio.run(run())
