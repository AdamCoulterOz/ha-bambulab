"""Selected writer and monitor sessions remain independent."""

from unittest.mock import MagicMock

import pytest
from pybambu.bambu_client import BambuClient


def make_client(monitor="local", writer="cloud", **overrides):
    config = dict(
        host="192.0.2.1",
        access_code="code",
        serial="SERIAL",
        username="user",
        auth_token="token",
        region="Other",
        device_type="X2D",
        enable_signed_controls=True,
        local_mqtt=monitor == "local",
        signed_write_transport=writer,
    )
    config.update(overrides)
    client = BambuClient(config)
    client.client = MagicMock()
    client.client.publish.return_value.rc = 0
    client.command_signer = MagicMock()
    client.command_signer.configured = True
    client.command_signer.ready = True
    client.command_signer.status.return_value = {
        "reason": "ready",
        "configured": True,
        "ready": True,
    }
    client.command_signer.sign_print_command.return_value = "signed"
    if monitor != writer and writer in ("local", "cloud"):
        client._writer_channel = MagicMock()
        client._writer_channel.client.publish.return_value.rc = 0
    return client


@pytest.mark.parametrize(
    "monitor,writer",
    [("local", "cloud"), ("local", "local"), ("cloud", "cloud"), ("cloud", "local")],
)
def test_selected_channel_requires_suback_and_keeps_monitor_for_info(monitor, writer):
    client = make_client(monitor, writer)
    source = client if monitor == writer else client._writer_channel
    client._writer_connected(source, 1, True)
    assert not client.publish({"print": {"command": "pause"}})
    client.command_signer.sign_print_command.assert_not_called()
    client.command_signer.ready = False
    client.command_signer.build_provision_message.return_value = {
        "security": {"command": "app_cert_install"}
    }
    client._writer_subscribed(source, 1, True)
    target = client.client if source is client else source.client
    assert target.publish.call_count == 1
    client.command_signer.ready = True
    assert client.publish({"print": {"command": "pause"}})
    assert target.publish.call_args.args[1] == "signed"
    assert client.publish({"info": {"command": "get_version"}})
    assert "get_version" in client.client.publish.call_args.args[1]


def test_missing_credentials_or_invalid_choice_blocks_and_reports():
    for overrides in (
        {"auth_token": ""},
        {"region": ""},
        {"signed_write_transport": "invalid"},
    ):
        client = make_client(**overrides)
        client._writer_ready = True
        assert not client.signed_controls_configured
        assert client.signing_status()["reason"] == "transport_unavailable"
        assert not client.publish({"print": {"command": "pause"}})
        client.client.publish.assert_not_called()


def test_monitor_disconnect_does_not_reset_dedicated_writer_and_stale_generation_ignored():
    client = make_client()
    channel = client._writer_channel
    client._writer_connected(channel, 1, True)
    client._writer_ready = True
    client.command_signer.reset_session.reset_mock()
    client._on_disconnect()
    client.command_signer.reset_session.assert_not_called()
    client._writer_disconnected(channel, 1)
    client._writer_connected(channel, 2, True)
    client._writer_ready = True
    client.command_signer.reset_session.reset_mock()
    client._writer_disconnected(channel, 1)
    client._writer_message(channel, 1, b'{"security":{"command":"app_cert_install"}}')
    client.command_signer.reset_session.assert_not_called()
    client.command_signer.handle_security_report.assert_not_called()
    assert client._writer_ready


def test_shutdown_stops_writer_outside_owner_lock():
    client = make_client()
    channel = client._writer_channel

    def stop():
        import threading

        acquired = []

        def probe():
            with client._signing_lock:
                acquired.append(True)

        thread = threading.Thread(target=probe)
        thread.start()
        thread.join(2)
        assert acquired == [True]

    channel.stop.side_effect = stop
    client.disconnect()
    channel.stop.assert_called_once()
    assert not client.signed_controls_ready


def test_monitor_security_cannot_change_dedicated_writer_session():
    import json
    from types import SimpleNamespace

    client = make_client()
    channel = client._writer_channel
    client._writer_connected(channel, 1, True)
    client._writer_ready = True
    client._loaded_slicer_settings = True
    client._on_device_confirmed = MagicMock()
    report = {"security": {"command": "app_cert_install", "sequence_id": "1"}}
    client.on_message(
        client.client,
        None,
        SimpleNamespace(
            topic="device/SERIAL/report", payload=json.dumps(report).encode()
        ),
    )
    client.command_signer.handle_security_report.assert_not_called()
    client._writer_message(channel, 1, json.dumps(report).encode())
    client.command_signer.handle_security_report.assert_called_once()


def test_failed_handshake_and_reconnect_never_replay():
    client = make_client()
    channel = client._writer_channel
    client._writer_connected(channel, 1, False)
    client._writer_subscribed(channel, 1, True)
    assert not client.publish({"print": {"command": "pause"}})
    client._writer_connected(channel, 2, True)
    client._writer_subscribed(channel, 2, False)
    assert not client.publish({"print": {"command": "pause"}})
    channel.client.publish.assert_not_called()
    client.command_signer.sign_print_command.assert_not_called()


@pytest.mark.parametrize(
    "overrides", [{"signed_write_transport": "invalid"}, {"auth_token": ""}]
)
def test_disable_during_reload_never_downgrades_expanded_controls(overrides):
    client = make_client(**overrides)
    client.get_device().print_fun._encryption_enabled = False
    client.disable_signing()
    assert client.command_authorization_required
    assert not client.publish({"print": {"command": "pause"}})
    client.client.publish.assert_not_called()
    if client._writer_channel is not None:
        client._writer_channel.client.publish.assert_not_called()


def test_dedicated_startup_runs_off_event_loop():
    import asyncio
    import threading
    from unittest.mock import AsyncMock, patch

    client = make_client()
    client._writer_channel = None
    client.setup_tls = MagicMock()
    client.probe_remote_media_sources = MagicMock()
    client.get_device().print_job.async_prune_print_history_files = AsyncMock()
    client.get_device().print_job.async_prune_timelapse_files = AsyncMock()
    seen = []
    event_loop_thread = threading.get_ident()

    class Transport:
        def __init__(self, owner, mode):
            seen.append(("construct", threading.get_ident()))

        def start(self):
            seen.append(("start", threading.get_ident()))

        def stop(self):
            seen.append(("stop", threading.get_ident()))

    with (
        patch("pybambu.bambu_client.mqtt.Client"),
        patch("pybambu.bambu_client.MqttThread"),
        patch("pybambu.bambu_client.PahoCommandTransport", Transport),
    ):
        asyncio.run(client.connect(lambda event: None))
    assert [name for name, _ in seen] == ["construct", "start"]
    assert all(thread != event_loop_thread for _, thread in seen)
    assert client._writer_channel is not None


@pytest.mark.parametrize("outcome", ["cancel", "fail"])
def test_writer_startup_cancellation_and_failure_clean_up(outcome):
    import asyncio
    import threading
    from unittest.mock import AsyncMock, patch

    client = make_client()
    client._writer_channel = None
    client.setup_tls = MagicMock()
    client.probe_remote_media_sources = MagicMock()
    client.get_device().print_job.async_prune_print_history_files = AsyncMock()
    client.get_device().print_job.async_prune_timelapse_files = AsyncMock()
    entered, release = threading.Event(), threading.Event()
    stopped = []

    class Transport:
        def __init__(self, owner, mode):
            self.owner = owner

        def start(self):
            assert self.owner._writer_channel is self
            entered.set()
            assert release.wait(5)
            if outcome == "fail":
                raise RuntimeError("private token")

        def stop(self):
            stopped.append(True)

    async def run():
        task = asyncio.create_task(client.connect(lambda event: None))
        assert await asyncio.to_thread(entered.wait, 5)
        if outcome == "cancel":
            task.cancel()
        release.set()
        if outcome == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            await task

    with (
        patch("pybambu.bambu_client.mqtt.Client"),
        patch("pybambu.bambu_client.MqttThread"),
        patch("pybambu.bambu_client.PahoCommandTransport", Transport),
    ):
        asyncio.run(run())
    assert stopped == [True]
    assert client._writer_channel is None
    assert not client._writer_ready


def test_real_command_channel_tls_and_start_run_off_event_loop():
    import asyncio
    import threading
    from unittest.mock import AsyncMock, patch

    client = make_client()
    client._writer_channel = None
    client.setup_tls = MagicMock()
    client.probe_remote_media_sources = MagicMock()
    client.get_device().print_job.async_prune_print_history_files = AsyncMock()
    client.get_device().print_job.async_prune_timelapse_files = AsyncMock()
    monitor, writer = MagicMock(), MagicMock()
    seen = []
    writer.tls_set.side_effect = lambda: seen.append(("tls", threading.get_ident()))
    writer.connect_async.side_effect = lambda *a, **kw: seen.append(
        ("connect", threading.get_ident())
    )
    writer.loop_start.side_effect = lambda: seen.append(
        ("loop_start", threading.get_ident())
    )
    event_loop_thread = threading.get_ident()
    with (
        patch("pybambu.bambu_client.mqtt.Client", side_effect=[monitor, writer]),
        patch("pybambu.bambu_client.MqttThread"),
    ):
        asyncio.run(client.connect(lambda event: None))
    assert [name for name, _ in seen] == ["tls", "connect", "loop_start"]
    assert all(thread != event_loop_thread for _, thread in seen)


def test_cancel_during_writer_construction_stops_unstarted_channel():
    import asyncio
    import threading
    from unittest.mock import AsyncMock, patch

    client = make_client()
    client._writer_channel = None
    client.setup_tls = MagicMock()
    client.probe_remote_media_sources = MagicMock()
    client.get_device().print_job.async_prune_print_history_files = AsyncMock()
    client.get_device().print_job.async_prune_timelapse_files = AsyncMock()
    entered, release, stopped = threading.Event(), threading.Event(), []

    class Transport:
        def __init__(self, owner, mode):
            entered.set()
            assert release.wait(5)

        def start(self):
            pytest.fail("cancelled channel was started")

        def stop(self):
            stopped.append(True)

    async def run():
        task = asyncio.create_task(client.connect(lambda event: None))
        assert await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        # Give cancellation a turn to revoke authority before construction finishes.
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    with (
        patch("pybambu.bambu_client.mqtt.Client"),
        patch("pybambu.bambu_client.MqttThread"),
        patch("pybambu.bambu_client.PahoCommandTransport", Transport),
    ):
        asyncio.run(run())
    assert stopped == [True]
    assert client._writer_channel is None


def test_disconnect_during_writer_construction_never_starts_monitor():
    import asyncio
    import threading
    from unittest.mock import AsyncMock, patch

    client = make_client()
    client._writer_channel = None
    client.setup_tls = MagicMock()
    client.probe_remote_media_sources = MagicMock()
    client.get_device().print_job.async_prune_print_history_files = AsyncMock()
    client.get_device().print_job.async_prune_timelapse_files = AsyncMock()
    entered, release, stopped = threading.Event(), threading.Event(), []

    class Transport:
        def __init__(self, owner, mode):
            entered.set()
            assert release.wait(5)

        def start(self):
            pytest.fail("writer started after disconnect")

        def stop(self):
            stopped.append(True)

    async def run(listener):
        task = asyncio.create_task(client.connect(lambda event: None))
        assert await asyncio.to_thread(entered.wait, 5)
        client.disconnect()
        release.set()
        await task
        listener.assert_not_called()

    with (
        patch("pybambu.bambu_client.mqtt.Client"),
        patch("pybambu.bambu_client.MqttThread") as listener,
        patch("pybambu.bambu_client.PahoCommandTransport", Transport),
    ):
        asyncio.run(run(listener))
    assert stopped == [True]
    assert client.client is None and client._signing_shutdown


def test_replaced_setup_cannot_start_stale_monitor():
    import asyncio
    import threading
    from unittest.mock import AsyncMock, patch

    client = make_client()
    client._writer_channel = None
    client.setup_tls = MagicMock()
    client.probe_remote_media_sources = MagicMock()
    client.get_device().print_job.async_prune_print_history_files = AsyncMock()
    client.get_device().print_job.async_prune_timelapse_files = AsyncMock()
    entered, release = threading.Event(), threading.Event()
    instances = []

    class Transport:
        def __init__(self, owner, mode):
            self.number = len(instances)
            instances.append(self)
            if self.number == 0:
                entered.set()
                assert release.wait(5)

        def start(self):
            assert self.number == 1

        def stop(self):
            pass

    async def run(listener):
        first = asyncio.create_task(client.connect(lambda event: None))
        assert await asyncio.to_thread(entered.wait, 5)
        second = asyncio.create_task(client.connect(lambda event: None))
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(first, second)
        listener.assert_called_once_with(client)
        listener.return_value.start.assert_called_once()

    with (
        patch("pybambu.bambu_client.mqtt.Client"),
        patch("pybambu.bambu_client.MqttThread") as listener,
        patch("pybambu.bambu_client.PahoCommandTransport", Transport),
    ):
        asyncio.run(run(listener))
