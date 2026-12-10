"""Dedicated writer setup and MQTT handshake without a broker."""

from unittest.mock import MagicMock, patch

from pybambu.command_transport import PahoCommandTransport
from pybambu.signing_policy import resolve_signed_write_transport, signing_scope


def test_policy_preserves_monitor_default_and_explicit_invalid_fails_closed():
    assert resolve_signed_write_transport({}) == "cloud"
    assert resolve_signed_write_transport({"local_mqtt": True}) == "local"
    assert (
        resolve_signed_write_transport(
            {"signed_write_transport": "cloud", "local_mqtt": True}
        )
        == "cloud"
    )
    assert resolve_signed_write_transport({"signed_write_transport": "broken"}) is None
    assert (
        signing_scope(
            {"enable_signed_controls": True, "device_type": "X2D", "local_mqtt": True}
        )
        == "controls"
    )
    assert (
        signing_scope(
            {"enable_signed_fans": True, "device_type": "X1C", "local_mqtt": True}
        )
        == "fans"
    )


def test_writer_tls_auth_routing():
    owner = MagicMock()
    owner.host = "192.0.2.1"
    owner._access_code = "access"
    owner._username = "user"
    owner._auth_token = "token"
    owner._disable_ssl_verify = True
    with patch("pybambu.command_transport.mqtt.Client") as factory:
        cloud = PahoCommandTransport(owner, "cloud")
        cloud.client.tls_set.assert_called_once_with()
        cloud.client.tls_insecure_set.assert_not_called()
        cloud.client.username_pw_set.assert_called_once_with("user", password="token")
        factory.reset_mock()
        local = PahoCommandTransport(owner, "local")
        local.client.tls_set_context.assert_called_once_with(owner.local_tls_context)
        local.client.tls_insecure_set.assert_called_once_with(True)
        local.client.username_pw_set.assert_called_once_with("bblp", password="access")


def test_suback_required_and_wrong_topic_ignored():
    owner = MagicMock()
    owner._serial = "SERIAL"
    with patch("pybambu.command_transport.mqtt.Client"):
        channel = PahoCommandTransport(owner, "cloud")
    channel.client.subscribe.return_value = (0, 17)
    channel.on_connect(channel.client, None, {}, 0)
    owner._writer_connected.assert_called_once_with(channel, 1, True)
    owner._writer_subscribed.assert_not_called()
    channel.on_subscribe(channel.client, None, 99, [0])
    owner._writer_subscribed.assert_not_called()
    channel.on_subscribe(channel.client, None, 17, [128])
    owner._writer_subscribed.assert_called_once_with(channel, 1, False)
    message = MagicMock(topic="device/OTHER/report", payload=b"{}")
    channel.on_message(channel.client, None, message)
    owner._writer_message.assert_not_called()


def test_subscribe_rejection_notifies_without_provisioning():
    owner = MagicMock()
    with patch("pybambu.command_transport.mqtt.Client"):
        channel = PahoCommandTransport(owner, "cloud")
    channel.client.subscribe.return_value = (4, None)
    channel.on_connect(channel.client, None, {}, 0)
    owner._writer_subscribed.assert_called_once_with(channel, 1, False)
