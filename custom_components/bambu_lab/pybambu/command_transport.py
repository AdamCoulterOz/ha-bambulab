# SPDX-License-Identifier: MIT
"""Small MQTT channel dedicated to signed commands and their session reports."""

from __future__ import annotations

import uuid

import paho.mqtt.client as mqtt

from .const import LOGGER


class PahoCommandTransport:
    """No printer model, telemetry processing, or cloud HTTP dependencies."""

    def __init__(self, owner, mode):
        self.owner = owner
        self.mode = mode
        self.generation = 0
        self.mid = None
        self.client = mqtt.Client(
            client_id=f"ha-bambulab-command-{uuid.uuid4()}",
            protocol=mqtt.MQTTv311,
            clean_session=True,
        )
        self.client.on_connect = self.on_connect
        self.client.on_subscribe = self.on_subscribe
        self.client.on_disconnect = self.on_disconnect
        self.client.on_message = self.on_message
        self.client.reconnect_delay_set(min_delay=1, max_delay=30)
        if mode == "local":
            self.client.tls_set_context(owner.local_tls_context)
            if owner._disable_ssl_verify:
                self.client.tls_insecure_set(True)
            self.client.username_pw_set("bblp", password=owner._access_code)
            self.host = owner.host
        else:
            self.client.tls_set()
            self.client.username_pw_set(owner._username, password=owner._auth_token)
            self.host = owner.bambu_cloud.cloud_mqtt_host

    def start(self):
        self.client.connect_async(self.host, 8883, keepalive=30)
        self.client.loop_start()

    def stop(self):
        # Never called while the owner's signing lock is held.
        try:
            self.client.disconnect()
            self.client.loop_stop()
        except Exception as error:
            LOGGER.warning("Command channel shutdown failed (%s)", type(error).__name__)

    def on_connect(self, client, userdata, flags, result_code, properties=None):
        if client is not self.client:
            return
        self.generation += 1
        generation = self.generation
        self.mid = None
        self.owner._writer_connected(self, generation, result_code == 0)
        if result_code != 0:
            return
        try:
            rc, mid = client.subscribe(f"device/{self.owner._serial}/report")
            if rc == 0:
                self.mid = mid
            else:
                self.owner._writer_subscribed(self, generation, False)
        except Exception as error:
            LOGGER.warning(
                "Command channel subscribe failed (%s)", type(error).__name__
            )
            self.owner._writer_subscribed(self, generation, False)

    def on_subscribe(self, client, userdata, mid, granted_qos, properties=None):
        if client is not self.client or mid != self.mid:
            return
        self.mid = None
        success = bool(granted_qos) and all(
            int(code) in (0, 1, 2) for code in granted_qos
        )
        self.owner._writer_subscribed(self, self.generation, success)

    def on_disconnect(self, client, userdata, result_code, properties=None):
        if client is not self.client:
            return
        self.mid = None
        self.owner._writer_disconnected(self, self.generation)

    def on_message(self, client, userdata, message):
        if (
            client is self.client
            and message.topic == f"device/{self.owner._serial}/report"
        ):
            self.owner._writer_message(self, self.generation, message.payload)
