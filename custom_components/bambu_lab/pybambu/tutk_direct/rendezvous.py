# SPDX-License-Identifier: MIT
"""One request-scoped IOTC UDP rendezvous and DTLS datagram transport.

Reference: Open Bamboo Networking 77de55a8, IotcClient.cpp:1303-2103,
2286-2433. Network use is bounded by the caller's monotonic deadline.
"""

from __future__ import annotations

import asyncio
import fcntl
import os
import socket
import struct
import sys
import time
from dataclasses import dataclass

from . import dns, wire

_MASTER_WINDOW = 9.0


class RendezvousError(ValueError):
    """A sanitized rendezvous failure."""


@dataclass(frozen=True)
class Peer:
    address: tuple[str, int]
    token: bytes
    uid: str
    relay_tag: int = 0
    punched: bool = False


class Transport:
    """A connected peer and nonblocking UDP socket, owned by exactly one call."""

    def __init__(self, sock, peer, cancelled, deadline):
        self.sock = sock
        self.peer = peer
        self.cancelled = cancelled
        self.deadline = deadline
        self.closed = False
        self.established = False
        self.last_alive = 0.0
        self.cookie = None

    def _check(self):
        if self.closed or self.cancelled() or time.monotonic() >= self.deadline:
            raise RendezvousError("request cancelled or expired")

    async def _send(self, packet):
        self._check()
        await asyncio.get_running_loop().sock_sendto(
            self.sock, packet, self.peer.address
        )

    async def send(self, data, *, epoch, sequence):
        self._check()
        await self._send(
            wire.encode_dtls(
                data,
                self.peer.token,
                sequence,
                relay=self.peer.address[1] == 3478,
                tag=self.peer.relay_tag,
                epoch=epoch,
            )
        )

    async def receive(self, deadline):
        loop = asyncio.get_running_loop()
        while True:
            self._check()
            if (
                self.established
                and self.peer.address[1] != 3478
                and time.monotonic() - self.last_alive >= 2
            ):
                await self._send(wire.control_session(self.peer.token))
                self.last_alive = time.monotonic()
            remain = min(deadline, self.deadline) - time.monotonic()
            if remain <= 0:
                return None
            try:
                data, src = await asyncio.wait_for(
                    loop.sock_recvfrom(self.sock, 65535), min(0.1, remain)
                )
            except TimeoutError:
                continue
            if src != self.peer.address:
                continue
            try:
                frame = wire.decode_datagram(data)
            except wire.WireError:
                continue
            typ = frame[8:11]
            if typ == b"\x23\x05\x42" and len(frame) == 24:
                self.cookie = frame[16:24]
                await self._send(wire.relay_pong(frame))
                continue
            if typ == b"\x13\x05\x42":
                raise RendezvousError("relay closed")
            if typ == b"\x03\x03\x43" and len(frame) >= 40:
                tag = struct.unpack_from("<I", frame, 36)[0]
                if tag == self.peer.relay_tag:
                    await self._send(
                        wire.relay_ack(self.peer.uid, self.peer.token, tag)
                    )
                continue
            try:
                return wire.decode_dtls(
                    data, self.peer.token, expected_peer=self.peer.address, source=src
                )
            except wire.WireError:
                continue

    async def send_probe(self):
        if not self.peer.punched:
            raise RendezvousError("probe not applicable")
        await self._send(wire.control_peer(self.peer.uid, self.peer.token, 2))

    async def aclose(self):
        if self.closed:
            return
        try:
            if (
                not self.cancelled()
                and time.monotonic() < self.deadline
                and not asyncio.current_task().cancelling()
            ):
                packet = (
                    wire.relay_close(self.peer.token, self.peer.relay_tag, self.cookie)
                    if self.peer.address[1] == 3478 and self.peer.relay_tag
                    else wire.control_session(self.peer.token, closing=True)
                    if self.peer.address[1] != 3478
                    else None
                )
                if packet is not None:
                    await self._send(packet)
        except OSError, wire.WireError, RendezvousError:
            pass
        finally:
            self.close()

    def close(self):
        if not self.closed:
            self.closed = True
            self.sock.close()


def lan_targets():
    """Up non-loopback Linux interface broadcasts and limited broadcast fallback."""
    output = []
    if sys.platform.startswith("linux"):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                for _, name in socket.if_nameindex()[:64]:
                    encoded = name.encode("ascii", errors="ignore")
                    if not encoded or len(encoded) >= 16:
                        continue
                    req = struct.pack("256s", encoded)
                    try:
                        flags = struct.unpack_from(
                            "H", fcntl.ioctl(probe.fileno(), 0x8913, req), 16
                        )[0]
                        if not flags & 1 or flags & 8 or not flags & 2:
                            continue
                        value = fcntl.ioctl(probe.fileno(), 0x8919, req)
                        address = socket.inet_ntoa(value[20:24])
                    except OSError:
                        continue
                    endpoint = (address, 32761)
                    if address != "0.0.0.0" and endpoint not in output:
                        output.append(endpoint)
        except OSError:
            pass
    fallback = ("255.255.255.255", 32761)
    if fallback not in output:
        output.append(fallback)
    return output[:64]


async def lan_discover(uid, authkey, *, cancelled, deadline, targets=None):
    """Bounded source-compatible LAN lookup; matching UID and token required."""
    loop = asyncio.get_running_loop()
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setblocking(False)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.bind(("0.0.0.0", 0))
        token = os.urandom(8)
        uid = uid.upper()
        query = wire.lan_search(uid, token, authkey)
        next_send = 0.0
        destinations = lan_targets() if targets is None else targets
        if not isinstance(destinations, list) or not 1 <= len(destinations) <= 64:
            raise RendezvousError("invalid LAN targets")
        while time.monotonic() < deadline:
            if cancelled():
                raise RendezvousError("request cancelled")
            now = time.monotonic()
            if now >= next_send:
                for target in destinations:
                    if cancelled() or time.monotonic() >= deadline:
                        raise RendezvousError("request cancelled or expired")
                    try:
                        await loop.sock_sendto(sock, query, target)
                    except OSError:
                        continue
                next_send = now + 0.25
            try:
                data, src = await asyncio.wait_for(
                    loop.sock_recvfrom(sock, 2048),
                    max(0.001, min(0.05, deadline - time.monotonic())),
                )
            except TimeoutError:
                continue
            try:
                frame = wire.decode_datagram(data)
            except wire.WireError:
                continue
            if (
                len(frame) < 200
                or frame[8:11] != b"\x02\x06\x12"
                or frame[16:36] != uid.encode("ascii")
                or frame[188:196] != token
            ):
                continue
            if cancelled() or time.monotonic() >= deadline:
                raise RendezvousError("request cancelled or expired")
            await loop.sock_sendto(sock, query, src)
            return Transport(sock, Peer(src, token, uid), cancelled, deadline)
        sock.close()
        return None
    except OSError:
        sock.close()
        return None
    except BaseException:
        sock.close()
        raise


async def connect(uid, authkey, region, *, cancelled, deadline):
    """Resolve bounded master set, discover peer, and return an owned socket."""
    if region not in ("cn", "eu", "us") or deadline <= time.monotonic():
        raise RendezvousError("invalid region or deadline")
    wire._uid(uid)
    wire._authkey(authkey)
    lan = await lan_discover(
        uid,
        authkey,
        cancelled=cancelled,
        deadline=min(deadline, time.monotonic() + 1.5),
    )
    if lan is not None:
        lan.deadline = deadline
        return lan
    loop = asyncio.get_running_loop()
    masters = []
    for host in (
        f"{region}-m1.iotcplatform.com",
        f"{region}-m2.iotcplatform.com",
        "m1.iotcplatform.com",
        "m2.iotcplatform.com",
        "m3.iotcplatform.com",
    ):
        if cancelled() or time.monotonic() >= deadline:
            raise RendezvousError("request cancelled or expired")
        try:
            addresses = await dns.resolve(
                host,
                10240,
                cancelled=cancelled,
                deadline=min(deadline, time.monotonic() + 2),
            )
        except TimeoutError, dns.DnsError, OSError:
            continue
        for addr in addresses:
            if addr not in masters:
                masters.append(addr)
            if len(masters) >= 4:
                break
        if len(masters) >= 4:
            break
    if not masters:
        raise RendezvousError("no rendezvous master")
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setblocking(False)
        sock.bind(("0.0.0.0", 0))
        token = os.urandom(8)
        uid = uid.upper()
        master_reply = None
    except BaseException:
        sock.close()
        raise

    async def send(addr, data):
        if cancelled() or time.monotonic() >= deadline:
            raise RendezvousError("request cancelled or expired")
        await loop.sock_sendto(sock, data, addr)

    try:
        for master in masters:
            await send(master, wire.relay_join(uid, uid[:16]))
        first_end = min(deadline, time.monotonic() + _MASTER_WINDOW)
        while time.monotonic() < first_end:
            if cancelled():
                raise RendezvousError("request cancelled")
            try:
                data, src = await asyncio.wait_for(
                    loop.sock_recvfrom(sock, 2048),
                    min(0.1, first_end - time.monotonic()),
                )
            except TimeoutError:
                continue
            try:
                frame = wire.decode_datagram(data)
            except wire.WireError:
                continue
            if frame[8:11] == b"\x08\x10\x83" and src in masters:
                master_reply = frame
                continue
            if frame[8:11] == b"\x02\x06\x12":
                peer = Peer(src, token, uid)
                await send(src, wire.relay_knock(uid, token))
                return Transport(sock, peer, cancelled, deadline)
        if master_reply is None:
            raise RendezvousError("master rendezvous timed out")
        servers = wire.parse_addresses(master_reply, port=3478)
        if not servers:
            raise RendezvousError("no rendezvous servers")
        other = wire.parse_addresses(master_reply, exclude_port=3478)
        reflexive = other[0] if other else servers[0]
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(servers[0])
            local = (probe.getsockname()[0], sock.getsockname()[1])
        txn = os.urandom(8)
        candidates = []
        last_probe = last_punch = 0.0
        end = min(deadline, time.monotonic() + 15)
        while time.monotonic() < end:
            if cancelled():
                raise RendezvousError("request cancelled")
            now = time.monotonic()
            if candidates and now - last_punch >= 0.25:
                for cand in candidates:
                    await send(cand, wire.control_peer(uid, token, 1))
                for server in servers:
                    await send(server, wire.request_relay(uid, token))
                    await send(server, wire.control_auth(uid, authkey))
                last_punch = now
            elif not candidates and now - last_probe >= 2:
                for server in servers:
                    await send(server, wire.control_probe(txn))
                    await send(server, wire.control_auth(uid, authkey))
                last_probe = now
            try:
                data, src = await asyncio.wait_for(
                    loop.sock_recvfrom(sock, 2048), min(0.1, end - time.monotonic())
                )
            except TimeoutError:
                continue
            try:
                frame = wire.decode_datagram(data)
            except wire.WireError:
                continue
            typ = frame[8:11]
            if src in servers and typ[:2] == b"\x04\x80":
                addrs = wire.parse_addresses(frame)
                if addrs and addrs[0][1] != 3478:
                    reflexive = addrs[0]
            elif typ == b"\x02\x06\x12":
                peer = Peer(src, token, uid)
                await send(src, wire.relay_knock(uid, token))
                return Transport(sock, peer, cancelled, deadline)
            elif (
                src in candidates
                and len(frame) >= 44
                and typ[1:] == b"\x04\x33"
                and frame[16:36] == uid.encode()
                and frame[36:44] == token
            ):
                if typ[0] == 1:
                    await send(src, wire.control_peer(uid, token, 2))
                elif typ[0] in (2, 4):
                    if typ[0] == 2:
                        await send(src, wire.control_peer(uid, token, 4))
                    return Transport(
                        sock, Peer(src, token, uid, punched=True), cancelled, deadline
                    )
            elif src in servers and typ == b"\x27\x02\x42":
                for server in servers:
                    await send(server, wire.registration(uid, token, local, reflexive))
                    await send(server, wire.control_probe(txn))
                    await send(server, wire.control_auth(uid, authkey))
            elif src in servers and typ == b"\x15\x02\x42":
                for server in servers:
                    await send(server, wire.announce(uid, token, authkey, local))
                    await send(server, wire.control_token(uid, token, authkey))
            elif src in servers and typ == b"\x01\x03\x43":
                candidates = wire.parse_addresses(frame, candidates=True)
            elif src in servers and typ == b"\x03\x03\x43" and len(frame) >= 40:
                tag = struct.unpack_from("<I", frame, 36)[0]
                await send(src, wire.relay_ack(uid, token, tag))
                return Transport(
                    sock, Peer(src, token, uid, relay_tag=tag), cancelled, deadline
                )
        raise RendezvousError("rendezvous timed out")
    except BaseException:
        sock.close()
        raise
