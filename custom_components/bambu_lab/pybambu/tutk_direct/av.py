# SPDX-License-Identifier: MIT
"""Bounded TUTK AV login, frame assembly and FEC protocol primitives.

Reference: Open Bamboo Networking 77de55a8, TutkSession.cpp:24-420, 460-614,
820-975. Data here is application plaintext already authenticated by DTLS.
"""

from __future__ import annotations

import struct
import time
from collections import deque

from . import fec


class AvError(ValueError):
    """Invalid or incomplete AV data."""


MAX_FRAME = 16 * 1024 * 1024
MAX_GROUPS = 8
MAX_SLICES = 4096
CTRL_MAX_FRAME = 4 * 1024 * 1024
CTRL_MAX_TOTAL = 16 * 1024 * 1024
CTRL_MAX_PENDING = 16


def login(step, nonce, password, *, framed=True, uid=None):
    if (
        step not in (0, 0x20)
        or type(nonce) is not int
        or not 0 <= nonce <= 0xFFFFFFFF
        or not isinstance(password, str)
    ):
        raise AvError("invalid login")
    pw = password.encode("utf8")
    if not 1 <= len(pw) <= 256 or b"\0" in pw:
        raise AvError("invalid login")
    p = bytearray(570)
    p[1 if framed else 0] = step
    struct.pack_into("<H", p, 2, 11)
    struct.pack_into("<H", p, 16, 546)
    struct.pack_into("<I", p, 20, nonce)
    if framed:
        p[18] = int(step == 0)
    p[24:29] = b"admin"
    p[281 : 281 + len(pw)] = pw
    if framed:
        for off, value in ((514, 1), (518, 4), (522, 0x001F07FB), (536, 3), (542, 1)):
            struct.pack_into("<I", p, 24 + off, value)
    else:
        if not isinstance(uid, str) or len(uid) != 20 or not uid.isascii():
            raise AvError("invalid UID")
        p[542:562] = uid.upper().encode("ascii")
        struct.pack_into("<I", p, 566, 2)
    return bytes(p)


def header(kind, flag, sequence, size):
    if (
        not 0 <= kind <= 255
        or not 0 <= flag <= 255
        or not 0 <= sequence <= 65535
        or not 8 <= size <= 65535
    ):
        raise AvError("invalid packet")
    p = bytearray(size)
    p[0] = kind
    p[1] = flag
    struct.pack_into("<HH", p, 2, 11, sequence)
    return p


def ioctrl_slices(io_type, data, packet_sequence, slice_counter, request_index):
    """Encode one IOCtrl as independently numbered 1024-byte slices."""
    if (
        type(io_type) is not int
        or not 0 <= io_type <= 0xFFFFFFFF
        or not isinstance(data, bytes)
        or len(data) > 32768
        or any(
            type(n) is not int or not 0 <= n <= 65535
            for n in (packet_sequence, slice_counter, request_index)
        )
    ):
        raise AvError("invalid control")
    content = struct.pack("<I", io_type) + data
    count = (len(content) + 1023) // 1024
    packets = []
    for i in range(count):
        part = content[i * 1024 : (i + 1) * 1024]
        p = header(12, 0, (packet_sequence + i) & 65535, 36 + len(part))
        p[17] = 0x70
        struct.pack_into(
            "<HHHII",
            p,
            18,
            (slice_counter + i) & 65535,
            count,
            i,
            len(part),
            request_index,
        )
        p[36:] = part
        packets.append(bytes(p))
    return packets


def ioctrl(io_type, data, index, sequence):
    if (
        type(io_type) is not int
        or not 0 <= io_type <= 0xFFFFFFFF
        or not isinstance(data, bytes)
        or len(data) > 1200
        or not 0 <= index <= 65535
    ):
        raise AvError("invalid control")
    p = header(12, 0, sequence, 40 + len(data))
    off = 16
    p[off + 1] = 0x70
    struct.pack_into("<HIII", p, off + 2, index, 1, 4 + len(data), index)
    struct.pack_into("<I", p, off + 20, io_type)
    p[off + 24 :] = data
    return bytes(p)


def heartbeat(sequence, count, newest=None, previous=None, now=None):
    p = header(9, 0, sequence, 24)
    if previous is None:
        p[8:14] = b"\xff" * 6
    else:
        struct.pack_into(
            "<HHI", p, 8, previous, 0xFFFF if newest is None else newest, 1
        )
    struct.pack_into(
        "<HH",
        p,
        18,
        count & 65535,
        int((time.monotonic() if now is None else now) * 1000) & 65535,
    )
    return bytes(p)


def probe(sequence, first=True, now=None):
    p = header(10, 8, sequence, 16)
    struct.pack_into(
        "<HHI",
        p,
        8,
        int((time.monotonic() if now is None else now) * 1000) & 65535,
        50,
        0x30 if first else 1,
    )
    return bytes(p)


def probe_ack(timestamp, count):
    p = header(11, 0, 0, 20)
    p[6] = 0x1F
    struct.pack_into("<HHH", p, 8, timestamp, count & 65535, count & 65535)
    return bytes(p)


def legacy_ioctrl(io_type, data, sequence):
    if (
        type(io_type) is not int
        or not 0 <= io_type <= 0xFFFFFFFF
        or not isinstance(data, bytes)
        or len(data) > 1200
    ):
        raise AvError("invalid control")
    p = header(0, 0x70, sequence, 32 + len(data))
    off = 8
    p[off + 1] = 0x70
    struct.pack_into("<HIII", p, off + 2, 0, 1, 4 + len(data), 0)
    struct.pack_into("<I", p, off + 20, io_type)
    p[off + 24 :] = data
    return bytes(p)


def legacy_ack(sequence, packet_sequence, count):
    p = header(11, 0, sequence, 20)
    struct.pack_into("<HHH", p, 8, packet_sequence, 1, count & 65535)
    return bytes(p)


class LegacyFrames:
    """Bounded legacy video assembly; a new frame discards the old one."""

    def __init__(self):
        self.number = None
        self.parts = {}
        self.count = 0
        self.total = 0

    def add(self, packet):
        if len(packet) < 8:
            raise AvError("short legacy packet")
        kind, flag = packet[0], packet[1]
        extra = 8 if flag & 8 else 0
        off = 8 + extra
        start = 28 + extra
        if kind != 1 and not 3 <= kind <= 8:
            return None
        if (flag if kind == 1 else kind) == 4:
            return None
        if len(packet) <= start:
            raise AvError("short legacy slice")
        idx, count = struct.unpack_from("<HH", packet, off + 2)
        length = struct.unpack_from("<H", packet, off + 8)[0]
        number = struct.unpack_from("<I", packet, off + 12)[0]
        if (
            not 1 <= count <= MAX_SLICES
            or idx >= count
            or not length
            or start + length > len(packet)
        ):
            raise AvError("invalid legacy slice")
        if number != self.number:
            self.number = number
            self.parts = {}
            self.count = count
            self.total = 0
        if count != self.count:
            raise AvError("inconsistent legacy frame")
        data = packet[start : start + length]
        if idx in self.parts:
            if self.parts[idx] != data:
                raise AvError("conflicting legacy slice")
            return None
        self.parts[idx] = data
        self.total += len(data)
        if self.total > MAX_FRAME:
            raise AvError("legacy frame too large")
        if len(self.parts) != count:
            return None
        result = b"".join(self.parts[i] for i in range(count))
        self.parts = {}
        self.number = None
        self.total = 0
        if len(result) > 16 and (
            result[16:18] == b"\xff\xd8"
            or result[16:19] == b"\0\0\1"
            or result[16:20] == b"\0\0\0\1"
        ):
            result = result[16:]
        return result


def parse_slice(data):
    if not isinstance(data, bytes) or len(data) < 20:
        raise AvError("short slice")
    last = data[1] == 1
    count = struct.unpack_from("<H", data, 4)[0]
    field = struct.unpack_from("<H", data, 6)[0]
    length = struct.unpack_from("<H", data, 8)[0]
    frame = struct.unpack_from("<I", data, 12)[0]
    if not 1 <= count <= MAX_SLICES or not length or 20 + length > len(data):
        raise AvError("invalid slice")
    idx = count - 1 if last else field
    if idx >= count:
        raise AvError("invalid slice index")
    return {
        "kind": data[0],
        "count": count,
        "index": idx,
        "info_len": field if last else 0,
        "frame": frame,
        "data": data[20 : 20 + length],
    }


class Frames:
    """Assemble bounded frame slices; never return incomplete or conflicting data."""

    def __init__(self):
        self.pending = {}
        self.total = 0
        self.completed = deque(maxlen=256)

    def add(self, data):
        piece = parse_slice(data)
        number = piece["frame"]
        if number in self.completed:
            return None
        if number not in self.pending:
            if len(self.pending) >= MAX_GROUPS:
                raise AvError("too many incomplete frames")
            self.pending[number] = {
                "count": piece["count"],
                "parts": {},
                "info": 0,
                "kind": piece["kind"],
            }
        frame = self.pending[number]
        if frame["count"] != piece["count"] or (
            frame["kind"] != piece["kind"]
            and not {frame["kind"], piece["kind"]} <= {5, 6, 7}
        ):
            raise AvError("inconsistent frame")
        existing = frame["parts"].get(piece["index"])
        if existing is not None:
            if existing != piece["data"]:
                raise AvError("conflicting duplicate slice")
            return None
        self.total += len(piece["data"])
        if self.total > MAX_FRAME:
            raise AvError("frame buffer too large")
        frame["parts"][piece["index"]] = piece["data"]
        if piece["info_len"]:
            frame["info"] = piece["info_len"]
        if len(frame["parts"]) != frame["count"]:
            return None
        assembled = b"".join(frame["parts"][i] for i in range(frame["count"]))
        self.total -= len(assembled)
        del self.pending[number]
        self.completed.append(number)
        if frame["info"]:
            if frame["info"] >= len(assembled):
                raise AvError("invalid frame trailer")
            assembled = assembled[: -frame["info"]]
        return assembled


class OrderedFrames:
    """Hold control frames until every earlier observed frame is complete.

    Unlike source video playback, file control cannot discard a missing frame.
    Frame identifiers use serial-number arithmetic and wrap at 32 bits.
    """

    def __init__(self):
        self.pending = {}
        self.total = 0
        self.expected = None

    def add(self, data):
        piece = parse_slice(data)
        number = piece["frame"]
        if self.expected is None:
            self.expected = number
        distance = (number - self.expected) & 0xFFFFFFFF
        if distance == 0x80000000:
            raise AvError("ambiguous frame sequence")
        if distance > 0x80000000:
            return []
        frame = self.pending.get(number)
        if frame is None:
            if len(self.pending) >= CTRL_MAX_PENDING:
                raise AvError("too many pending control frames")
            frame = {
                "count": piece["count"],
                "parts": {},
                "info": 0,
                "kind": piece["kind"],
                "size": 0,
            }
        if frame["count"] != piece["count"] or (
            frame["kind"] != piece["kind"]
            and not {frame["kind"], piece["kind"]} <= {5, 6, 7}
        ):
            raise AvError("inconsistent frame")
        existing = frame["parts"].get(piece["index"])
        if existing is not None:
            if existing != piece["data"] or (
                piece["info_len"] and frame["info"] != piece["info_len"]
            ):
                raise AvError("conflicting duplicate slice")
            return []
        size = len(piece["data"])
        if frame["size"] + size > CTRL_MAX_FRAME:
            raise AvError("control frame too large")
        if self.total + size > CTRL_MAX_TOTAL:
            raise AvError("control frame buffer too large")
        self.pending[number] = frame
        frame["parts"][piece["index"]] = piece["data"]
        frame["size"] += size
        self.total += size
        if piece["info_len"]:
            frame["info"] = piece["info_len"]
        ready = []
        while (head := self.pending.get(self.expected)) is not None and len(
            head["parts"]
        ) == head["count"]:
            assembled = b"".join(head["parts"][i] for i in range(head["count"]))
            if head["info"]:
                if head["info"] >= len(assembled):
                    raise AvError("invalid frame trailer")
                assembled = assembled[: -head["info"]]
            self.total -= head["size"]
            del self.pending[self.expected]
            self.expected = (self.expected + 1) & 0xFFFFFFFF
            if head["kind"] != 4:
                ready.append(assembled)
        return ready


class FecGroups:
    """Track data/parity groups and recover lost slices under strict bounds."""

    def __init__(self):
        self.groups = {}
        self.newest = None
        self.total = 0

    def add(self, packet):
        if (
            not isinstance(packet, bytes)
            or len(packet) < 16
            or packet[0] != 12
            or struct.unpack_from("<H", packet, 2)[0] != 11
        ):
            raise AvError("invalid framed packet")
        off = 16 if packet[1] & 8 else 8
        if len(packet) < off + 8:
            raise AvError("short group")
        group, idx, k, m = struct.unpack_from("<HBBI", packet, off)
        body = packet[off + 8 :]
        if k == 0:
            return []
        if k > 64 or m > 255 - k or idx >= k + m or not body or len(body) > 16384:
            raise AvError("invalid FEC group")
        if self.newest is None:
            self.newest = group
        diff = ((group - self.newest + 32768) & 65535) - 32768
        if diff < -MAX_GROUPS:
            return []
        if diff > 0:
            self.newest = group
            self.groups = {
                n: g
                for n, g in self.groups.items()
                if ((group - n) & 65535) <= MAX_GROUPS
            }
            self.total = sum(
                len(block)
                for g in self.groups.values()
                for block in g["blocks"]
                if block is not None
            )
        if group not in self.groups:
            if len(self.groups) >= MAX_GROUPS + 1:
                raise AvError("too many FEC groups")
            self.groups[group] = {
                "k": k,
                "m": m,
                "blocks": [None] * (k + m),
                "length": None,
                "closed": False,
            }
        g = self.groups[group]
        if g["k"] != k or g["m"] != m:
            raise AvError("inconsistent FEC group")
        if g["closed"]:
            return []
        if g["blocks"][idx] is not None:
            old = g["blocks"][idx]
            repeated = (
                body
                if idx < k
                else body[20 : 20 + len(old)]
                if len(body) >= 20
                else b""
            )
            if old != repeated:
                raise AvError("conflicting FEC block")
            return []
        output = []
        if idx < k:
            parse_slice(body)
            g["blocks"][idx] = body
            self.total += len(body)
            output.append(body)
        else:
            if len(body) < 20:
                raise AvError("short parity packet")
            length = struct.unpack_from("<H", body, 8)[0]
            if (
                not length
                or 20 + length > len(body)
                or (g["length"] is not None and g["length"] != length)
            ):
                raise AvError("invalid parity length")
            g["length"] = length
            g["blocks"][idx] = body[20 : 20 + length]
            self.total += length
        if self.total > 8 * 1024 * 1024:
            raise AvError("FEC buffer too large")
        if all(x is not None for x in g["blocks"][:k]):
            g["closed"] = True
        elif g["length"] is not None and sum(x is not None for x in g["blocks"]) >= k:
            length = g["length"]
            blocks = []
            for block in g["blocks"]:
                if block is None:
                    blocks.append(None)
                elif len(block) > length:
                    raise AvError("FEC length mismatch")
                else:
                    blocks.append(block.ljust(length, b"\0"))
            recovered = fec.recover(blocks, k, length)
            for i, block in enumerate(recovered):
                if g["blocks"][i] is None:
                    part = parse_slice(block)
                    output.append(block[: 20 + len(part["data"])])
            g["closed"] = True
        return output
