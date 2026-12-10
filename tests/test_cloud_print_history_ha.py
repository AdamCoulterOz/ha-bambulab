"""Print history returns only the selected printer and allowlisted fields."""

import asyncio
from types import SimpleNamespace

import pytest

pytest.importorskip("homeassistant")
from homeassistant.exceptions import HomeAssistantError

from custom_components.bambu_lab.const import DOMAIN
from custom_components.bambu_lab.print_history_action import (
    async_handle_cloud_print_history,
    register_cloud_history_thumbnail,
)


def test_selected_printer_filter_and_page_boundaries(monkeypatch):
    async def run():
        async def executor(function, *args):
            return function(*args)

        inventory = SimpleNamespace(members={"entry": object()}, cloud=object())
        coordinator = SimpleNamespace(
            inventory=inventory,
            get_model=lambda: SimpleNamespace(info=SimpleNamespace(serial="one")),
        )
        hass = SimpleNamespace(
            data={DOMAIN: {"entry": coordinator}}, async_add_executor_job=executor
        )
        page = {
            "total": 100,
            "hits": [
                {
                    "id": 5,
                    "deviceId": "one",
                    "title": "test",
                    "cover": "https://secret",
                    "task_url": "https://secret",
                },
                {"id": 6, "deviceId": "two", "title": "other"},
            ],
        }
        monkeypatch.setattr(
            "custom_components.bambu_lab.print_history_action.get_task_page",
            lambda *_: (page, "2026-01-01T00:00:00+00:00", None, False),
        )
        result = await async_handle_cloud_print_history(hass, {"entry_id": "entry"})
        assert result["tasks"] == [{"id": 5, "title": "test"}]
        assert (
            result["account_page_count"] == 2
            and result["account_reported_total"] == 100
        )
        assert (
            not result["complete_account_history"]
            and result["page_scope"] == "upstream_account_page"
        )
        assert result["next_offset"] == 2 and result["exhausted"] is False
        with pytest.raises(HomeAssistantError):
            await async_handle_cloud_print_history(hass, {"entry_id": "other"})

    asyncio.run(run())


def test_history_failure_hides_error_details(monkeypatch):
    async def run():
        async def executor(function, *args):
            return function(*args)

        inventory = SimpleNamespace(members={"entry": object()}, cloud=object())
        coordinator = SimpleNamespace(
            inventory=inventory,
            get_model=lambda: SimpleNamespace(info=SimpleNamespace(serial="one")),
        )
        hass = SimpleNamespace(
            data={DOMAIN: {"entry": coordinator}}, async_add_executor_job=executor
        )
        monkeypatch.setattr(
            "custom_components.bambu_lab.print_history_action.get_task_page",
            lambda *_: (None, None, "secret", False),
        )
        with pytest.raises(HomeAssistantError, match="unavailable") as exc:
            await async_handle_cloud_print_history(hass, {"entry_id": "entry"})
        assert "secret" not in str(exc.value)

    asyncio.run(run())


def test_registered_thumbnail_service_uses_future_and_never_overwrites(
    tmp_path, monkeypatch
):
    import hashlib

    async def run():
        loop = asyncio.get_running_loop()
        handlers = {}
        cloud = SimpleNamespace(_auth_token="PRIVATE-TOKEN")
        inventory = SimpleNamespace(members={"entry": object()}, cloud=cloud)
        coordinator = SimpleNamespace(
            inventory=inventory,
            get_model=lambda: SimpleNamespace(info=SimpleNamespace(serial="serial")),
        )
        hass = SimpleNamespace(
            data={DOMAIN: {"entry": coordinator}},
            config=SimpleNamespace(
                is_allowed_path=lambda p: (
                    __import__("pathlib").Path(p).parent == tmp_path
                )
            ),
            async_add_executor_job=lambda fn, *args: loop.run_in_executor(
                None, fn, *args
            ),
            services=SimpleNamespace(
                async_register=lambda domain, name, fn, **kw: handlers.update(
                    {name: fn}
                )
            ),
        )
        image = b"fixture-image"
        monkeypatch.setattr(
            "custom_components.bambu_lab.print_history_action.fetch_owned_thumbnail",
            lambda c, s, i: {"bytes": image, "content_type": "image/png"},
        )
        register_cloud_history_thumbnail(hass)
        target = tmp_path / "cover.png"
        call = handlers["cloud_history_thumbnail"]
        payload = {"device_id": "device-entry", "task_id": 7, "file_path": str(target)}
        receipt = await call(SimpleNamespace(data=payload))
        assert (
            target.read_bytes() == image
            and receipt["sha256"] == hashlib.sha256(image).hexdigest()
            and receipt["content_type"] == "image/png"
        )
        assert "PRIVATE-TOKEN" not in repr(receipt)
        with pytest.raises(HomeAssistantError):
            await call(SimpleNamespace(data=payload))
        assert target.read_bytes() == image

    asyncio.run(run())


def test_history_offset_without_limit_and_selected_printer_filter(monkeypatch):
    async def run():
        loop = asyncio.get_running_loop()
        inventory = SimpleNamespace(members={"entry": object()}, cloud=object())
        coord = SimpleNamespace(
            inventory=inventory,
            get_model=lambda: SimpleNamespace(info=SimpleNamespace(serial="wanted")),
        )
        hass = SimpleNamespace(
            data={DOMAIN: {"entry": coord}},
            async_add_executor_job=lambda fn, *args: loop.run_in_executor(
                None, fn, *args
            ),
        )
        calls = []

        def page(_cloud, offset, limit):
            calls.append((offset, limit))
            return (
                {"total": 100, "hits": [{"id": 2, "deviceId": "other"}]},
                "time",
                None,
                False,
            )

        monkeypatch.setattr(
            "custom_components.bambu_lab.print_history_action.get_task_page", page
        )
        result = await async_handle_cloud_print_history(
            hass, {"entry_id": "entry", "offset": 50}
        )
        assert (
            calls == [(50, 50)]
            and result["tasks"] == []
            and result["next_offset"] == 51
            and result["exhausted"] is False
        )

    asyncio.run(run())


def test_cancelled_thumbnail_never_publishes_late_file(tmp_path, monkeypatch):
    import threading

    async def run():
        loop = asyncio.get_running_loop()
        handlers = {}
        cloud = SimpleNamespace(_auth_token="private")
        inventory = SimpleNamespace(members={"entry": object()}, cloud=cloud)
        coord = SimpleNamespace(
            inventory=inventory,
            get_model=lambda: SimpleNamespace(info=SimpleNamespace(serial="serial")),
        )
        hass = SimpleNamespace(
            data={DOMAIN: {"entry": coord}},
            config=SimpleNamespace(
                is_allowed_path=lambda p: (
                    __import__("pathlib").Path(p).parent == tmp_path
                )
            ),
            async_add_executor_job=lambda fn, *args: loop.run_in_executor(
                None, fn, *args
            ),
            services=SimpleNamespace(
                async_register=lambda domain, name, fn, **kw: handlers.update(
                    {name: fn}
                )
            ),
        )
        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()

        def thumbnail(*_):
            started.set()
            assert release.wait(2)
            finished.set()
            return {"bytes": b"image", "content_type": "image/png"}

        monkeypatch.setattr(
            "custom_components.bambu_lab.print_history_action.fetch_owned_thumbnail",
            thumbnail,
        )
        register_cloud_history_thumbnail(hass)
        target = tmp_path / "cancelled.png"
        task = asyncio.create_task(
            handlers["cloud_history_thumbnail"](
                SimpleNamespace(
                    data={
                        "device_id": "device-entry",
                        "task_id": 7,
                        "file_path": str(target),
                    }
                )
            )
        )
        assert await asyncio.to_thread(started.wait, 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        release.set()
        assert await asyncio.to_thread(finished.wait, 2)
        await asyncio.sleep(0.05)
        assert not target.exists()

    asyncio.run(run())
