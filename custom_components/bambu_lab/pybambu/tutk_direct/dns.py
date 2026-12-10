# SPDX-License-Identifier: MIT
"""Bounded cancellable IPv4 DNS resolution without background resolver threads."""

from __future__ import annotations

import asyncio
import ipaddress
import os
import socket
import struct
import time


class DnsError(ValueError):
    """Invalid or unavailable DNS result."""


def _name(name):
    if not isinstance(name, str) or not name.isascii() or len(name) > 253:
        raise DnsError("invalid name")
    labels = name.rstrip(".").split(".")
    if not labels or any(
        not x
        or len(x) > 63
        or any(not (c.isalnum() or c == "-") for c in x)
        or x[0] == "-"
        or x[-1] == "-"
        for x in labels
    ):
        raise DnsError("invalid name")
    return b"".join(bytes((len(x),)) + x.encode("ascii") for x in labels) + b"\0"


def _read_name(packet, offset):
    labels = []
    position = offset
    end = None
    visited = set()
    for _ in range(128):
        if position >= len(packet) or position in visited:
            raise DnsError("invalid DNS name")
        visited.add(position)
        length = packet[position]
        if length & 0xC0 == 0xC0:
            if position + 1 >= len(packet):
                raise DnsError("invalid DNS pointer")
            if end is None:
                end = position + 2
            position = ((length & 63) << 8) | packet[position + 1]
            continue
        if length & 0xC0 or length > 63:
            raise DnsError("invalid DNS label")
        position += 1
        if length == 0:
            return ".".join(labels).lower(), end if end is not None else position
        if position + length > len(packet):
            raise DnsError("truncated DNS label")
        try:
            labels.append(packet[position : position + length].decode("ascii"))
        except UnicodeError:
            raise DnsError("invalid DNS label") from None
        position += length
    raise DnsError("DNS name too long")


def parse(packet, transaction, host):
    if (
        not isinstance(packet, bytes)
        or not 12 <= len(packet) <= 4096
        or not isinstance(transaction, bytes)
        or len(transaction) != 2
    ):
        raise DnsError("invalid DNS response")
    ident, flags, qd, answers, authority, additional = struct.unpack_from(
        ">HHHHHH", packet
    )
    if (
        ident != int.from_bytes(transaction, "big")
        or flags & 0x8000 == 0
        or flags & 0x0200
        or flags & 0x000F
        or qd != 1
        or answers > 64
        or authority > 64
        or additional > 64
    ):
        raise DnsError("invalid DNS response")
    question, off = _read_name(packet, 12)
    if (
        question != host.lower().rstrip(".")
        or off + 4 > len(packet)
        or packet[off : off + 4] != b"\0\1\0\1"
    ):
        raise DnsError("unexpected DNS question")
    off += 4
    aliases = {}
    addresses = []
    for index in range(answers + authority + additional):
        name, off = _read_name(packet, off)
        if off + 10 > len(packet):
            raise DnsError("truncated DNS record")
        kind, cls, _ttl, size = struct.unpack_from(">HHIH", packet, off)
        off += 10
        if off + size > len(packet):
            raise DnsError("truncated DNS record")
        if index < answers and cls == 1 and kind == 5:
            target, end = _read_name(packet, off)
            if end != off + size:
                raise DnsError("invalid DNS alias")
            aliases[name] = target
        if (
            cls == 1
            and kind == 1
            and size == 4
            and (index < answers or index >= answers + authority)
        ):
            addresses.append((name, socket.inet_ntoa(packet[off : off + 4])))
        off += size
    if off != len(packet):
        raise DnsError("trailing DNS data")
    chain = {question}
    current = question
    for _ in range(8):
        if current not in aliases:
            break
        current = aliases[current]
        if current in chain:
            raise DnsError("DNS alias cycle")
        chain.add(current)
    else:
        raise DnsError("DNS alias depth")
    result = []
    for name, address in addresses:
        if name in chain and address != "0.0.0.0" and address not in result:
            result.append(address)
    return result[:4]


def _nameservers():
    try:
        with open("/etc/resolv.conf", encoding="ascii") as source:
            lines = source.read(65536).splitlines()
    except OSError, UnicodeError:
        raise DnsError("resolver unavailable") from None
    output = []
    for line in lines:
        parts = line.split("#", 1)[0].split()
        if len(parts) == 2 and parts[0] == "nameserver":
            try:
                address = str(ipaddress.IPv4Address(parts[1]))
            except ValueError:
                continue
            if address not in output:
                output.append(address)
    if not output:
        raise DnsError("resolver unavailable")
    return output[:4]


async def resolve(host, port, *, cancelled, deadline, nameservers=None):
    if type(port) is not int or not 1 <= port <= 65535:
        raise DnsError("invalid port")
    query_name = _name(host)
    transaction = os.urandom(2)
    query = (
        transaction
        + bytes.fromhex("01000001000000000000")
        + query_name
        + bytes.fromhex("00010001")
    )
    servers = _nameservers() if nameservers is None else nameservers
    if not isinstance(servers, list) or not 1 <= len(servers) <= 4:
        raise DnsError("resolver unavailable")
    loop = asyncio.get_running_loop()
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setblocking(False)
        for endpoint in servers:
            if cancelled() or time.monotonic() >= deadline:
                raise DnsError("cancelled or expired")
            if isinstance(endpoint, str):
                endpoint = (endpoint, 53)
            if (
                not isinstance(endpoint, tuple)
                or len(endpoint) != 2
                or type(endpoint[1]) is not int
                or not 1 <= endpoint[1] <= 65535
            ):
                raise DnsError("invalid resolver")
            try:
                endpoint = (str(ipaddress.IPv4Address(endpoint[0])), endpoint[1])
            except ValueError:
                raise DnsError("invalid resolver") from None
            await loop.sock_sendto(sock, query, endpoint)
            stop = min(deadline, time.monotonic() + 1)
            while time.monotonic() < stop:
                if cancelled():
                    raise DnsError("cancelled")
                try:
                    packet, source = await asyncio.wait_for(
                        loop.sock_recvfrom(sock, 4096),
                        min(0.1, stop - time.monotonic()),
                    )
                except TimeoutError:
                    continue
                if source != endpoint:
                    continue
                try:
                    addresses = parse(packet, transaction, host)
                except DnsError:
                    continue
                if addresses:
                    return [(address, port) for address in addresses]
                break
        raise DnsError("name lookup failed")
    finally:
        sock.close()
