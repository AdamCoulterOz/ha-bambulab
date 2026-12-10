from __future__ import annotations

import asyncio
import ftplib
import functools
import json
import logging
import math
import os
import queue
import re
import socket
import ssl
import struct
import threading
import time
import uuid
from collections.abc import Mapping
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import paho.mqtt.client as mqtt

from .bambu_cloud import BambuCloud
from .command_transport import PahoCommandTransport
from .commands import (
    GET_VERSION,
    PUSH_ALL,
    START_PUSH,
)
from .const import (
    LOGGER,
    FansEnum,
    Features,
    Printers,
)
from .delivery import ProjectPreflight, PublishReceipt, freeze
from .mock_mqtt_client import MockMQTTClient
from .models import Device, SlicerSettings
from .signing import CommandSigner, CommandSigningError
from .signing_policy import resolve_signed_write_transport, signing_scope
from .utils import fan_percentage_to_gcode, safe_json_loads

# Exact product aliases observed in device reports; unknown names never match.
_PROJECT_MODEL_ALIASES = {"X1CARBON": "X1C"}
_PROJECT_MODELS = frozenset(printer.value for printer in Printers)


def _normalize_project_model(value):
    if not isinstance(value, str):
        return None
    normalized = re.sub(r"[^A-Z0-9]", "", value.upper()).removeprefix("BAMBULAB")
    normalized = _PROJECT_MODEL_ALIASES.get(normalized, normalized)
    return normalized if normalized in _PROJECT_MODELS else None


def _has_project_virtual_trays(value):
    if not isinstance(value, tuple) or not value:
        return False
    ids = []
    for item in value:
        if not isinstance(item, Mapping):
            return False
        tray_id = item.get("id")
        if type(tray_id) is int:
            tray_id = str(tray_id)
        if tray_id not in ("254", "255"):
            return False
        ids.append(tray_id)
    return len(ids) == len(set(ids))


class WatchdogThread(threading.Thread):

    def __init__(self, client):
        self._client = client
        self._watchdog_fired = False
        self._stop_event = threading.Event()
        self._last_received_data = time.time()
        super().__init__()
        self.daemon = True

    def stop(self):
        self._stop_event.set()

    def received_data(self):
        self._last_received_data = time.time()

    def run(self):
        self.setName(f"{self._client._device.info.device_type}-Watchdog-{threading.get_native_id()}")
        LOGGER.debug("Watchdog thread started.")

        WATCHDOG_TIMER = 60
        while not self._stop_event.is_set():
            # Wait out the remainder of the watchdog delay or 1s, whichever is higher.
            interval = time.time() - self._last_received_data
            wait_time = max(1, WATCHDOG_TIMER - interval)
            if self._stop_event.wait(wait_time):
                # Stop event has been set. Exit thread.
                break
            interval = time.time() - self._last_received_data
            if not self._watchdog_fired and (interval > WATCHDOG_TIMER):
                LOGGER.debug(f"Watchdog fired. No data received for {math.floor(interval)} seconds for {self._client._serial}.")
                self._watchdog_fired = True
                self._client._on_watchdog_fired()
            elif interval < WATCHDOG_TIMER:
                self._watchdog_fired = False

        LOGGER.debug("Watchdog thread exited.")


# Seconds to wait for a child thread to exit. Disconnect handling runs on paho's network
# thread, so waiting indefinitely would also stop paho from reconnecting.
THREAD_STOP_TIMEOUT = 5
# Without a timeout, connecting to a host that silently drops packets can block for minutes.
CHAMBER_CONNECT_TIMEOUT = 10
# Seconds a dropped connection gets to come back before the printer is reported offline. Long enough
# for paho's first three reconnect attempts, about 1, 3 and 7 seconds after the drop.
OFFLINE_GRACE_PERIOD = 10
# Frames normally arrive every second or two. If the printer drops off without closing the
# connection, reads just report that no data is ready forever, so reconnect after this long.
CHAMBER_STALL_TIMEOUT = 30
# Consecutive failed connects before slowing down the retries and no longer logging each one.
CHAMBER_FAST_CONNECT_ATTEMPTS = 12
CHAMBER_SLOW_RETRY_INTERVAL = 60
# Seconds between MQTT connects while the printer's hostname doesn't resolve, e.g. because the router
# forgets it while the printer is off. Doubles after each failure up to the maximum.
MQTT_DNS_RETRY_MIN_DELAY = 5
MQTT_DNS_RETRY_MAX_DELAY = 60


def _stop_thread(thread: threading.Thread, name: str) -> None:
    """Ask a child thread to stop and wait for it, but never indefinitely."""
    thread.stop()
    if thread is threading.current_thread():
        return
    thread.join(timeout=THREAD_STOP_TIMEOUT)
    if thread.is_alive():
        LOGGER.warning(f"{name} thread did not stop within {THREAD_STOP_TIMEOUT} seconds. Continuing without it.")


class ChamberImageThread(threading.Thread):
    def __init__(self, client: BambuClient):
        self._client = client
        self._stop_event = threading.Event()
        super().__init__()
        self.daemon = True

    def stop(self):
        self._stop_event.set()

    def run(self):
        self.setName(f"{self._client._device.info.device_type}-Chamber-{threading.get_native_id()}")
        LOGGER.debug("Chamber image thread started.")

        auth_data = bytearray()

        username = 'bblp'
        access_code = self._client._access_code
        hostname = self._client._device.info.ip_address
        port = 6000
        connect_attempts = 0

        def log_failure(message: str) -> None:
            retrying_slowly = connect_attempts > CHAMBER_FAST_CONNECT_ATTEMPTS
            LOGGER.log(logging.DEBUG if retrying_slowly else logging.ERROR, message)

        auth_data += struct.pack("<I", 0x40)   # '@'\0\0\0
        auth_data += struct.pack("<I", 0x3000) # \0'0'\0\0
        auth_data += struct.pack("<I", 0)      # \0\0\0\0
        auth_data += struct.pack("<I", 0)      # \0\0\0\0
        for i in range(0, len(username)):
            auth_data += struct.pack("<c", username[i].encode('ascii'))
        for i in range(0, 32 - len(username)):
            auth_data += struct.pack("<x")
        for i in range(0, len(access_code)):
            auth_data += struct.pack("<c", access_code[i].encode('ascii'))
        for i in range(0, 32 - len(access_code)):
            auth_data += struct.pack("<x")

        ctx = self._client.local_tls_context

        jpeg_start = bytearray([0xff, 0xd8, 0xff, 0xe0])
        jpeg_end = bytearray([0xff, 0xd9])

        read_chunk_size = 4096 # 4096 is the max we'll get even if we increase this.

        # Payload format for each image is:
        # 16 byte header:
        #   Bytes 0:3   = little endian payload size for the jpeg image (does not include this header).
        #   Bytes 4:7   = 0x00000000
        #   Bytes 8:11  = 0x00000001
        #   Bytes 12:15 = 0x00000000
        # These first 16 bytes are always delivered by themselves.
        #
        # Bytes 16:19                       = jpeg_start magic bytes
        # Bytes 20:payload_size-2           = jpeg image bytes
        # Bytes payload_size-2:payload_size = jpeg_end magic bytes
        #
        # Further attempts to receive data will get SSLWantReadError until a new image is ready (1-2 seconds later)
        while not self._stop_event.is_set():
            if connect_attempts >= CHAMBER_FAST_CONNECT_ATTEMPTS:
                # Never give up. Nothing restarts this thread while MQTT stays connected.
                if self._stop_event.wait(CHAMBER_SLOW_RETRY_INTERVAL):
                    break
            connect_attempts += 1
            sslSock = None
            try:
                with socket.create_connection((hostname, port), timeout=CHAMBER_CONNECT_TIMEOUT) as sock:
                    try:
                        sslSock = ctx.wrap_socket(sock, server_hostname=hostname)
                        sslSock.write(auth_data)
                        img = None
                        payload_size = 0

                        status = sslSock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                        LOGGER.debug(f"SOCKET STATUS: {status}")
                        if status != 0:
                            log_failure(f"Socket error: {status}")
                    except socket.error as e:
                        log_failure(f"Socket error: {e}")
                        # Sleep to allow printer to stabilize during boot when it may fail these connection attempts repeatedly.
                        if self._stop_event.wait(1):
                            break
                        continue

                    sslSock.setblocking(False)
                    last_data_time = time.monotonic()
                    while not self._stop_event.is_set():
                        try:
                            dr = sslSock.recv(read_chunk_size)
                            last_data_time = time.monotonic()
                        except ssl.SSLWantReadError:
                            if time.monotonic() - last_data_time > CHAMBER_STALL_TIMEOUT:
                                if connect_attempts == 0:
                                    LOGGER.warning(f"No chamber image data received for {CHAMBER_STALL_TIMEOUT} seconds, reconnecting.")
                                raise TimeoutError("Chamber image connection stalled")
                            if self._stop_event.wait(1):
                                break
                            continue

                        if img is not None and len(dr) > 0:
                            img += dr
                            if len(img) > payload_size:
                                # We got more data than we expected.
                                LOGGER.error(f"Unexpected image payload received: {len(img)} > {payload_size}")
                                # Reset buffer
                                img = None
                            elif len(img) == payload_size:
                                # We should have the full image now.
                                if img[:4] != jpeg_start:
                                    LOGGER.error("JPEG start magic bytes missing.")
                                elif img[-2:] != jpeg_end:
                                    LOGGER.error("JPEG end magic bytes missing.")
                                else:
                                    # Content is as expected. Send it.
                                    self._client.on_jpeg_received(img)

                                # Reset buffer
                                img = None
                            # else:
                            # Otherwise we need to continue looping without reseting the buffer to receive the remaining data
                            # and without delaying.

                        elif len(dr) == 16:
                            # We got the header bytes. Get the expected payload size from it and create the image buffer bytearray.
                            # Reset connect_attempts now we know the connect was successful.
                            connect_attempts = 0
                            img = bytearray()
                            payload_size = int.from_bytes(dr[0:3], byteorder='little')

                        elif len(dr) == 0:
                            # This occurs if the wrong access code was provided.
                            log_failure("Chamber image connection rejected by the printer. Check provided access code and IP address.")
                            raise RuntimeError("Received no data unexpectedly.")

                        else:
                            log_failure(f"UNEXPECTED DATA RECEIVED: {len(dr)}")
                            raise RuntimeError(f"Unexpected data chunk size received: {len(dr)}")

            except OSError as e:
                if e.errno == 113 or isinstance(e, TimeoutError):
                    LOGGER.debug(f"Host is unreachable: {e}")
                else:
                    log_failure("Chamber Image thread outer exception occurred:")
                    log_failure(f"Exception. Type: {type(e)} Args: {e}")
                if not self._stop_event.is_set():
                    time.sleep(2)  # Avoid a tight loop if this is a persistent error.

            except Exception as e:
                log_failure("Chamber Image thread exception occurred:")
                log_failure(f"Exception. Type: {type(e)} Args: {e}")
                if not self._stop_event.is_set():
                    time.sleep(2)  # Avoid a tight loop if this is a persistent error.

            finally:
                # wrap_socket() takes over the socket, so the with block does not close it.
                # Release it before retrying as the printer limits the number of viewers.
                if sslSock is not None:
                    sslSock.close()

        LOGGER.debug("Chamber image thread exited.")


class MqttThread(threading.Thread):
    def __init__(self, client):
        self._client = client
        self._stop_event = threading.Event()
        super().__init__()
        self.daemon = True

    def stop(self):
        self._stop_event.set()

    def run(self):
        self.setName(f"{self._client._device.info.device_type}-Mqtt-{threading.get_native_id()}")
        LOGGER.debug("MQTT listener thread started.")

        exceptionSeen = ""
        connectionSuccessful = False
        dnsRetryDelay = MQTT_DNS_RETRY_MIN_DELAY
        while not self._stop_event.is_set():
            try:
                host = self._client.host if self._client._local_mqtt else self._client.bambu_cloud.cloud_mqtt_host
                if connectionSuccessful:
                    # Only log if we did successfully connect. A printer that is off will fail all connection attempts
                    # so this avoids repetitive debug spew.
                    LOGGER.debug(f"Connect: Attempting Connection to {host}")
                connectionSuccessful = False
                # Keepalive must comfortably exceed the worst-case time spent in the
                # message callbacks - the broker drops us after 1.5x keepalive without a
                # ping, and the watchdog already detects dead connections after 60s.
                self._client.client.connect(host, self._client._port, keepalive=30)
                connectionSuccessful = True
                exceptionSeen = ""
                dnsRetryDelay = MQTT_DNS_RETRY_MIN_DELAY

                LOGGER.debug("Starting listen loop")
                self._client.client.loop_forever(retry_first_connection=False)
                LOGGER.debug("Ended listen loop.")
                break
            except TimeoutError as e:
                if exceptionSeen != "TimeoutError":
                    LOGGER.debug(f"TimeoutError: {e}.")
                exceptionSeen = "TimeoutError"
                if self._stop_event.wait(5):
                    break
            except ConnectionError as e:
                if exceptionSeen != "ConnectionError":
                    LOGGER.debug(f"ConnectionError: {e}.")
                exceptionSeen = "ConnectionError"
                if self._stop_event.wait(5):
                    break
            except socket.gaierror as e:
                # The hostname doesn't resolve. Warn once, then back off quietly until it does.
                if exceptionSeen != "gaierror":
                    LOGGER.warning(
                        f"Unable to resolve printer host '{host}': {e}. Retrying with increasing delay."
                    )
                else:
                    LOGGER.debug(
                        f"Still unable to resolve printer host '{host}': {e}. Retrying in {dnsRetryDelay} seconds."
                    )
                exceptionSeen = "gaierror"
                if self._stop_event.wait(dnsRetryDelay):
                    break
                dnsRetryDelay = min(dnsRetryDelay * 2, MQTT_DNS_RETRY_MAX_DELAY)
            except ssl.SSLCertVerificationError as e:
                # The printer's certificate doesn't verify, e.g. because a CA this version doesn't ship yet
                # signed it. Retrying can't fix that, only an update of the integration can, so log it once
                # and stop instead of failing the same way every second.
                LOGGER.error(
                    f"Unable to verify the TLS certificate of printer '{host}': {e}. "
                    "Not retrying: this version of the integration doesn't trust the certificate."
                )
                break
            except OSError as e:
                if e.errno == 113:
                    if exceptionSeen != "OSError113":
                        LOGGER.debug(f"OSError: {e}.")
                    exceptionSeen = "OSError113"
                    if self._stop_event.wait(5):
                        break
                else:
                    LOGGER.error("A listener loop thread exception occurred:")
                    LOGGER.error(f"Exception. Type: {type(e)} Args: {e}")
                    if self._stop_event.wait(
                        1
                    ):  # Avoid a tight loop if this is a persistent error.
                        break
            except Exception as e:
                LOGGER.error("A listener loop thread exception occurred:")
                LOGGER.error(f"Exception. Type: {type(e)} Args: {e}")
                if self._stop_event.wait(
                    1
                ):  # Avoid a tight loop if this is a persistent error.
                    break

            if self._client.client is None or self._stop_event.is_set():
                break

            try:
                if connectionSuccessful:
                    # Only log if we did successfully connect. A printer that is off will fail all connection attempts
                    # so this avoids repetitive debug spew.
                    LOGGER.debug("Sleeping for 5 seconds before trying to reconnect MQTT client.")
                self._client.client.disconnect()
            except Exception:
                pass

        LOGGER.debug("MQTT listener thread exited.")


FTPS_PORT = 990
CLEARTEXT_PROBE_TIMEOUT = 3.0
CLEARTEXT_PROBE_MAX_BYTES = 256


def read_cleartext_reply(
    host: str, port: int, timeout: float = CLEARTEXT_PROBE_TIMEOUT
) -> str | None:
    """Read the first line a server sends on a plain connection, or None if it sends nothing readable."""
    deadline = time.monotonic() + timeout
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.settimeout(max(0.05, deadline - time.monotonic()))
            raw = sock.recv(CLEARTEXT_PROBE_MAX_BYTES)
    except OSError as e:
        LOGGER.debug(
            f"Cleartext probe of {host}:{port} failed: {type(e).__name__}: {e}"
        )
        return None
    # A TLS record starts with a content type byte below 0x20; only printable text is a reply.
    text = raw.decode("ascii", errors="replace").splitlines()[0].strip() if raw else ""
    if not text or not text.isprintable():
        return None
    return text


class ImplicitFTP_TLS(ftplib.FTP_TLS):
    """
    FTP_TLS subclass that automatically wraps sockets in SSL to support implicit FTPS.
    see https://stackoverflow.com/a/36049814
    """
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._sock = None

    @property
    def sock(self):
        """Return the socket."""
        return self._sock

    @sock.setter
    def sock(self, value):
        """When modifying the socket, ensure that it is ssl wrapped."""
        if value is not None and not isinstance(value, ssl.SSLSocket):
            value = self.context.wrap_socket(value)
        self._sock = value

    """
    Increases relability with some printers
    Courtesy @WolfwithSword
    """
    def ntransfercmd(self, cmd, rest=None):
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            session = self.sock.session
            if isinstance(self.sock, ssl.SSLSocket):
                session = self.sock.session
            conn = self.context.wrap_socket(conn,
                                            server_hostname=self.host,
                                            session=session)
        return conn, size
    
    def storbinary_no_unwrap(self, cmd, fp, blocksize=8192, callback=None, rest=None):
        """Version of storbinary that skips conn.unwrap() to avoid SSL timeout."""
        self.voidcmd('TYPE I')
        with self.transfercmd(cmd, rest) as conn:
            while True:
                buf = fp.read(blocksize)
                if not buf:
                    break
                conn.sendall(buf)
                if callback:
                    callback(buf)
            # SKIP conn.unwrap() which causes timeout
            conn.close()
        return self.voidresp()    

@dataclass
class BambuClient:
    """Initialize Bambu Client to connect to MQTT Broker"""
    _watchdog = None
    _camera = None
    _mqtt = None
    _usage_hours: float = 0
    _test_mode: bool = False
    _mock: bool = False
    _last_error_code: int = 0
    _connack_code: int | None = None
    client = None

    def __init__(self, config):
        self._config = config
        self.host = config['host']
        self._callback = None
        self._test_mode = False

        self._access_code = config.get('access_code', '')
        self._auth_token = config.get('auth_token', '')
        self._device_type = config.get('device_type', 'unknown').upper()
        self._local_mqtt = config.get('local_mqtt', False)
        self._serial = config.get('serial', '')
        self._signing_lock = threading.RLock()
        self._signed_publications_active = 0
        self._publication_activity_lock = threading.Lock()
        self._account_reauth_pending = False
        self._account_token_generation = 0
        self._signing_refresh_status = "not_attempted"
        self._monitor_retired_event = threading.Event()
        self._writer_retired_event = threading.Event()
        self._writer_lifecycle_lock = threading.Lock()
        self._connect_generation = 0
        self._signing_shutdown = False
        self._signing_scope = signing_scope(config)
        self._signed_write_transport = resolve_signed_write_transport(config)
        self._monitor_transport = "local" if self._local_mqtt else "cloud"
        self._writer_channel = None
        self._writer_generation = 0
        self._writer_subscribe_mid = None
        self._writer_ready = False
        self._writer_connack = False
        self._transport_retired = False
        # Keep the original broad selection as a fail-closed requirement even
        # after disable or shutdown until this client is replaced.
        self._signed_controls_selected = self._signing_scope == "controls"
        self._signer_credentials_rejected = False
        try:
            path = (
                config.get("signing_path")
                if self._signing_scope != "disabled"
                else None
            )
            self.command_signer = CommandSigner(path, expected_serial=self._serial)
        except (CommandSigningError, OSError, ValueError) as error:
            # Invalid optional signing files must never take down read-only
            # printer telemetry. Leave controls fail-closed instead.
            LOGGER.warning(
                "Cloud command signer credentials were rejected (%s)",
                type(error).__name__,
            )
            self.command_signer = CommandSigner(None)
            self._signer_credentials_rejected = True
        self._last_signer_provision_attempt = 0.0
        self._drying_snapshot_requested_at = None
        self._drying_snapshot_epoch = 0
        self._project_collectors = []
        self._project_ingress_lock = threading.RLock()
        self._project_observer_lock = threading.Lock()
        self._project_observers = {}
        self._project_status_sequence = 0
        self._enable_camera = config.get('enable_camera', True) and (self.host != "")
        self._enable_ftp = (self.host != "")
        if self._serial.startswith('MOCK-'):
            self._enable_ftp = False
            self._enable_camera = False
            self._mock = True
        self._usage_hours = config.get('usage_hours', 0)
        self._username = config.get('username', '')
        # 0 means no print models are downloaded from the printer at all; only cloud task data is used.
        self._print_cache_count = max(-1, int(config.get('print_cache_count', 1)))
        # Total size limit for the print cache in MB. 0 means no size limit (count limit only).
        self._print_cache_max_mb = max(0, int(config.get('print_cache_max_mb', 0)))
        self._timelapse_cache_count = max(-1, int(config.get('timelapse_cache_count', 0)))
        self._disable_ssl_verify = config.get('disable_ssl_verify', False)
        self._cache_path = config.get('file_cache_path', f'/media/ha-bambulab/{self._serial}')
        self._tcp6000_media_supported = None
        self._tcp6000_media_storages = []
        self._tcp6000_media_probe_time = 0.0
        # What the printer last answered port 990 with in cleartext, so the warning isn't repeated.
        self._ftps_cleartext_reply_warned: str | None = None

        self._connected = False
        self._device_confirmed = False
        self._port = 8883
        self._refreshed = False
        self._last_error_code = 0
        # The return code of the last CONNACK, or None before the first one.
        self._connack_code: int | None = None
        self._offline_timer: threading.Timer | None = None
        self._offline_lock = threading.Lock()

        self._device = Device(self)
        self.bambu_cloud = BambuCloud(
            region = config.get('region', ''),
            email = config.get('email', ''),
            username = config.get('username', ''),
            auth_token = config.get('auth_token', '')
        )
        self._loaded_slicer_settings = False
        self.slicer_settings = SlicerSettings(
            self,
            startup_delay=config.get("slicer_settings_startup_delay", 0),
        )
        language = config.get('user_language', 'pt')
        if 'zh' in language:
            language = 'zh-CN'
        else:
            language = language[:2]
        self._user_language = language

    @property
    def settings(self):
        return self._config
    
    @property
    def cache_path(self):
        return self._cache_path

    @property
    def user_language(self):
        return self._user_language

    @property
    def connected(self):
        """Return if connected to server"""
        return self._connected

    @property
    def camera_enabled(self):
        return self._enable_camera

    def callback(self, event: str):
        if self._callback is not None:
            self._callback(event)

    def set_camera_enabled(self, enable):
        self._enable_camera = enable and (self.host != "")
        if self._enable_camera:
            self.start_camera()
        else:
            self.stop_camera()

    @property
    def ftp_enabled(self):
        return self._enable_ftp

    @property
    def model_download_enabled(self):
        """Whether each print's 3mf (and the G-code in it) is downloaded from the printer."""
        return self._enable_ftp and self._print_cache_count != 0

    @property
    def local_tls_context(self):
        if self._disable_ssl_verify:
            return create_insecure_ssl_context()
        else:
            return create_local_ssl_context()

    @property
    def tcp6000_media_supported(self):
        return self._tcp6000_media_supported

    @property
    def tcp6000_media_storages(self):
        return self._tcp6000_media_storages

    def probe_remote_media_sources(self, force: bool = False) -> bool:
        """Probe TCP 6000 media support without listing or downloading files."""
        from .media_sources import TCP6000_PROBE_TTL_SECONDS

        now = time.time()
        if not force and self._tcp6000_media_supported is not None and now - self._tcp6000_media_probe_time < TCP6000_PROBE_TTL_SECONDS:
            return self._tcp6000_media_supported
        if self._mock or not self.ftp_enabled:
            self._tcp6000_media_supported = False
            self._tcp6000_media_storages = []
            self._tcp6000_media_probe_time = now
            return False

        try:
            from .media_sources import Tcp6000MediaSource

            source = Tcp6000MediaSource(self, connect_timeout=3.0, command_timeout=5.0)
            try:
                self._tcp6000_media_storages = source.probe()
                self._tcp6000_media_supported = True
                LOGGER.debug(f"TCP 6000 media probe succeeded: {self._tcp6000_media_storages}")
                return True
            finally:
                source.close()
        except Exception as e:
            self._tcp6000_media_supported = False
            self._tcp6000_media_storages = []
            LOGGER.debug(f"TCP 6000 media probe failed: {type(e)} Args: {e}")
            return False
        finally:
            self._tcp6000_media_probe_time = now

    def setup_tls(self, client=None):
        client = self.client if client is None else client
        if self._local_mqtt:
            client.tls_set_context(self.local_tls_context)
            if self._disable_ssl_verify:
                client.tls_insecure_set(True)
        else:
            client.tls_set()

    async def connect(self, callback):
        """Connect to the MQTT Broker."""
        with self._signing_lock:
            self._connect_generation += 1
            generation = self._connect_generation
            self._drying_snapshot_epoch += 1
            snapshot_invalidated = self._device.ams.invalidate_drying_telemetry()
            self._drying_snapshot_requested_at = None
            self._signing_shutdown = False
            self._transport_retired = False
            previous_channel = self._writer_channel
            self._writer_channel = None
            self._writer_ready = False
            self._writer_connack = False
            if previous_channel is not None:
                self.command_signer.reset_session()
        if snapshot_invalidated:
            self.callback("event_printer_data_update")
        if self._mock:
            monitor = MockMQTTClient(self._serial)
        else:
            monitor = mqtt.Client(
                client_id=f"ha-bambulab-{uuid.uuid4()}",
                protocol=mqtt.MQTTv311,
                clean_session=True,
            )
            monitor.enable_logger()
        with self._signing_lock:
            if self._signing_shutdown or generation != self._connect_generation:
                return
            self.client = monitor
            self._callback = callback
        monitor.on_connect = self.on_connect
        monitor.on_disconnect = self.on_disconnect
        monitor.on_message = self.on_message
        monitor.on_subscribe = self.on_subscribe
        monitor.reconnect_delay_set(min_delay=1, max_delay=30)

        loop = asyncio.get_event_loop()
        if previous_channel is not None:
            await loop.run_in_executor(
                None, self._stop_command_channel, previous_channel
            )
        await loop.run_in_executor(None, self.setup_tls, monitor)

        if self._local_mqtt:
            monitor.username_pw_set("bblp", password=self._access_code)
        else:
            monitor.username_pw_set(self._username, password=self._auth_token)

        await self._device.print_job.async_prune_print_history_files()
        await self._device.print_job.async_prune_timelapse_files()
        await loop.run_in_executor(None, self.probe_remote_media_sources)

        with self._signing_lock:
            current = (
                not self._signing_shutdown
                and generation == self._connect_generation
                and self.client is monitor
            )
        if not current:
            return
        if (
            self._signing_scope != "disabled"
            and self._signed_write_transport
            and self._signed_write_transport != self._monitor_transport
            and self._writer_credentials_available()
        ):
            startup = loop.run_in_executor(
                None, self._start_command_channel, generation, monitor
            )
            try:
                started = await asyncio.shield(startup)
            except asyncio.CancelledError:
                with self._signing_lock:
                    if (
                        generation == self._connect_generation
                        and self.client is monitor
                    ):
                        self._signing_shutdown = True
                try:
                    await asyncio.shield(startup)
                finally:
                    with self._signing_lock:
                        channel = None
                        if (
                            generation == self._connect_generation
                            and self.client is monitor
                        ):
                            channel = self._writer_channel
                            self._writer_channel = None
                            self._writer_ready = False
                            self._writer_connack = False
                            self.command_signer.reset_session()
                    if channel is not None:
                        await loop.run_in_executor(
                            None, self._stop_command_channel, channel
                        )
                raise
            with self._signing_lock:
                current = (
                    not self._signing_shutdown
                    and generation == self._connect_generation
                    and self.client is monitor
                )
            if not started and current:
                self.callback("event_printer_signer_unavailable")

        # The short check and start are atomic with disconnect/replacement;
        # joining or stopping the listener is always outside this lock.
        with self._signing_lock:
            if (
                self._signing_shutdown
                or generation != self._connect_generation
                or self.client is not monitor
            ):
                return
            LOGGER.debug("Starting MQTT listener thread")
            self._mqtt = MqttThread(self)
            self._mqtt.start()

    def _start_command_channel(self, generation, monitor):
        """Construct and start the writer off-loop, serialized with shutdown."""
        with self._writer_lifecycle_lock:
            channel = None
            try:
                channel = PahoCommandTransport(self, self._signed_write_transport)
                with self._signing_lock:
                    cancelled = (
                        self._signing_shutdown
                        or generation != self._connect_generation
                        or self.client is not monitor
                    )
                    if not cancelled:
                        self._writer_channel = channel
                        self._writer_generation = 0
                if cancelled:
                    channel.stop()
                    return False
                channel.start()
                return True
            except Exception as error:
                LOGGER.warning(
                    "Command channel setup failed (%s)", type(error).__name__
                )
                with self._signing_lock:
                    if self._writer_channel is channel:
                        self._writer_channel = None
                        self._writer_ready = False
                        self._writer_connack = False
                        self.command_signer.reset_session()
                if channel is not None:
                    channel.stop()
                return False

    def _stop_command_channel(self, channel):
        """Stop outside the signer lock and after any concurrent startup."""
        with self._writer_lifecycle_lock:
            channel.stop()

    def apply_cloud_account_token(self, username, token, generation=None):
        """Apply a verified account rotation without interrupting local monitoring.

        The account owner retries only this local lifecycle step if publications
        are active. It never retries the cloud operation that needed the token.
        """
        if username != self._username or not isinstance(token, str) or not token:
            return "identity_changed"
        with self._signing_lock:
            if self._signing_shutdown:
                return "unloaded"
            if (
                self._transport_retired
                or self._monitor_retired_event.is_set()
                or self._writer_retired_event.is_set()
            ):
                return "human_recovery_required"
            if self._publications_busy():
                return "deferred"
            self._auth_token = token
            self._config["auth_token"] = token
            self.bambu_cloud._auth_token = token
            if generation is not None:
                self._account_token_generation = generation
            if not self._local_mqtt:
                # Block fresh signed handoffs before scheduling a normal entry
                # reload; the current cloud monitor needs new Paho credentials.
                self._account_reauth_pending = True
                return "monitor_restart_required"
            monitor = self.client
            generation = self._connect_generation
            if self._signed_write_transport != "cloud" or self._uses_monitor_writer():
                self._account_reauth_pending = False
                return "updated"
            channel = self._writer_channel
            self._writer_channel = None
            self._writer_ready = False
            self._writer_connack = False
            self._writer_generation += 1
            self.command_signer.reset_session()
            self._last_signer_provision_attempt = 0.0
        if channel is not None:
            self._stop_command_channel(channel)
        if monitor is None:
            return "unloaded"
        started = self._start_command_channel(generation, monitor)
        if started:
            with self._signing_lock:
                self._account_reauth_pending = False
        return "updated" if started else "writer_unavailable"

    def reserve_account_token_rotation(self):
        """Prevent new signed handoffs while the account token may rotate."""
        with self._signing_lock:
            if (
                self._signing_shutdown
                or self._transport_retired
                or self._monitor_retired_event.is_set()
                or self._writer_retired_event.is_set()
                or self._publications_busy()
                or self._account_reauth_pending
            ):
                return False
            self._account_reauth_pending = True
            return True

    def fence_uncertain_account(self):
        """Keep local telemetry while blocking all stale managed cloud authority."""
        with self._signing_lock:
            self._account_reauth_pending = True
            self._auth_token = ""
            self._config["auth_token"] = ""
            self.bambu_cloud._auth_token = ""

    def cancel_account_token_rotation(self):
        """Undo a reservation only before any refresh handoff was attempted."""
        with self._signing_lock:
            self._account_reauth_pending = False

    def _publication_started(self):
        """Called under the signer lock before a handoff becomes possible."""
        with self._publication_activity_lock:
            self._signed_publications_active += 1

    def _publication_finished(self):
        """Settle without waiting on the potentially held signer lock."""
        with self._publication_activity_lock:
            self._signed_publications_active -= 1

    def _publications_busy(self):
        """Call under signer lock; lock order is signer then activity."""
        with self._publication_activity_lock:
            return self._signed_publications_active > 0

    def subscribe_and_request_info(self):
        self.subscribe()
        self.publish(GET_VERSION)
        self.publish(PUSH_ALL)

    def _request_signer_provisioning(self):
        """Provision only an explicitly authorized session; never replay commands."""
        with self._signing_lock:
            if (
                self._signing_shutdown
                or self._signing_scope == "disabled"
                or not self._writer_available()
                or not self.command_signer.configured
                or self.command_signer.ready
            ):
                return False
            now = time.monotonic()
            if now - self._last_signer_provision_attempt < 15:
                return False
            self._last_signer_provision_attempt = now
            try:
                message = self.command_signer.build_provision_message()
                return self._publish_writer_payload(
                    json.dumps(message, separators=(",", ":"))
                )
            except Exception as error:
                LOGGER.warning(
                    "Cloud signer provisioning failed (%s)", type(error).__name__
                )
                return False

    def on_connect(
        self,
        client_: mqtt.Client,
        userdata: None,
        flags: dict[str, Any],
        result_code: int,
        properties: mqtt.Properties | None = None,
    ):
        """Handle connection"""
        self._connack_code = result_code
        if result_code != 0:
            # The printer turned the connection away. paho closes it and calls on_disconnect next,
            # which needs this code: paho reports every refusal there as code 5.
            LOGGER.debug(f"On Connect: Printer refused the connection: {result_code}")
            return
        LOGGER.debug(f"On Connect: Connected to printer: {result_code}")
        with self._signing_lock:
            if self._monitor_retired_event.is_set() or (
                client_ is not None and client_ is not self.client
            ):
                return
            self._drying_snapshot_epoch += 1
            snapshot_invalidated = self._device.ams.invalidate_drying_telemetry()
            self._drying_snapshot_requested_at = None
        if snapshot_invalidated:
            self.callback("event_printer_data_update")
        if result_code != 0:
            if self._uses_monitor_writer():
                self._writer_disconnected(self, self._writer_generation)
            return
        if self._uses_monitor_writer():
            self._writer_connected(self, self._writer_generation + 1, True)
        self._on_connect()

    def start_camera(self):
        if not self._device.supports_feature(Features.CAMERA_RTSP):
            if self._device.supports_feature(Features.CAMERA_IMAGE):
                if self._enable_camera and not self._test_mode:
                    if self._camera is not None and self._camera.is_alive():
                        LOGGER.debug("Chamber Image thread already running")
                    elif self._device.info.ip_address != "" and self._device.info.ip_address != "0.0.0.0" and self._access_code != "":
                        LOGGER.debug("Starting Chamber Image thread")
                        self._camera = ChamberImageThread(self)
                        self._camera.start()
                    else:
                        LOGGER.debug("Skipping camera setup as local access details not provided.")

    def stop_camera(self):
        if self._camera is not None:
            LOGGER.debug("Stopping Chamber Image thread")
            _stop_thread(self._camera, "Chamber image")
            self._camera = None

    def _on_connect(self):
        self._connected = True
        self._device_confirmed = False

        self.subscribe_and_request_info()

    def _on_device_confirmed(self):
        """Called on first data payload received from the printer after connection."""
        if self._device_confirmed:
            return
        self._device_confirmed = True
        LOGGER.debug("Device confirmed: first data payload received from printer")

        if (
            self._device.info.ip_address != ""
            and self._device.info.ip_address != "0.0.0.0"
        ):
            LOGGER.debug("Starting watchdog thread")
            self._watchdog = WatchdogThread(self)
            self._watchdog.start()

        # Start camera if enabled
        self.start_camera()

    def on_disconnect(self, client_: mqtt.Client, userdata: None, result_code: int):
        """Called when MQTT Disconnects"""
        if client_ is not None and client_ is not self.client:
            return
        if result_code == 5 and self._connack_code not in (None, 4, 5):
            # paho reports every refused connection as code 5, whatever reason the printer gave.
            # Only CONNACK 4 (bad user name or password) and 5 (not authorised) mean the access
            # code was rejected. Anything else, such as 3 (server unavailable), says nothing about
            # the code and may clear up on the next attempt, so let paho keep retrying.
            LOGGER.debug(
                f"On Disconnect: Printer refused the connection with code {self._connack_code}. Retrying."
            )
            self._on_disconnect()
            return
        if (result_code == 0):
            LOGGER.debug("On Disconnect: Printer disconnected cleanly")
        else:
            if self._last_error_code != result_code:
                if result_code == 5:
                    LOGGER.error(
                        "On Disconnect: Printer disconnected with Access Denied error. Check serial, access code and IP address."
                    )
                    # Tell the integration layer the printer rejected the access code. The usual cause is a
                    # rotated code (a factory reset regenerates it), which the coordinator can recover from
                    # Bambu Cloud for cloud-linked printers - or surface as a repair issue for LAN setups.
                    self.callback("event_printer_access_denied")
                else:
                    LOGGER.debug(
                        f"On Disconnect: Printer disconnected with error code: {result_code}"
                    )
            else:
                LOGGER.debug(
                    f"On Disconnect: Printer disconnected with error code: {result_code}"
                )
        self._last_error_code = result_code
        # A clean disconnect is one we asked for and access denied won't resolve itself. Anything else
        # may be a momentary drop that paho recovers from straight away.
        self._on_disconnect(allow_grace_period=result_code not in (0, 5))
        if self._last_error_code == 5:
            # Error code 5 is access denied. This is not likely to resolve itself. Do not loop forever.
            self.client.disconnect()

    def _on_disconnect(self, allow_grace_period: bool = True):
        LOGGER.debug("_on_disconnect: Lost connection to the printer")
        with self._signing_lock:
            self._drying_snapshot_epoch += 1
            snapshot_invalidated = self._device.ams.invalidate_drying_telemetry()
            self._drying_snapshot_requested_at = None
        if snapshot_invalidated:
            self.callback("event_printer_data_update")
        if self._uses_monitor_writer():
            self._writer_disconnected(self, self._writer_generation)
        self._loaded_slicer_settings = False
        self._connected = False
        self._device_confirmed = False
        if allow_grace_period:
            self._set_offline_after_grace_period()
        else:
            self._set_offline()
        # Going offline (now or after the grace period) sends the data update that
        # refreshes the account inventory joins; a quick reconnect needs none.
        if self._watchdog is not None:
            LOGGER.debug("Stopping watchdog thread")
            _stop_thread(self._watchdog, "Watchdog")
        self.stop_camera()

    def _cancel_offline_timer(self):
        """Callers must hold the offline lock."""
        if self._offline_timer is not None:
            self._offline_timer.cancel()
            self._offline_timer = None

    def _set_online(self):
        with self._offline_lock:
            self._cancel_offline_timer()
            self._device.info.set_online(True)

    def _set_offline(self):
        with self._offline_lock:
            self._cancel_offline_timer()
            self._device.info.set_online(False)

    def _set_offline_after_grace_period(self):
        # State reported before the drop can't be trusted even if the printer never shows as offline.
        self._device.hotend_rack.invalidate_control_state()
        with self._offline_lock:
            if self.client is None:
                # We have been shut down.
                return
            if self._offline_timer is not None or not self._device.info.online:
                # Already waiting or already offline. A repeated drop must not extend the wait.
                return
            self._offline_timer = threading.Timer(OFFLINE_GRACE_PERIOD, self._on_grace_period_expired)
            self._offline_timer.daemon = True
            self._offline_timer.start()

    def _on_grace_period_expired(self):
        """Called on the timer's own thread."""
        with self._offline_lock:
            if threading.current_thread() is not self._offline_timer:
                # The printer came back just as this timer fired.
                return
            self._offline_timer = None
            LOGGER.debug(
                f"Connection not restored within {OFFLINE_GRACE_PERIOD} seconds."
            )
            self._device.info.set_online(False)

    def _on_watchdog_fired(self):
        LOGGER.info("Watch dog fired")
        self._set_offline()
        self.publish(START_PUSH)

    def on_jpeg_received(self, bytes):
        self._device.chamber_image.set_image(bytes)

    def on_message(self, client, userdata, message):
        """Return the payload when received"""
        try:
            received_at = datetime.now(UTC)
            received_monotonic = time.monotonic()
            if (
                getattr(message, "topic", f"device/{self._serial}/report")
                != f"device/{self._serial}/report"
            ):
                return
            json_data = safe_json_loads(message.payload)
            status_token = self._record_project_ingress(
                client or self.client, json_data, getattr(message, "retain", True)
            )
            with self._signing_lock:
                if (
                    self._monitor_retired_event.is_set()
                    or self.client is None
                    or (client is not None and client is not self.client)
                ):
                    return
                monitor_generation = self._connect_generation
                monitor_epoch = self._drying_snapshot_epoch
                monitor = self.client
            if getattr(message, "retain", True) is False:
                self._notify_project_status(
                    json_data, received_monotonic, (monitor_generation, monitor_epoch)
                )

            if not self._loaded_slicer_settings:
                # Only update slicer settings once per successful connection to the printer.
                self._loaded_slicer_settings = True
                # This does blocking cloud HTTP calls. Run it off the paho network thread
                # so a slow cloud response cannot stall the keepalive ping and drop the
                # MQTT connection.
                threading.Thread(
                    target=self.slicer_settings.update,
                    name=f"{self._device.info.device_type}-SlicerSettings",
                    daemon=True,
                ).start()

            if getattr(message, "retain", True) is False:
                self._collect_project_report(
                    monitor,
                    monitor_generation,
                    monitor_epoch,
                    json_data,
                    received_monotonic,
                    status_token=status_token,
                )
            if self._refreshed and not json_data.get("security"):
                # X1 mqtt payload is inconsistent. Adjust it for consistent logging.
                clean_msg = re.sub(r"\\n *", "", str(message.payload))
                # And adjust all payload to be meet proper json syntax instead of being pythonized so I can feed it directly into an online json prettifier
                clean_msg = re.sub(r"\'", '"', str(clean_msg))
                clean_msg = re.sub(r"True", "true", str(clean_msg))
                clean_msg = re.sub(r"False", "false", str(clean_msg))
                LOGGER.debug(f"Received data: {clean_msg}")

            if json_data.get("event"):
                # These are events from the bambu cloud mqtt feed and allow us to detect when a local
                # device has connected/disconnected (e.g. turned on/off)
                if json_data.get("event").get("event") == "client.connected":
                    LOGGER.debug("Client connected event received.")
                    self._on_disconnect()  # We aren't guaranteed to recieve a client.disconnected event.
                    if self._uses_monitor_writer():
                        self._writer_connected(self, self._writer_generation + 1, True)
                    self._on_connect()
                elif json_data.get("event").get("event") == "client.disconnected":
                    LOGGER.debug("Client disconnected event received.")
                    self._on_disconnect(allow_grace_period=False)
            else:
                self._set_online()
                self._on_device_confirmed()
                if self._watchdog is not None:
                    self._watchdog.received_data()
                if json_data.get("print"):
                    if self._uses_monitor_writer():
                        self._process_writer_report(
                            self, self._writer_generation, json_data
                        )
                    self._device.print_update(data=json_data.get("print"))
                    snapshot_changed = False
                    if (
                        "security" not in json_data
                        and getattr(message, "retain", True) is False
                    ):
                        with self._signing_lock:
                            if (
                                not self._signing_shutdown
                                and self.client is monitor
                                and self._connect_generation == monitor_generation
                                and self._drying_snapshot_epoch == monitor_epoch
                            ):
                                snapshot_changed = (
                                    self._device.ams.record_drying_telemetry(
                                        json_data["print"],
                                        received_at,
                                        received_monotonic,
                                        self._drying_snapshot_requested_at,
                                    )
                                )
                    if snapshot_changed:
                        self.callback("event_printer_data_update")
                    if (
                        self._uses_monitor_writer()
                        and self.command_authorization_required
                        and not self.command_signer.ready
                    ):
                        self._request_signer_provisioning()
                    if json_data.get("print").get("msg", 0) == 0:
                        self._refreshed = False
                elif (
                    json_data.get("info")
                    and json_data.get("info").get("command") == "get_version"
                ):
                    self._device.info_update(data=json_data.get("info"))
                elif json_data.get("system") and json_data.get("system").get("command"):
                    self._device.observe_system_command(data=json_data.get("system"))
                elif json_data.get("security") and self._uses_monitor_writer():
                    self._process_writer_report(
                        self, self._writer_generation, json_data
                    )
                elif json_data.get("update"):
                    self._device.info.name_update(data=json_data.get("update"))

        except Exception as e:
            # MQTT security reports contain credential material. Never dump a
            # raw frame or parser exception that can include its contents.
            LOGGER.error("MQTT message processing failed (%s)", type(e).__name__)

    def subscribe_project_status(self, callback):
        """Subscribe to small fresh monitor snapshots; callback must not block or do I/O."""
        if not callable(callback):
            raise TypeError("Project status callback must be callable.")
        token = object()
        with self._project_observer_lock:
            self._project_observers[token] = callback

        def unsubscribe():
            with self._project_observer_lock:
                self._project_observers.pop(token, None)

        return unsubscribe

    def _notify_project_status(self, data, received_at, generation):
        report = data.get("print") if isinstance(data, dict) else None
        if not isinstance(report, dict) or report.get("command") != "push_status":
            return
        fields = ("gcode_state", "subtask_name", "task_id", "subtask_id", "job_id")
        snapshot = freeze(
            {
                key: report[key]
                for key in fields
                if key in report
                and (
                    type(report[key]) is int
                    or (type(report[key]) is str and len(report[key]) <= 256)
                )
            }
        )
        with self._project_observer_lock:
            observers = tuple(self._project_observers.values())
        for observer in observers:
            try:
                observer(snapshot, received_at, generation)
            except Exception as error:
                LOGGER.warning(
                    "Project status observer failed (%s)", type(error).__name__
                )

    def _record_project_ingress(self, monitor, data, retained):
        """Revoke older captures before waiting on the signing lock."""
        if (
            retained is not False
            or not isinstance(data, dict)
            or not isinstance(data.get("print"), dict)
        ):
            return None
        with self._project_ingress_lock:
            if monitor is not self.client:
                return None
            self._project_status_sequence += 1
            return self._project_status_sequence

    def _collect_project_report(
        self, monitor, generation, epoch, data, received_at, *, status_token=None
    ):
        """Capture only this monitor's fresh, non-retained reports."""
        if not isinstance(data, dict):
            return
        if status_token is None:
            status_token = self._record_project_ingress(monitor, data, False)
        with self._signing_lock:
            if (
                self.client is not monitor
                or self._connect_generation != generation
                or self._drying_snapshot_epoch != epoch
            ):
                return
            for collector in self._project_collectors:
                if collector["monitor"] is not monitor or collector["generation"] != (
                    generation,
                    epoch,
                ):
                    continue
                info = data.get("info")
                report = data.get("print")
                accepted = False
                if (
                    received_at >= collector["version_requested"]
                    and isinstance(info, dict)
                    and info.get("command") == "get_version"
                    and isinstance(info.get("module"), list)
                ):
                    collector["modules"] = freeze(info["module"])
                    collector["version_received_at"] = received_at
                    accepted = True
                if (
                    received_at >= collector["status_requested"]
                    and isinstance(report, dict)
                    and report.get("command") == "push_status"
                    and status_token is not None
                ):
                    collector["raw"] = freeze(report)
                    collector["status_received_at"] = received_at
                    collector["status_ingress_sequence"] = status_token
                    accepted = True
                if accepted:
                    collector["received_at"] = received_at
                    collector["event"].set()

    def assert_project_preflight_current(self, snapshot):
        with self._signing_lock:
            if (
                self._signing_shutdown
                or self._monitor_retired_event.is_set()
                or not self._connected
                or self.client is None
                or snapshot.generation
                != (self._connect_generation, self._drying_snapshot_epoch)
            ):
                raise RuntimeError(
                    "Fresh printer preflight expired after a connection change."
                )
            now = time.monotonic()
            if not (
                0 <= now - snapshot.status_received_at <= 5
                and 0 <= now - snapshot.version_received_at <= 15
            ):
                raise RuntimeError("Fresh printer preflight evidence expired.")
            with self._project_ingress_lock:
                if snapshot.status_ingress_sequence != self._project_status_sequence:
                    raise RuntimeError("Printer status changed after fresh preflight.")

    @contextmanager
    def project_preflight_guard(self, snapshot):
        """Serialize final ingress validation with the guarded Paho enqueue."""
        with self._signing_lock:
            with self._project_ingress_lock:
                self.assert_project_preflight_current(snapshot)
                yield

    def collect_project_preflight(self, timeout=15.0, cancel_event=None):
        """Collect new observed identity and state; call from a worker thread."""
        if (
            not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout <= 0
            or timeout > 60
        ):
            raise ValueError("Invalid printer preflight timeout.")
        started = time.monotonic()
        with self._signing_lock:
            if self._signing_shutdown or not self._connected or self.client is None:
                raise RuntimeError(
                    "Printer monitor is unavailable for fresh preflight."
                )
            monitor = self.client
            if (
                threading.current_thread() is self._mqtt
                or threading.current_thread() is getattr(monitor, "_thread", None)
            ):
                raise RuntimeError(
                    "Fresh printer preflight cannot run in an MQTT callback."
                )
            token = (self._connect_generation, self._drying_snapshot_epoch)
            collector = {
                "monitor": monitor,
                "generation": token,
                "event": threading.Event(),
                "version_requested": float("inf"),
                "status_requested": float("inf"),
            }
            self._project_collectors.append(collector)
        try:
            with self._signing_lock:
                collector["version_requested"] = time.monotonic()
                if not self._publish_payload(json.dumps(GET_VERSION)):
                    raise RuntimeError("Could not request fresh printer preflight.")
                collector["status_requested"] = time.monotonic()
                if not self._publish_payload(json.dumps(PUSH_ALL)):
                    raise RuntimeError("Could not request fresh printer preflight.")
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise RuntimeError("Printer preflight was cancelled.")
                with self._signing_lock:
                    if (
                        self._signing_shutdown
                        or not self._connected
                        or self.client is not monitor
                        or token
                        != (self._connect_generation, self._drying_snapshot_epoch)
                    ):
                        raise RuntimeError(
                            "Printer connection changed during fresh preflight."
                        )
                    raw, modules = collector.get("raw"), collector.get("modules")
                    if raw is not None and modules is not None:
                        ota = [
                            m
                            for m in modules
                            if isinstance(m, Mapping) and m.get("name") == "ota"
                        ]
                        if len(ota) != 1 or ota[0].get("sn") != self._serial:
                            raise RuntimeError("Fresh printer identity did not match.")
                        product = ota[0].get("product_name")
                        normalized = _normalize_project_model(product)
                        if normalized is None or normalized != _normalize_project_model(
                            self._device_type
                        ):
                            raise RuntimeError("Fresh printer model did not match.")
                        device = raw.get("device")
                        nozzle = (
                            device.get("nozzle")
                            if isinstance(device, Mapping)
                            else None
                        )
                        nozzles = (
                            nozzle.get("info") if isinstance(nozzle, Mapping) else None
                        )
                        if (
                            not isinstance(raw.get("gcode_state"), str)
                            or type(raw.get("print_error")) is not int
                            or not isinstance(raw.get("hms"), tuple)
                            or (not nozzles and not raw.get("nozzle_diameter"))
                            or (
                                "ams" not in raw
                                and "vt_tray" not in raw
                                and not _has_project_virtual_trays(raw.get("vir_slot"))
                            )
                        ):
                            raise RuntimeError(
                                "Fresh printer preflight report is incomplete."
                            )
                        snapshot = ProjectPreflight(
                            token,
                            self._writer_generation
                            if self._writer_available() and self.command_signer.ready
                            else None,
                            started,
                            collector["received_at"],
                            collector["status_received_at"],
                            collector["version_received_at"],
                            collector["status_ingress_sequence"],
                            ota[0]["sn"],
                            normalized,
                            raw,
                            modules,
                        )
                        self.assert_project_preflight_current(snapshot)
                        return snapshot
                    collector["event"].clear()
                remaining = timeout - (time.monotonic() - started)
                if remaining <= 0:
                    raise RuntimeError("Fresh printer preflight timed out.")
                collector["event"].wait(min(remaining, 0.05))
        finally:
            with self._signing_lock:
                if collector in self._project_collectors:
                    self._project_collectors.remove(collector)

    @property
    def signed_write_transport(self):
        return self._signed_write_transport

    def _uses_monitor_writer(self):
        return (
            self._signed_write_transport is not None
            and self._signed_write_transport == self._monitor_transport
        )

    def _writer_credentials_available(self):
        if self._signed_write_transport == "local":
            return bool(self.host and self._access_code)
        if self._signed_write_transport == "cloud":
            return bool(
                self._username
                and self._auth_token
                and self._config.get("region")
                in {"AsiaPacific", "China", "Europe", "NorthAmerica", "Other"}
            )
        return False

    def _writer_available(self):
        return (
            (
                not self._account_reauth_pending
                or self._signed_write_transport != "cloud"
            )
            and not self._writer_retired_event.is_set()
            and not self._transport_retired
            and self._writer_credentials_available()
            and self._writer_ready
            and (
                self.client is not None
                if self._uses_monitor_writer()
                else self._writer_channel is not None
            )
        )

    def _writer_connected(self, source, generation, success):
        with self._signing_lock:
            if (
                self._writer_retired_event.is_set()
                or self._signing_shutdown
                or generation <= self._writer_generation
                or source
                is not (self if self._uses_monitor_writer() else self._writer_channel)
            ):
                return
            was_ready = self.command_signer.ready
            self._writer_generation = generation
            self._writer_ready = False
            self._writer_connack = success
            self.command_signer.reset_session()
            self._last_signer_provision_attempt = 0.0
        if was_ready or not success:
            self.callback("event_printer_signer_unavailable")

    def _writer_disconnected(self, source, generation):
        with self._signing_lock:
            if (
                source
                is not (self if self._uses_monitor_writer() else self._writer_channel)
                or generation != self._writer_generation
            ):
                return
            was_ready = self.command_signer.ready
            self._writer_ready = False
            self._writer_connack = False
            self.command_signer.reset_session()
            self._last_signer_provision_attempt = 0.0
        # Only a signer that was ready has become unavailable.
        if was_ready:
            self.callback("event_printer_signer_unavailable")

    def _writer_subscribed(self, source, generation, success):
        with self._signing_lock:
            if (
                self._writer_retired_event.is_set()
                or self._signing_shutdown
                or source
                is not (self if self._uses_monitor_writer() else self._writer_channel)
                or generation != self._writer_generation
                or not self._writer_connack
            ):
                return
            self._writer_ready = success
        if success:
            self._request_signer_provisioning()
        else:
            self.callback("event_printer_signer_unavailable")

    def on_subscribe(self, client, userdata, mid, granted_qos, properties=None):
        if (
            (client is not None and client is not self.client)
            or not self._uses_monitor_writer()
            or mid != self._writer_subscribe_mid
        ):
            return
        self._writer_subscribe_mid = None
        success = bool(granted_qos) and all(
            int(code) in (0, 1, 2) for code in granted_qos
        )
        self._writer_subscribed(self, self._writer_generation, success)

    def _writer_message(self, source, generation, payload):
        try:
            data = safe_json_loads(payload)
            self._process_writer_report(source, generation, data)
        except Exception as error:
            LOGGER.warning("Command channel report failed (%s)", type(error).__name__)

    def _process_writer_report(self, source, generation, data):
        event = None
        with self._signing_lock:
            if (
                self._signing_shutdown
                or not self._writer_ready
                or source
                is not (self if self._uses_monitor_writer() else self._writer_channel)
                or generation != self._writer_generation
            ):
                return
            if data.get("security"):
                try:
                    if self.command_signer.handle_security_report(data["security"]):
                        event = "event_printer_signer_ready"
                except CommandSigningError:
                    LOGGER.warning("Printer certificate trust validation failed")
                    event = "event_printer_signer_unavailable"
            elif data.get("print") and self.command_signer.handle_print_report(
                data["print"]
            ):
                event = "event_printer_signer_unavailable"
            elif data.get("event", {}).get("event") == "client.disconnected":
                self.command_signer.reset_session()
                self._last_signer_provision_attempt = 0.0
                event = "event_printer_signer_unavailable"
            elif data.get("event", {}).get("event") == "client.connected":
                self.command_signer.reset_session()
                self._last_signer_provision_attempt = 0.0
                event = "event_printer_signer_unavailable"
        if event:
            self.callback(event)
        if data.get("event", {}).get("event") == "client.connected":
            self._request_signer_provisioning()

    def _publish_writer_payload(self, payload):
        if not self._writer_available():
            return False
        client = (
            self.client if self._uses_monitor_writer() else self._writer_channel.client
        )
        try:
            return client.publish(f"device/{self._serial}/request", payload).rc == 0
        except Exception as error:
            LOGGER.warning("Command channel publish failed (%s)", type(error).__name__)
            return False

    @property
    def signed_controls_enabled(self):
        """Whether this client currently has expanded command authority."""
        with self._signing_lock:
            return not self._signing_shutdown and self._signing_scope == "controls"

    @property
    def cloud_account_authorized(self):
        """Cloud HTTP authority can be fenced independently of a LAN writer."""
        with self._signing_lock:
            return (
                not self._signing_shutdown
                and not self._account_reauth_pending
                and bool(self._auth_token)
            )

    @property
    def command_authorization_required(self):
        """Never trust a missing or downgraded firmware flag to relax consent."""
        with self._signing_lock:
            print_fun = getattr(self._device, "print_fun", None)
            return self._signed_controls_selected or bool(
                getattr(print_fun, "mqtt_signature_required", False)
            )

    @property
    def signed_controls_configured(self):
        with self._signing_lock:
            return (
                not self._signing_shutdown
                and self._signing_scope == "controls"
                and self._writer_credentials_available()
                and self.command_signer.configured
            )

    @property
    def signed_controls_ready(self):
        with self._signing_lock:
            return (
                not self._signing_shutdown
                and self._signing_scope == "controls"
                and self._writer_available()
                and self.command_signer.ready
            )

    @property
    def signed_fans_configured(self):
        with self._signing_lock:
            return (
                not self._signing_shutdown
                and self._signing_scope in ("fans", "controls")
                and self._writer_credentials_available()
                and self.command_signer.configured
            )

    @property
    def signed_fans_ready(self):
        with self._signing_lock:
            return (
                not self._signing_shutdown
                and self._signing_scope in ("fans", "controls")
                and self._writer_available()
                and self.command_signer.ready
            )

    def signing_status(self):
        """Stable, secret-free status shared by diagnostics and repair handling."""
        with self._signing_lock:
            if self._transport_retired or self._writer_retired_event.is_set():
                status = {
                    "reason": "transport_retired",
                    "configured": False,
                    "ready": False,
                    "review_due": False,
                    "valid_until": None,
                    "crl_stale": False,
                }
            elif self._signing_shutdown:
                status = {
                    "reason": "disabled",
                    "configured": False,
                    "ready": False,
                    "review_due": False,
                    "valid_until": None,
                    "crl_stale": False,
                }
            elif self._signer_credentials_rejected:
                status = {
                    "reason": "credentials_invalid",
                    "configured": False,
                    "ready": False,
                    "review_due": False,
                    "valid_until": None,
                    "crl_stale": False,
                }
            else:
                status = self.command_signer.status()
            status.update(
                monitor_transport=self._monitor_transport,
                write_transport=self._signed_write_transport,
                transport_connected=self._writer_ready,
                refresh=self._signing_refresh_status,
            )
            if (
                self._signing_scope != "disabled"
                and not self._writer_credentials_available()
                and not self._signing_shutdown
            ):
                status.update(
                    reason="transport_unavailable", configured=False, ready=False
                )
            elif not self._writer_ready:
                status["ready"] = False
            return status

    def set_signing_refresh_status(self, status):
        """Record allowlisted, secret-free refresh diagnostics."""
        with self._signing_lock:
            self._signing_refresh_status = status

    def refresh_signing_credentials(self, original, generation, response):
        """Atomically activate a verified refresh without reloading the entry."""
        from pathlib import Path

        from .signing_refresh import RefreshError, apply_refresh

        with self._signing_lock:
            if self._signing_shutdown or self._signing_scope == "disabled":
                return "disabled"
            if self._publications_busy():
                return "busy"
            directory = Path(self._config["signing_path"])
            try:
                outcome = apply_refresh(directory, original, generation, response)
            except RefreshError as error:
                if str(error) == "commit_uncertain":
                    self.command_signer.disable()
                    self._signer_credentials_rejected = True
                raise
            if outcome == "unchanged":
                return outcome
            if outcome == "revoked":
                self.command_signer.disable()
                self._signer_credentials_rejected = True
            else:
                self.command_signer = CommandSigner(
                    directory, expected_serial=self._serial
                )
                self._signer_credentials_rejected = False
            self._last_signer_provision_attempt = 0.0
        self.callback("event_printer_signer_unavailable")
        if outcome == "updated":
            self._request_signer_provisioning()
        return outcome

    def import_signing_credentials(self, archive, directory):
        """Serialize explicit imports with signing, shutdown and publication settlement."""
        from .signing_store import CredentialImportError, import_credentials

        with self._signing_lock:
            if self._signing_shutdown:
                raise CredentialImportError("signing_entry_unavailable")
            if self._publications_busy():
                raise CredentialImportError("signing_publication_busy")
            try:
                result = import_credentials(archive, directory)
            except CredentialImportError as error:
                if str(error) == "signing_commit_uncertain":
                    self.command_signer.disable()
                    self._signer_credentials_rejected = True
                raise
            self.command_signer.disable()
            return result

    def provision_signing_credentials(
        self, directory, material, bootstrap, generation=None
    ):
        """Commit one validated issued generation only while publications are settled."""
        from pathlib import Path

        from .signing_store import CredentialImportError, commit_credentials

        with self._signing_lock:
            if self._signing_shutdown:
                return "disabled"
            if self._publications_busy():
                return "busy"
            directory = Path(directory)
            try:
                commit_credentials(
                    material,
                    directory,
                    bootstrap=bootstrap,
                    expected_generation=generation,
                )
            except CredentialImportError as error:
                if str(error) == "signing_commit_uncertain":
                    self.command_signer.disable()
                    self._signer_credentials_rejected = True
                raise
            self.command_signer.disable()
            self._signer_credentials_rejected = True
            self.command_signer = CommandSigner(directory, expected_serial=self._serial)
            self._signer_credentials_rejected = False
            self._last_signer_provision_attempt = 0.0
        self.callback("event_printer_signer_unavailable")
        if self._signing_scope != "disabled":
            self._request_signer_provisioning()
        return "updated"

    def disable_signing(self):
        """Revoke authority atomically with respect to signing and publishing."""
        with self._signing_lock:
            self._signing_scope = "disabled"
            self.command_signer.disable()
            self._signer_credentials_rejected = False
            self._last_signer_provision_attempt = 0.0

    def subscribe(self):
        """Subscribe to report topic"""
        LOGGER.debug(f"Subscribing: device/{self._serial}/report")
        result = self.client.subscribe(f"device/{self._serial}/report")
        if self._uses_monitor_writer() and isinstance(result, tuple):
            if result[0] == 0:
                self._writer_subscribe_mid = result[1]
            else:
                self.callback("event_printer_signer_unavailable")

    def _retire_pending_client(self, client, *, monitor):
        """Revoke a captured channel and stop reconnect before optional state cleanup."""
        shared = self._uses_monitor_writer()
        if monitor:
            self._monitor_retired_event.set()
        if not monitor or shared:
            self._writer_retired_event.set()
        if monitor and self._mqtt is not None:
            self._mqtt.stop()
        # Disconnect changes Paho's state so its automatic loop cannot reconnect;
        # shutting the socket interrupts any already queued QoS 0 write.
        try:
            sock = client.socket()
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                sock.close()
        except AttributeError, OSError:
            pass
        try:
            client.disconnect()
        except Exception:
            pass
        if self._signing_lock.acquire(timeout=0.05):
            try:
                current = (
                    self.client is client
                    if monitor
                    else getattr(self._writer_channel, "client", None) is client
                )
                if current:
                    if not monitor or shared:
                        self._transport_retired = True
                        self._writer_ready = False
                        self._writer_connack = False
                        self._writer_generation += 1
                        self.command_signer.reset_session()
                    if monitor:
                        self._connect_generation += 1
                        self._drying_snapshot_epoch += 1
                        self.client = None
                        self._connected = False
                        self._device_confirmed = False
                        self._device.info.set_online(False)
                        self._device.ams.invalidate_drying_telemetry()
                    else:
                        self._writer_channel = None
            finally:
                self._signing_lock.release()
        return True  # The captured transport has been revoked; reload is required.

    def _retire_pending_writer(self, client, generation):
        return self._retire_pending_client(client, monitor=self._uses_monitor_writer())

    def _publish_signed_receipt(
        self,
        make_payload,
        *,
        expected_generation=None,
        timeout=5.0,
        cancel_event=None,
        publication_guard=None,
    ):
        """Prevent credential activation while a signed write is unsettled."""
        if (
            not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout <= 0
            or timeout > 60
        ):
            raise ValueError("Invalid publication timeout.")
        deadline = time.monotonic() + timeout
        if not self._signing_lock.acquire(timeout=timeout):
            return PublishReceipt("not_sent")
        try:
            self._publication_started()
        finally:
            self._signing_lock.release()
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return PublishReceipt("not_sent")
            return self._publish_signed_receipt_inner(
                make_payload,
                expected_generation=expected_generation,
                timeout=remaining,
                cancel_event=cancel_event,
                publication_guard=publication_guard,
            )
        finally:
            self._publication_finished()

    def _publish_signed_receipt_inner(
        self,
        make_payload,
        *,
        expected_generation=None,
        timeout=5.0,
        cancel_event=None,
        publication_guard=None,
    ):
        if (
            not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout <= 0
            or timeout > 60
        ):
            raise ValueError("Invalid publication timeout.")
        deadline = time.monotonic() + timeout
        handed_off = False
        client = None
        generation = None
        try:
            if not self._signing_lock.acquire(
                timeout=max(0, deadline - time.monotonic())
            ):
                return PublishReceipt("not_sent")
            try:
                if self._signing_shutdown or not self._writer_available():
                    return PublishReceipt("not_sent")
                client = (
                    self.client
                    if self._uses_monitor_writer()
                    else self._writer_channel.client
                )
                if (
                    threading.current_thread() is self._mqtt
                    or threading.current_thread() is getattr(client, "_thread", None)
                ):
                    return PublishReceipt("not_sent")
                generation = self._writer_generation
                if (
                    expected_generation is not None
                    and expected_generation != generation
                ):
                    return PublishReceipt("not_sent", generation)
                payload = make_payload()
                with (
                    publication_guard()
                    if publication_guard is not None
                    else nullcontext()
                ):
                    if (
                        time.monotonic() >= deadline
                        or (cancel_event is not None and cancel_event.is_set())
                        or self._signing_shutdown
                        or not self._writer_available()
                        or generation != self._writer_generation
                        or (
                            expected_generation is not None
                            and expected_generation != generation
                        )
                    ):
                        return PublishReceipt("not_sent", generation)
                    handed_off = True
                    info = client.publish(f"device/{self._serial}/request", payload)
                    if info.rc != 0:
                        raise RuntimeError("Publication handoff failed.")
            finally:
                self._signing_lock.release()
        except Exception as error:
            LOGGER.warning("Signed publication failed (%s)", type(error).__name__)
            if not handed_off:
                return PublishReceipt("not_sent", generation)
            return PublishReceipt(
                "unknown", generation, self._retire_pending_writer(client, generation)
            )
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or (cancel_event is not None and cancel_event.is_set()):
                return PublishReceipt(
                    "unknown",
                    generation,
                    self._retire_pending_writer(client, generation),
                )
            if not self._signing_lock.acquire(timeout=remaining):
                return PublishReceipt(
                    "unknown",
                    generation,
                    self._retire_pending_writer(client, generation),
                )
            try:
                current = (
                    not self._signing_shutdown
                    and self._writer_available()
                    and generation == self._writer_generation
                    and client
                    is (
                        self.client
                        if self._uses_monitor_writer()
                        else getattr(self._writer_channel, "client", None)
                    )
                    and self._signing_scope in ("fans", "controls")
                    and self.command_signer.ready
                    and time.monotonic() < deadline
                    and not (cancel_event is not None and cancel_event.is_set())
                )
                if current:
                    try:
                        if info.is_published():
                            return PublishReceipt("locally_written", generation)
                    except Exception:
                        current = False
            finally:
                self._signing_lock.release()
            if not current:
                return PublishReceipt(
                    "unknown",
                    generation,
                    self._retire_pending_writer(client, generation),
                )
            time.sleep(min(0.01, max(0, deadline - time.monotonic())))

    def publish_with_receipt(
        self,
        msg,
        *,
        expected_generation=None,
        timeout=5.0,
        cancel_event=None,
        publication_guard=None,
    ):
        """Publish one authorized command and report local QoS 0 delivery truth."""
        if not isinstance(msg, dict) or "print" not in msg:
            return PublishReceipt("not_sent")

        def sign():
            if (
                self._signing_scope != "controls"
                or not self.command_authorization_required
            ):
                raise RuntimeError("Signed control is unavailable.")
            return self.command_signer.sign_print_command(msg)

        return self._publish_signed_receipt(
            sign,
            expected_generation=expected_generation,
            timeout=timeout,
            cancel_event=cancel_event,
            publication_guard=publication_guard,
        )

    def _retire_pending_monitor(self, client):
        return self._retire_pending_client(client, monitor=True)

    def publish_service_with_receipt(
        self, msg, *, timeout=5.0, cancel_event=None, publication_guard=None
    ):
        """Bound a service enqueue and report local write, not printer acceptance."""
        if (
            not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout <= 0
            or timeout > 60
        ):
            raise ValueError("Invalid publication timeout.")
        deadline = time.monotonic() + timeout
        if not self._signing_lock.acquire(timeout=max(0, deadline - time.monotonic())):
            return PublishReceipt("not_sent")
        try:
            signed = (
                isinstance(msg, dict)
                and "print" in msg
                and self.command_authorization_required
            )
        finally:
            self._signing_lock.release()
        if signed:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or (cancel_event is not None and cancel_event.is_set()):
                return PublishReceipt("not_sent")
            return self.publish_with_receipt(
                msg,
                timeout=remaining,
                cancel_event=cancel_event,
                publication_guard=publication_guard,
            )
        try:
            payload = json.dumps(msg)
        except TypeError, ValueError, OverflowError:
            return PublishReceipt("not_sent")
        handed_off = False
        client = None
        generation = None
        try:
            if not self._signing_lock.acquire(
                timeout=max(0, deadline - time.monotonic())
            ):
                return PublishReceipt("not_sent")
            try:
                client = self.client
                generation = (self._connect_generation, self._drying_snapshot_epoch)
                if (
                    client is None
                    or not self._connected
                    or self._signing_shutdown
                    or self._monitor_retired_event.is_set()
                    or threading.current_thread() is self._mqtt
                    or threading.current_thread() is getattr(client, "_thread", None)
                ):
                    return PublishReceipt("not_sent")
                with (
                    publication_guard()
                    if publication_guard is not None
                    else nullcontext()
                ):
                    if (
                        time.monotonic() >= deadline
                        or (cancel_event is not None and cancel_event.is_set())
                        or self.client is not client
                        or not self._connected
                        or self._signing_shutdown
                        or self._monitor_retired_event.is_set()
                        or generation
                        != (self._connect_generation, self._drying_snapshot_epoch)
                        or (
                            isinstance(msg, dict)
                            and "print" in msg
                            and self.command_authorization_required
                        )
                    ):
                        return PublishReceipt("not_sent")
                    handed_off = True
                    info = client.publish(f"device/{self._serial}/request", payload)
                    if info.rc != 0:
                        raise RuntimeError("Publication handoff failed.")
            finally:
                self._signing_lock.release()
        except Exception as error:
            LOGGER.warning("Service publication failed (%s)", type(error).__name__)
            if not handed_off:
                return PublishReceipt("not_sent")
            return PublishReceipt(
                "unknown", reload_required=self._retire_pending_monitor(client)
            )
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or (cancel_event is not None and cancel_event.is_set()):
                return PublishReceipt(
                    "unknown", reload_required=self._retire_pending_monitor(client)
                )
            if not self._signing_lock.acquire(timeout=remaining):
                return PublishReceipt(
                    "unknown", reload_required=self._retire_pending_monitor(client)
                )
            try:
                current = (
                    not self._signing_shutdown
                    and not self._monitor_retired_event.is_set()
                    and self._connected
                    and self.client is client
                    and generation
                    == (self._connect_generation, self._drying_snapshot_epoch)
                )
                current = (
                    current
                    and time.monotonic() < deadline
                    and not (cancel_event is not None and cancel_event.is_set())
                )
                if current:
                    try:
                        if info.is_published():
                            return PublishReceipt("locally_written")
                    except Exception:
                        current = False
            finally:
                self._signing_lock.release()
            if not current:
                return PublishReceipt(
                    "unknown", reload_required=self._retire_pending_monitor(client)
                )
            time.sleep(min(0.01, max(0, deadline - time.monotonic())))

    def publish_fan(self, fan: FansEnum, percentage: float) -> bool:
        """Sign typed legacy fans, or the X2D secondary fan with controls consent."""
        if type(fan) is not FansEnum or fan not in (
            FansEnum.PART_COOLING,
            FansEnum.AUXILIARY,
            FansEnum.CHAMBER,
            FansEnum.SECONDARY_AUXILIARY,
        ):
            return False

        def sign():
            if self._signing_scope not in ("fans", "controls"):
                raise RuntimeError("Signed fan control is unavailable.")
            if fan == FansEnum.SECONDARY_AUXILIARY:
                if (
                    self._signing_scope != "controls"
                    or self._device_type != "X2D"
                    or type(percentage) not in (int, float)
                    or not math.isfinite(percentage)
                    or not 0 <= percentage <= 100
                ):
                    raise ValueError("Invalid fan control.")
                return self.command_signer.sign_print_command(
                    fan_percentage_to_gcode(fan, percentage)
                )
            return self.command_signer.sign_fan_command(int(fan), percentage)

        return self._publish_signed_receipt(sign).status == "locally_written"

    def publish(self, msg):
        """Keep bool compatibility while signed QoS 0 requires local completion."""
        if (
            isinstance(msg, dict)
            and "print" in msg
            and self.command_authorization_required
        ):
            return self.publish_with_receipt(msg).status == "locally_written"
        try:
            with self._signing_lock:
                return self._publish_payload(json.dumps(msg))
        except TypeError, ValueError, OverflowError:
            return False

    def _publish_payload(self, payload):
        """Broker acceptance is not confirmation of hardware execution."""
        if self.client is None or self._monitor_retired_event.is_set():
            return False
        try:
            result = self.client.publish(f"device/{self._serial}/request", payload)
            if result.rc == 0:
                LOGGER.debug("MQTT command published")
                return True
        except Exception as error:
            LOGGER.warning("MQTT publish failed (%s)", type(error).__name__)
            return False
        LOGGER.error("MQTT publish was rejected")
        return False

    async def refresh(self):
        """Force refresh data"""
        LOGGER.debug("Force Refresh: Getting Version Info")
        with self._signing_lock:
            self._drying_snapshot_requested_at = time.monotonic()
        self._refreshed = True
        self.publish(GET_VERSION)
        LOGGER.debug("Force Refresh: Request Push All")
        self._refreshed = True
        self.publish(PUSH_ALL)

    def get_device(self):
        """Return device"""
        return self._device

    def disconnect(self):
        """Disconnect the Bambu Client from server"""
        LOGGER.debug("Disconnect: Client Disconnecting")
        # Invalidate session before requesting shutdown, serialized with publish.
        with self._signing_lock:
            self._signing_shutdown = True
            self._connect_generation += 1
            self._drying_snapshot_epoch += 1
            snapshot_invalidated = self._device.ams.invalidate_drying_telemetry()
            self._drying_snapshot_requested_at = None
            monitor = self.client
            self.client = None
            monitor_thread = self._mqtt
            self._mqtt = None
            self._writer_ready = False
            self._writer_connack = False
            self._writer_generation += 1
            channel = self._writer_channel
            self._writer_channel = None
            self.command_signer.reset_session()
            self._last_signer_provision_attempt = 0.0

        if snapshot_invalidated:
            self.callback("event_printer_data_update")
        if channel is not None:
            self._stop_command_channel(channel)

        # Break the paho network loop before joining the MQTT thread - loop_forever()
        # only returns once disconnect() has been called, so joining first would always
        # run into the full join timeout and stall the caller for that long.
        if monitor_thread is not None:
            monitor_thread.stop()
        if monitor is not None:
            try:
                monitor.disconnect()
                monitor.loop_stop()
            except Exception as e:
                LOGGER.debug(f"Error during MQTT disconnect: {e}")

        # Stop and wait for background threads
        if monitor_thread is not None:
            LOGGER.debug("Stopping MQTT thread")
            monitor_thread.join(timeout=5)

        if self._watchdog is not None:
            LOGGER.debug("Stopping watchdog thread")
            self._watchdog.stop()
            self._watchdog.join(timeout=5)
            self._watchdog = None

        if self._camera is not None:
            LOGGER.debug("Stopping camera thread")
            self._camera.stop()
            self._camera.join(timeout=5)
            self._camera = None

        with self._offline_lock:
            self._cancel_offline_timer()
            self.client = None

    def ftp_connection(self) -> ImplicitFTP_TLS:
        ftp = ImplicitFTP_TLS(context=self.local_tls_context)
        try:
            ftp.connect(host=self._device.info.ip_address, port=FTPS_PORT, timeout=15)
        except ssl.SSLError as e:
            if e.reason == "WRONG_VERSION_NUMBER":
                self._report_ftps_cleartext_reply()
            raise
        ftp.login(user='bblp', passwd=self._access_code)
        ftp.prot_p()
        return ftp

    def _report_ftps_cleartext_reply(self) -> None:
        """Say what the printer answered port 990 with when it was not TLS.

        WRONG_VERSION_NUMBER means the printer's first bytes were not a TLS record, typically an
        FTP status line such as "421 ..." sent in cleartext. OpenSSL has consumed those bytes,
        so open one plain connection and read them. Warn once per distinct reply.
        """
        reply = read_cleartext_reply(self._device.info.ip_address, FTPS_PORT)
        if reply is None:
            LOGGER.debug(
                "Printer answered port 990 with something other than TLS, and nothing readable on a retry."
            )
            return
        if reply == self._ftps_cleartext_reply_warned:
            LOGGER.debug(f"Printer answered port 990 in cleartext again: {reply}")
            return
        self._ftps_cleartext_reply_warned = reply
        LOGGER.warning(
            f"The printer refused the FTPS connection on port 990 with a cleartext reply: '{reply}'. "
            f"Print models, cover images and timelapses can't be read over FTPS while it does."
        )

    async def try_connection(self):
        """Test if we can connect to an MQTT broker."""
        LOGGER.debug("Try Connection")

        result: queue.Queue[int] = queue.Queue(maxsize=1)

        self.received_info = False
        self.received_push = False

        def try_on_connect(client_: mqtt.Client,
                           userdata: None,
                           flags: dict[str, Any],
                           result_code: int,
                           properties: mqtt.Properties | None = None, ):

            LOGGER.debug(f"try_on_connect: Connected to printer: {result_code}")
            self.subscribe_and_request_info()

        def try_on_disconnect(client_: mqtt.Client,
                              userdata: None,
                              result_code: int):
            """Called when MQTT Disconnects"""
            LOGGER.debug("try_on_disconnect: Lost connection to the printer")
            if (result_code == 0):
                LOGGER.debug("Printer disconnected cleanly")
            else:
                LOGGER.warning(f"Printer disconnected with error code: {result_code}")
                result.put(result_code)

            try_disconnect()

        def try_disconnect():
            if self.client is not None:
                try:
                    self.client.loop_stop()
                    self.client.disconnect()
                except Exception as e:
                    LOGGER.debug(f"Error during MQTT disconnect: {e}")
                finally:
                    self.client = None

        def try_on_message(client, userdata, message):
            json_data = safe_json_loads(message.payload)

            # X1 mqtt payload is inconsistent. Adjust it for consistent logging.
            clean_msg = re.sub(r"\\n *", "", str(message.payload))
            # And adjust all payload to be meet proper json syntax instead of being pythonized so I can feed it directly into an online json prettifier
            clean_msg = re.sub(r"\'", "\"", str(clean_msg))
            clean_msg = re.sub(r"True", "true", str(clean_msg))
            clean_msg = re.sub(r"False", "false", str(clean_msg))

            LOGGER.debug(f"try_on_message: Got '{clean_msg}'")
            if json_data.get("info") and json_data.get("info").get("command") == "get_version":
                LOGGER.debug("Got Version Command Data")
                self._device.info_update(data=json_data.get("info"))
                self.received_info = True
            if (json_data.get('print', {}).get('command', '') == 'push_status') and (json_data.get('print', {}).get('msg', 0) == 0):
                self._device.print_update(data=json_data.get("print"))
                self.received_push = True
            # Observe system command is not needed here because it is not an initial message.

            if self.received_info and self.received_push:
                result.put(0)

        self._test_mode = True
        if self._mock:
            self.client = MockMQTTClient(self._serial)
        else:
            self.client = mqtt.Client()
        self.client.on_connect = try_on_connect
        self.client.on_disconnect = try_on_disconnect
        self.client.on_message = try_on_message

        # Run the blocking tls_set method in a separate thread
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, self.setup_tls)

        host = self.host if self._local_mqtt else self.bambu_cloud.cloud_mqtt_host
        if self._local_mqtt:
            self.client.username_pw_set("bblp", password=self._access_code)
        else:
            self.client.username_pw_set(self._username, password=self._auth_token)

        LOGGER.debug(f"Test connection: Connecting to {host}")
        try:
            self.client.connect(host, self._port)
            self.client.loop_start()
            LOGGER.debug("Waiting for reponse.")
            return_result = result.get(timeout=10)
            if return_result == 0:
                LOGGER.debug("Connection test was successful")
            else:
                LOGGER.debug(f"Connection test failed with result: {return_result}")
            return return_result
        except OSError as e:
            LOGGER.error(f"Connection test to '{host}' failed: {type(e)} Args: {e}")
            return e.errno
        except queue.Empty:
            LOGGER.error(f"Connection test to '{host}' failed with timeout")
            return -1
        finally:
            # Make sure we definitely clean up in all paths.
            try_disconnect()

    async def __aenter__(self):
        """Async enter.
        Returns:
            The BambuLab object.
        """
        return self

    async def __aexit__(self, *_exc_info):
        """Async exit.
        Args:
            _exc_info: Exec type.
        """
        self.disconnect()

    def download_3mf_and_extract_metadata(self, model_file, thumbnail_cache_path=None):
        return self._device.print_job.extract_3mf_metadata(model_file, thumbnail_cache_path=thumbnail_cache_path)

@functools.lru_cache(maxsize=1)
def create_local_ssl_context():
    """
    This context validates the certificate for TLS connections to local printers.
    """
    script_path = os.path.abspath(__file__)
    directory_path = os.path.dirname(script_path)
    context = ssl.create_default_context()
    certs_dir = os.path.join(directory_path, "certs")
    for filename in os.listdir(certs_dir):
        if filename.endswith(".cert"):
            context.load_verify_locations(cafile=os.path.join(certs_dir, filename))

    # Ignore "CA cert does not include key usage extension" error since python 3.13
    # See note in https://docs.python.org/3/library/ssl.html#ssl.create_default_context
    context.verify_flags &= ~ssl.VERIFY_X509_STRICT
    # Workaround because some users get this error despite SNI: "certificate verify failed: IP address mismatch"
    context.check_hostname = False
    # P2S firmware 01.02.00.00 never responds to a TLS 1.3 ClientHello, hanging the
    # handshake until timeout. TLS 1.2 is answered immediately, so cap it there.
    context.maximum_version = ssl.TLSVersion.TLSv1_2
    return context

@functools.lru_cache(maxsize=1)
def create_insecure_ssl_context():
    context = ssl.SSLContext(ssl.PROTOCOL_TLS)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    # P2S firmware 01.02.00.00 never responds to a TLS 1.3 ClientHello, hanging the
    # handshake until timeout. TLS 1.2 is answered immediately, so cap it there.
    context.maximum_version = ssl.TLSVersion.TLSv1_2
    return context
