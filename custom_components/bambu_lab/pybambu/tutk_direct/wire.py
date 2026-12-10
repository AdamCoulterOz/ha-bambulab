# SPDX-License-Identifier: MIT
"""Bounded TUTK IOTC datagram framing and wire obfuscation.

Wire facts: Open Bamboo Networking 77de55a8, IotcClient.cpp:201-552.
This is not encryption; DTLS authenticates the subsequently exchanged data.
"""

import struct


class WireError(ValueError):
    """Malformed IOTC datagram."""


_KEY = b"Charlie is the d"
_PERM = (7, 4, 3, 2, 1, 6, 5, 0)
_MASK = 0xFFFFFFFF


def _rol(x, n):
    return ((x << n) | (x >> (32 - n))) & _MASK


def _ror(x, n):
    return ((x >> n) | (x << (32 - n))) & _MASK


def _encode_block(data):
    raw = struct.unpack("<4I", data)
    key = struct.unpack("<4I", _KEY)
    d = [_ror(raw[i], n) ^ key[i] for i, n in enumerate((1, 5, 9, 13))]
    t = struct.pack("<4I", *d)
    out = [
        _ror(t[15] << 24 | t[8] << 16 | t[9] << 8 | t[11], 3),
        _ror(t[14] << 24 | t[12] << 16 | t[10] << 8 | t[13], 7),
        _ror(t[0] << 24 | t[5] << 16 | t[1] << 8 | t[2], 11),
        _ror(t[3] << 24 | t[7] << 16 | t[4] << 8 | t[6], 15),
    ]
    return struct.pack("<4I", *out)


def _decode_block(data):
    o = struct.unpack("<4I", data)
    t0, t1, t2, t3 = (_rol(o[i], n) for i, n in enumerate((3, 7, 11, 15)))
    t = bytes(
        (
            t2 >> 24 & 255,
            t2 >> 8 & 255,
            t2 & 255,
            t3 >> 24 & 255,
            t3 >> 8 & 255,
            t2 >> 16 & 255,
            t3 & 255,
            t3 >> 16 & 255,
            t0 >> 16 & 255,
            t0 >> 8 & 255,
            t1 >> 8 & 255,
            t0 & 255,
            t1 >> 16 & 255,
            t1 & 255,
            t1 >> 24 & 255,
            t0 >> 24 & 255,
        )
    )
    d = struct.unpack("<4I", t)
    key = struct.unpack("<4I", _KEY)
    return struct.pack(
        "<4I", *(_rol(d[i] ^ key[i], n) for i, n in enumerate((1, 5, 9, 13)))
    )


def transform(data, *, decode=False):
    """Transform a complete control packet or an explicitly bounded prefix."""
    if not isinstance(data, bytes) or len(data) > 65535:
        raise WireError("invalid datagram")
    out = bytearray(data)
    end = len(out) // 16 * 16
    for i in range(0, end, 16):
        out[i : i + 16] = (_decode_block if decode else _encode_block)(out[i : i + 16])
    if len(out) - end == 8:
        original = out[end:]
        tail = bytearray(8)
        for i, p in enumerate(_PERM):
            if decode:
                tail[p] = original[i] ^ _KEY[p]
            else:
                tail[i] = original[p] ^ _KEY[p]
        out[end:] = tail
    else:
        for i in range(end, len(out)):
            out[i] ^= _KEY[i % 16]
    return bytes(out)


def encode_dtls(record, token, sequence, *, relay=False, tag=0, epoch=0):
    if (
        not isinstance(record, bytes)
        or not 1 <= len(record) <= 65523
        or not isinstance(token, bytes)
        or len(token) != 8
        or type(sequence) is not int
        or not 0 <= sequence <= 65535
        or type(epoch) is not int
        or not 0 <= epoch <= 65535
        or type(tag) is not int
        or not 0 <= tag <= 0xFFFFFF
    ):
        raise WireError("invalid DTLS frame")
    pkt = bytearray(28 + len(record))
    pkt[:4] = b"\x04\x02\x1c\x0b"
    struct.pack_into("<HH", pkt, 4, len(record) + 12, sequence)
    if relay:
        pkt[8:11] = b"\x04\x05\x24"
        pkt[12:15] = tag.to_bytes(3, "little")
        pkt[15] = 1
    else:
        pkt[8:11] = b"\x07\x04\x21"
        pkt[12:14] = token[:2]
        pkt[15] = 1
        struct.pack_into(">H", pkt, 17, epoch)
    pkt[16] = 12
    pkt[20:28] = token
    pkt[28:] = record
    n = min(len(pkt), 64)
    return transform(bytes(pkt[:n])) + bytes(pkt[n:])


def decode_datagram(data):
    """Decode header and the appropriate bounded control/data prefix."""
    if not isinstance(data, bytes) or not 16 <= len(data) <= 65535:
        raise WireError("invalid datagram length")
    head = transform(data[:16], decode=True)
    if head[:2] != b"\x04\x02":
        raise WireError("invalid datagram header")
    end = min(len(data), 64) if head[3] == 11 else len(data)
    decoded = head + transform(data[16:end], decode=True) + data[end:]
    length = struct.unpack_from("<H", decoded, 4)[0]
    if length != len(decoded) - 16:
        raise WireError("invalid datagram payload length")
    return decoded


def decode_dtls(data, token, *, expected_peer, source):
    if source != expected_peer:
        raise WireError("unexpected peer")
    frame = decode_datagram(data)
    if len(frame) < 29 or frame[3] != 11 or frame[16] != 12 or frame[20:28] != token:
        raise WireError("invalid DTLS envelope")
    if frame[8:11] not in (b"\x08\x04\x12", b"\x07\x04\x21", b"\x03\x05\x42"):
        raise WireError("unexpected DTLS message")
    if frame[28] not in (0x14, 0x15, 0x16, 0x17):
        raise WireError("invalid DTLS record")
    return frame[28:]


def _control(kind, size):
    if len(kind) != 3 or size < 16 or size > 1024:
        raise WireError("invalid control frame")
    packet = bytearray(size)
    packet[:4] = b"\x04\x02\x1c\x02"
    struct.pack_into("<I", packet, 4, size - 16)
    packet[8:11] = kind
    return packet


def _uid(value):
    if (
        not isinstance(value, str)
        or len(value) != 20
        or not value.isascii()
        or not value.isalnum()
    ):
        raise WireError("invalid UID")
    return value.upper().encode("ascii")


def _authkey(value):
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= 256
        or not value.isascii()
        or any(not 33 <= ord(c) <= 126 for c in value)
    ):
        raise WireError("invalid auth key")
    return value.encode("ascii")[:8]


def relay_join(uid, relay_id):
    if (
        not isinstance(relay_id, str)
        or not 1 <= len(relay_id) <= 16
        or not relay_id.isascii()
        or not relay_id.isalnum()
    ):
        raise WireError("invalid relay id")
    p = _control(b"\x07\x10\x18", 54)
    p[16:36] = _uid(uid)
    p[36 : 36 + len(relay_id)] = relay_id.encode("ascii")
    p[52] = 6
    return transform(bytes(p))


def control_auth(uid, authkey):
    p = _control(b"\x14\x02\x24", 48)
    p[16:36] = _uid(uid)
    a = _authkey(authkey)
    p[40 : 40 + len(a)] = a
    return transform(bytes(p))


def control_token(uid, token, authkey):
    if not isinstance(token, bytes) or len(token) != 8:
        raise WireError("invalid session token")
    p = _control(b"\x0a\x02\x24", 64)
    p[16:36] = _uid(uid)
    p[36:44] = token
    p[44] = 0x3C
    a = _authkey(authkey)
    p[56 : 56 + len(a)] = a
    return transform(bytes(p))


def control_probe(transaction):
    if not isinstance(transaction, bytes) or len(transaction) != 8:
        raise WireError("invalid transaction")
    p = _control(b"\x03\x80\x3f", 24)
    p[16:24] = transaction
    return transform(bytes(p))


def control_peer(uid, token, step):
    if not isinstance(token, bytes) or len(token) != 8 or step not in (1, 2, 4):
        raise WireError("invalid peer control")
    p = _control(bytes((step, 4, 0x33)), 52)
    p[16:36] = _uid(uid)
    p[36:44] = token
    return transform(bytes(p))


def control_session(token, closing=False):
    if not isinstance(token, bytes) or len(token) != 8:
        raise WireError("invalid session token")
    p = _control(bytes((0x17 if closing else 0x27, 4, 0x21)), 24)
    p[3] = 10
    p[16:24] = token
    return transform(bytes(p))


def relay_ack(uid, token, tag):
    if (
        not isinstance(token, bytes)
        or len(token) != 8
        or type(tag) is not int
        or not 0 <= tag <= 0xFFFFFFFF
    ):
        raise WireError("invalid relay ack")
    p = _control(b"\x0c\x03\x24", 44)
    struct.pack_into("<I", p, 12, tag)
    p[16:36] = _uid(uid)
    p[36:44] = token
    return transform(bytes(p))


def relay_pong(frame):
    if len(frame) != 24 or frame[8:11] != b"\x23\x05\x42":
        raise WireError("invalid relay ping")
    p = bytearray(frame)
    p[2] = 0x1C
    p[8:11] = b"\x24\x05\x24"
    return transform(bytes(p))


def parse_addresses(frame, *, candidates=False, port=None, exclude_port=None):
    """Return bounded IPv4 endpoint records from the appropriate wire layout."""
    import socket

    if not isinstance(frame, bytes) or not 16 <= len(frame) <= 1024:
        raise WireError("invalid address response")
    offsets = range(36, len(frame) - 7, 16) if candidates else range(16, len(frame) - 7)
    required_port = port
    out = []
    for off in offsets:
        raw = frame[off : off + 8]
        if raw[1] != 0 or raw[0] not in ((0, 2) if candidates else (2,)):
            continue
        port = int.from_bytes(raw[2:4], "big")
        address = socket.inet_ntoa(raw[4:8])
        if not port or address == "0.0.0.0":
            continue
        if required_port is not None and port != required_port:
            continue
        if exclude_port is not None and port == exclude_port:
            continue
        ep = (address, port)
        if ep not in out:
            out.append(ep)
        if len(out) >= 4:
            break
    return out


def _endpoint(address):
    import ipaddress

    if (
        not isinstance(address, tuple)
        or len(address) != 2
        or type(address[1]) is not int
        or not 1 <= address[1] <= 65535
    ):
        raise WireError("invalid endpoint")
    try:
        packed = ipaddress.IPv4Address(address[0]).packed
    except ValueError, TypeError:
        raise WireError("invalid endpoint") from None
    return address[1].to_bytes(2, "big") + packed


def registration(uid, token, local, reflexive):
    if not isinstance(token, bytes) or len(token) != 8:
        raise WireError("invalid session token")
    p = _control(b"\x04\x08\x24", 544)
    p[16:36] = _uid(uid)
    p[52:68] = bytes.fromhex("0002ff04a6ffffff0000000004030304")
    p[68:76] = token
    p[78:84] = _endpoint(local)
    p[140] = 2
    p[142:148] = _endpoint(reflexive)
    p[540:544] = bytes.fromhex("42020000")
    return transform(bytes(p))


def announce(uid, token, authkey, local):
    if not isinstance(token, bytes) or len(token) != 8:
        raise WireError("invalid session token")
    p = _control(b"\x03\x02\x34", 288)
    p[16:36] = _uid(uid)
    p[38:44] = _endpoint(local)
    p[100:108] = token
    p[108] = 2
    a = _authkey(authkey)
    p[272 : 272 + len(a)] = a
    return transform(bytes(p))


def request_relay(uid, token):
    if not isinstance(token, bytes) or len(token) != 8:
        raise WireError("invalid session token")
    p = _control(b"\x09\x02\x24", 60)
    p[16:36] = _uid(uid)
    p[36:44] = token
    p[44] = 1
    p[48:60] = bytes.fromhex("040303041c00000002000000")
    return transform(bytes(p))


def relay_knock(uid, token, directed=True):
    if not isinstance(token, bytes) or len(token) != 8:
        raise WireError("invalid session token")
    p = _control(b"\x01\x06\x21", 88)
    p[16:36] = _uid(uid)
    struct.pack_into("<I", p, 52, 0x04030304)
    p[56:64] = token
    flags = (
        "0200000000000000000000000000000063041313040c0c63"
        if directed
        else "0100000000000000000064643535366363041313660c0c05"
    )
    p[64:88] = bytes.fromhex(flags)
    return transform(bytes(p))


def relay_close(token, tag, cookie=None):
    if (
        not isinstance(token, bytes)
        or len(token) != 8
        or type(tag) is not int
        or not 0 < tag <= 0xFFFFFFFF
        or (cookie is not None and (not isinstance(cookie, bytes) or len(cookie) != 8))
    ):
        raise WireError("invalid relay close")
    p = _control(b"\x14\x05\x24", 24)
    p[3] = 10
    struct.pack_into("<I", p, 12, tag)
    p[16:24] = cookie if cookie is not None else token
    return transform(bytes(p))


def lan_search(uid, token, authkey):
    """Build source-compatible LAN lookup with no password or account secret."""
    if not isinstance(token, bytes) or len(token) != 8:
        raise WireError("invalid session token")
    p = _control(b"\x01\x06\x21", 88)
    p[16:36] = _uid(uid)
    struct.pack_into("<I", p, 52, 0x04030304)
    p[56:64] = token
    p[64] = 1
    lookup = _authkey(authkey)
    p[74 : 74 + len(lookup)] = lookup
    return transform(bytes(p))
