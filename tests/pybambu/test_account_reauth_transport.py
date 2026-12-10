"""Cloud token adoption never disturbs an independent local monitor."""

import threading
from types import SimpleNamespace
from unittest.mock import Mock

from pybambu.bambu_client import BambuClient


def client():
    obj = object.__new__(BambuClient)
    obj._username = "u_123"
    obj._signing_lock = threading.RLock()
    obj._signing_shutdown = False
    obj._signed_publications_active = 0
    obj._publication_activity_lock = threading.Lock()
    obj._account_reauth_pending = False
    obj._transport_retired = False
    obj._monitor_retired_event = threading.Event()
    obj._writer_retired_event = threading.Event()
    obj._config = {}
    obj.bambu_cloud = SimpleNamespace(_auth_token="old")
    obj._local_mqtt = True
    obj._monitor_transport = "local"
    obj._signed_write_transport = "cloud"
    obj.client = object()
    obj._connect_generation = 4
    obj._writer_channel = object()
    obj._writer_ready = True
    obj._writer_connack = True
    obj._writer_generation = 8
    obj.command_signer = SimpleNamespace(reset_session=Mock())
    obj._stop_command_channel = Mock()
    obj._start_command_channel = Mock(return_value=True)
    return obj


def test_local_monitor_preserved_and_writer_replaced_after_settlement():
    obj = client()
    monitor = obj.client
    old = obj._writer_channel
    obj._signed_publications_active = 1
    assert (
        obj.apply_cloud_account_token("u_123", "new") == "deferred"
        and obj.bambu_cloud._auth_token == "old"
    )
    obj._signed_publications_active = 0
    assert obj.apply_cloud_account_token("u_123", "new") == "updated"
    assert obj.client is monitor and obj.bambu_cloud._auth_token == "new"
    obj._stop_command_channel.assert_called_once_with(old)
    obj._start_command_channel.assert_called_once_with(4, monitor)


def test_account_mismatch_and_cloud_monitor_are_explicit():
    obj = client()
    assert obj.apply_cloud_account_token("u_999", "new") == "identity_changed"
    assert obj.bambu_cloud._auth_token == "old"
    obj._local_mqtt = False
    assert obj.apply_cloud_account_token("u_123", "new") == "monitor_restart_required"
    obj._stop_command_channel.assert_not_called()


def test_refresh_reservation_blocks_until_publication_settles():
    obj = client()
    obj._signed_publications_active = 1
    assert not obj.reserve_account_token_rotation()
    obj._signed_publications_active = 0
    assert obj.reserve_account_token_rotation() and obj._account_reauth_pending
    assert not obj.reserve_account_token_rotation()
    obj.cancel_account_token_rotation()
    assert not obj._account_reauth_pending


def test_retired_transport_never_reserves_or_applies_new_authority():
    obj = client()
    obj._writer_retired_event.set()
    assert not obj.reserve_account_token_rotation()
    assert obj.apply_cloud_account_token("u_123", "new") == "human_recovery_required"
    assert obj.bambu_cloud._auth_token == "old"


def test_uncertain_exchange_fences_cloud_authority_without_touching_local_monitor():
    obj = client()
    monitor = obj.client
    obj.fence_uncertain_account()
    assert obj.client is monitor and obj._account_reauth_pending
    assert (
        obj._auth_token
        == obj._config["auth_token"]
        == obj.bambu_cloud._auth_token
        == ""
    )


def test_connect_during_refresh_preserves_handoff_gate():
    import asyncio
    from unittest.mock import AsyncMock, patch

    obj = BambuClient(
        dict(
            host="192.0.2.1",
            access_code="code",
            serial="SERIAL",
            username="u_123",
            auth_token="token",
            region="Other",
            device_type="X2D",
            enable_signed_controls=True,
            local_mqtt=True,
            signed_write_transport="cloud",
        )
    )
    obj.setup_tls = Mock()
    obj.probe_remote_media_sources = Mock()
    obj._start_command_channel = Mock(return_value=True)
    obj.get_device().print_job.async_prune_print_history_files = AsyncMock()
    obj.get_device().print_job.async_prune_timelapse_files = AsyncMock()
    assert obj.reserve_account_token_rotation()
    with (
        patch("pybambu.bambu_client.mqtt.Client"),
        patch("pybambu.bambu_client.MqttThread"),
    ):
        asyncio.run(obj.connect(lambda _: None))
    assert obj._account_reauth_pending and not obj._writer_available()


def test_local_signed_writer_survives_cloud_account_fencing():
    obj = BambuClient(
        dict(
            host="192.0.2.1",
            access_code="code",
            serial="SERIAL",
            username="u_123",
            auth_token="token",
            region="Other",
            device_type="X2D",
            enable_signed_controls=True,
            local_mqtt=True,
            signed_write_transport="local",
        )
    )
    obj.client = Mock()
    obj._writer_ready = True
    obj.command_signer = SimpleNamespace(configured=True, ready=True)
    obj.fence_uncertain_account()
    assert obj.signed_controls_enabled and obj.signed_controls_ready
    assert not obj.cloud_account_authorized
