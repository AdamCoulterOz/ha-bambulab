"""Home Assistant action boundary and atomic output tests."""

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("homeassistant")
from homeassistant.exceptions import HomeAssistantError

from custom_components.bambu_lab import remote_actions
from custom_components.bambu_lab.const import DOMAIN


class Services:
    def __init__(self):
        self.registered = {}

    def async_register(self, domain, name, func, **kwargs):
        self.registered[name] = func


def make_hass(tmp_path):
    cloud = object()
    inventory = SimpleNamespace(members={"entry": object()}, cloud=cloud)
    coord = SimpleNamespace(
        inventory=inventory,
        client=SimpleNamespace(_config={"signing_path": "/private/signing"}),
        get_model=lambda: SimpleNamespace(info=SimpleNamespace(serial="SERIAL")),
    )

    def executor(function, *args):
        return asyncio.get_running_loop().run_in_executor(None, function, *args)

    hass = SimpleNamespace(
        data={DOMAIN: {"entry": coord}},
        config=SimpleNamespace(is_allowed_path=lambda p: Path(p).parent == tmp_path),
        async_add_executor_job=executor,
        async_create_task=asyncio.create_task,
        services=Services(),
    )
    remote_actions.register_remote_actions(hass)
    return hass, inventory


@pytest.fixture(autouse=True)
def environment(monkeypatch):
    for k, v in {
        "BAMBU_TUTK_ENABLED": "true",
        "BAMBU_TUTK_OPERATION_LOCK_FILE": "/shared/lock",
    }.items():
        monkeypatch.setenv(k, v)


def test_actions_return_safe_results_and_never_overwrite(tmp_path, monkeypatch):
    async def run():
        hass, _ = make_hass(tmp_path)
        calls = []

        def fake(**kwargs):
            op = kwargs["operation"]
            calls.append(op)
            if op["operation"] == "list":
                return {
                    "kind": "list",
                    "files": [
                        {"name": "clip.mp4", "path": "/clip.mp4", "type": "video"}
                    ],
                }
            if op["operation"] == "camera":
                return {"kind": "camera", "bytes": b"\xff\xd8\xff\xd9"}
            return {
                "kind": "download",
                "bytes": b"video",
                "md5": "421b47ffd946ca083b65cd668c6b17e6",
            }

        monkeypatch.setattr(remote_actions, "run_remote", fake)

        async def call(name, **data):
            return await hass.services.registered[name](
                SimpleNamespace(
                    data={"device_id": "device-entry", "handy_os_version": "14", **data}
                )
            )

        image = tmp_path / "camera.jpg"
        receipt = await call("remote_camera_snapshot", file_path=str(image))
        assert (
            image.read_bytes() == b"\xff\xd8\xff\xd9"
            and receipt["content_type"] == "image/jpeg"
        )
        listing = await call("remote_list_files", kind="video")
        assert listing["files"][0]["path"] == "/clip.mp4"
        output = tmp_path / "clip.mp4"
        receipt = await call(
            "remote_download_file", path="/clip.mp4", file_path=str(output)
        )
        assert output.read_bytes() == b"video" and receipt["size_bytes"] == 5
        assert "base64" not in str(receipt) and "/private/token" not in str(receipt)
        with pytest.raises(HomeAssistantError):
            await call("remote_download_file", path="/clip.mp4", file_path=str(output))
        assert output.read_bytes() == b"video"
        with pytest.raises(HomeAssistantError):
            await call(
                "remote_download_file",
                path="/../secret",
                file_path=str(tmp_path / "other.mp4"),
            )
        assert len(calls) == 3

    asyncio.run(run())


def test_action_denies_unloaded_entry_and_unapproved_path(tmp_path, monkeypatch):
    async def run():
        hass, inventory = make_hass(tmp_path)
        monkeypatch.setattr(
            remote_actions,
            "run_remote",
            lambda **_: pytest.fail("remote operation invoked"),
        )
        call = hass.services.registered["remote_camera_snapshot"]
        with pytest.raises(HomeAssistantError):
            await call(
                SimpleNamespace(
                    data={
                        "device_id": "device-missing",
                        "handy_os_version": "14",
                        "file_path": str(tmp_path / "x.jpg"),
                    }
                )
            )
        with pytest.raises(HomeAssistantError):
            await call(
                SimpleNamespace(
                    data={
                        "device_id": "device-entry",
                        "handy_os_version": "14",
                        "file_path": "/not-allowed/x.jpg",
                    }
                )
            )
        inventory.members.clear()
        with pytest.raises(HomeAssistantError):
            await call(
                SimpleNamespace(
                    data={
                        "device_id": "device-entry",
                        "handy_os_version": "14",
                        "file_path": str(tmp_path / "x.jpg"),
                    }
                )
            )

    asyncio.run(run())


def test_real_executor_future_is_scheduled_once_and_awaited(tmp_path, monkeypatch):
    import threading

    async def run():
        hass, _ = make_hass(tmp_path)
        started = threading.Event()
        release = threading.Event()
        calls = []
        hass.async_create_task = lambda _: pytest.fail(
            "executor Future must not be wrapped as a coroutine"
        )

        def work(**kwargs):
            calls.append(kwargs["operation"])
            started.set()
            assert release.wait(3)
            return {"kind": "list", "files": []}

        monkeypatch.setattr(remote_actions, "run_remote", work)
        call = hass.services.registered["remote_list_files"]
        task = asyncio.create_task(
            call(
                SimpleNamespace(
                    data={
                        "device_id": "device-entry",
                        "handy_os_version": "14",
                        "kind": "model",
                    }
                )
            )
        )
        assert await asyncio.to_thread(started.wait, 2)
        assert not task.done() and len(calls) == 1
        release.set()
        assert await task == {"files": []}
        assert len(calls) == 1

    asyncio.run(run())


def test_timeout_cancellation_stops_late_file_publication(tmp_path, monkeypatch):
    import threading

    async def run():
        hass, _ = make_hass(tmp_path)
        started = threading.Event()
        release = threading.Event()
        futures = []
        executor = hass.async_add_executor_job

        def track(function, *args):
            future = executor(function, *args)
            futures.append(future)
            return future

        hass.async_add_executor_job = track

        def slow(**_):
            started.set()
            release.wait(3)
            return {"kind": "camera", "bytes": b"\xff\xd8\xff\xd9"}

        monkeypatch.setattr(remote_actions, "run_remote", slow)
        target = tmp_path / "cancelled.jpg"
        call = hass.services.registered["remote_camera_snapshot"]
        task = asyncio.create_task(
            call(
                SimpleNamespace(
                    data={
                        "device_id": "device-entry",
                        "handy_os_version": "14",
                        "file_path": str(target),
                    }
                )
            )
        )
        await asyncio.to_thread(started.wait, 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert len(futures) == 2 and not futures[-1].done()
        release.set()
        with pytest.raises(HomeAssistantError):
            await futures[-1]
        assert futures[-1].done() and not target.exists()

    asyncio.run(run())


def test_parent_path_swap_cannot_publish_outside_allowed_directory(
    tmp_path, monkeypatch
):

    allowed = tmp_path / "allowed"
    allowed.mkdir()
    moved = tmp_path / "moved"
    outside = tmp_path / "outside"
    outside.mkdir()
    original = remote_actions.os.link

    def swap(*args, **kwargs):
        allowed.rename(moved)
        allowed.symlink_to(outside, target_is_directory=True)
        return original(*args, **kwargs)

    monkeypatch.setattr(remote_actions.os, "link", swap)
    with pytest.raises((HomeAssistantError, OSError)):
        remote_actions._publish(
            allowed,
            "snapshot.jpg",
            b"image",
            __import__("threading").Event(),
            lambda: True,
            lambda _: True,
        )
    assert (
        not (outside / "snapshot.jpg").exists()
        and not (moved / "snapshot.jpg").exists()
    )


def test_new_remote_actions_upload_delete_archive_and_safety(tmp_path, monkeypatch):
    async def run():
        hass, _ = make_hass(tmp_path)
        calls = []
        source = tmp_path / "fixture.3mf"
        source.write_bytes(b"abc")

        def fake(**kw):
            op = kw["operation"]
            calls.append(op)
            if op["operation"] == "list":
                return {
                    "kind": "list",
                    "files": [{"path": "/userdata/model/a.3mf", "size": 3}],
                }
            if op["operation"] == "upload":
                return {
                    "kind": "upload",
                    "receipt": {
                        "status": "verified",
                        "operation": "upload",
                        "path": "generated.3mf",
                        "retryable": False,
                    },
                    "actual_path": "/userdata/model/generated.3mf",
                }
            if op.get("expected_size", 3) != 3:
                from custom_components.bambu_lab.pybambu.tutk_direct.mutations import (
                    MutationFailure,
                )

                raise MutationFailure(
                    {
                        "status": "not_sent",
                        "operation": "delete",
                        "path": op["path"],
                        "retryable": False,
                    }
                )
            return {
                "kind": "delete",
                "receipt": {
                    "status": "acknowledged",
                    "operation": "delete",
                    "path": op["path"],
                    "retryable": False,
                },
            }

        monkeypatch.setattr(remote_actions, "run_remote", fake)
        monkeypatch.setattr(
            remote_actions,
            "run_remote_archive",
            lambda **kw: {
                "entries": ["Metadata/a.xml", "Metadata/b.png"],
                "bytes": b"preview",
            },
        )

        async def call(name, **fields):
            return await hass.services.registered[name](
                SimpleNamespace(
                    data={
                        "device_id": "device-entry",
                        "handy_os_version": "14",
                        **fields,
                    }
                )
            )

        receipt = await call(
            "remote_upload_file",
            file_path=str(source),
            storage="emmc",
            allow_history_rotation=True,
        )
        assert (
            receipt["receipt"]["status"] == "verified" and calls[-1]["bytes"] == b"abc"
        )
        with pytest.raises(HomeAssistantError):
            await call(
                "remote_upload_file",
                file_path=str(source),
                storage="udisk",
                allow_history_rotation=True,
            )
        receipt = await call(
            "remote_delete_file",
            path="/userdata/model/a.3mf",
            kind="model",
            confirm=True,
            expected_size=3,
        )
        assert receipt["receipt"]["status"] == "acknowledged"
        before = len(calls)
        refused = await call(
            "remote_delete_file",
            path="/userdata/model/a.3mf",
            kind="model",
            confirm=True,
            expected_size=4,
        )
        assert refused["receipt"]["status"] == "not_sent" and len(calls) == before + 1
        page = await call(
            "remote_archive_members", path="/userdata/model/a.3mf", offset=0, limit=1
        )
        assert page == {"members": ["Metadata/a.xml"], "total": 2, "next_offset": 1}
        out = tmp_path / "member.xml"
        receipt = await call(
            "remote_archive_extract",
            path="/userdata/model/a.3mf",
            member="Metadata/a.xml",
            file_path=str(out),
        )
        assert out.read_bytes() == b"preview" and receipt["size_bytes"] == 7
        link = tmp_path / "link.3mf"
        link.symlink_to(source)
        with pytest.raises(HomeAssistantError):
            await call(
                "remote_upload_file",
                file_path=str(link),
                storage="emmc",
                allow_history_rotation=True,
            )

    asyncio.run(run())


def test_upload_rejects_source_authority_loss_before_mutation(tmp_path, monkeypatch):
    import threading

    source = tmp_path / "fixture.3mf"
    source.write_bytes(b"abc")
    calls = []
    original = remote_actions.os.read
    live = True

    def read_then_revoke(fd, count):
        nonlocal live
        data = original(fd, count)
        live = False
        return data

    monkeypatch.setattr(remote_actions.os, "read", read_then_revoke)
    with pytest.raises(HomeAssistantError):
        remote_actions._source(
            str(source),
            lambda p: Path(p).parent == tmp_path,
            threading.Event(),
            lambda: live,
        )
    assert not calls


def test_delete_does_not_switch_accounts_after_file_precheck(tmp_path, monkeypatch):
    async def run():
        hass, inventory = make_hass(tmp_path)
        cloud = SimpleNamespace(username="u_1", auth_token="first", _region="Other")
        inventory.cloud = cloud
        calls = []

        def fake(**kwargs):
            calls.append(kwargs["operation"])
            cloud.auth_token = "changed"
            return {
                "kind": "delete",
                "receipt": {
                    "status": "acknowledged",
                    "operation": "delete",
                    "path": "/x.3mf",
                    "retryable": False,
                },
            }

        monkeypatch.setattr(remote_actions, "run_remote", fake)
        result = await hass.services.registered["remote_delete_file"](
            SimpleNamespace(
                data={
                    "device_id": "device-entry",
                    "handy_os_version": "14",
                    "path": "/x.3mf",
                    "kind": "model",
                    "confirm": True,
                }
            )
        )
        assert result["receipt"]["status"] == "unknown" and [
            item["operation"] for item in calls
        ] == ["delete"]

    asyncio.run(run())


def test_upload_returns_unknown_receipt_without_retry(tmp_path, monkeypatch):
    from custom_components.bambu_lab.pybambu.tutk_direct.mutations import (
        MutationFailure,
    )

    async def run():
        hass, _ = make_hass(tmp_path)
        source = tmp_path / "file.3mf"
        source.write_bytes(b"abc")
        calls = []

        def fake(**kwargs):
            calls.append(kwargs)
            raise MutationFailure(
                {
                    "status": "unknown",
                    "operation": "upload",
                    "path": "unique.3mf",
                    "retryable": False,
                }
            )

        monkeypatch.setattr(remote_actions, "run_remote", fake)
        response = await hass.services.registered["remote_upload_file"](
            SimpleNamespace(
                data={
                    "device_id": "device-entry",
                    "handy_os_version": "14",
                    "file_path": str(source),
                    "storage": "emmc",
                    "allow_history_rotation": True,
                }
            )
        )
        assert (
            response["receipt"]["status"] == "unknown"
            and response["receipt"]["retryable"] is False
            and len(calls) == 1
        )

    asyncio.run(run())
