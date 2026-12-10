"""Independent observed FEC vector and malformed IOTC transport tests."""

import struct

import pytest
from pybambu.tutk_direct import av, fec, wire


def test_observed_parity_vector_and_multiple_loss_recovery():
    unit = [bytes(int(i == j) for j in range(20)) for i in range(20)]
    assert fec.encode(unit, 20) == bytes.fromhex(
        "8fae5b70d0cd544339a3c9581bbbb3181b1c1214"
    )
    data = [bytes((i * 13 + j * 19) % 256 for j in range(32)) for i in range(16)]
    blocks = data + [fec.encode(data, 16), fec.encode(data, 17)]
    blocks[3] = blocks[11] = None
    assert fec.recover(blocks, 16, 32) == data
    blocks[0] = None
    with pytest.raises(fec.FecError):
        fec.recover(blocks, 16, 32)


@pytest.mark.parametrize("size", list(range(1, 100)) + [256, 544])
def test_transcode_roundtrip(size):
    value = bytes(i % 256 for i in range(size))
    assert wire.transform(wire.transform(value), decode=True) == value


def test_dtls_envelope_peer_length_and_token():
    token = b"12345678"
    record = b"\x16" + bytes(range(1, 40))
    outbound = wire.encode_dtls(record, token, 11)
    raw = bytearray(wire.decode_datagram(outbound))
    raw[8:11] = b"\x08\x04\x12"
    inbound = wire.transform(bytes(raw[:64])) + bytes(raw[64:])
    assert (
        wire.decode_dtls(
            inbound,
            token,
            expected_peer=("192.0.2.1", 1234),
            source=("192.0.2.1", 1234),
        )
        == record
    )
    with pytest.raises(wire.WireError):
        wire.decode_dtls(
            inbound,
            token,
            expected_peer=("192.0.2.1", 1234),
            source=("192.0.2.2", 1234),
        )
    with pytest.raises(wire.WireError):
        wire.decode_dtls(
            inbound,
            b"wrongtok",
            expected_peer=("192.0.2.1", 1234),
            source=("192.0.2.1", 1234),
        )
    raw[4:6] = struct.pack("<H", 4)
    with pytest.raises(wire.WireError):
        wire.decode_datagram(wire.transform(bytes(raw[:64])) + bytes(raw[64:]))


def test_control_reply_bounds_correlation_and_checksum():
    import json

    from pybambu.tutk_direct import control

    op = {"operation": "download", "path": "/safe/file.3mf"}
    reply = control.Reply(op)
    data = b"abc"
    meta = {
        "cmdtype": 4,
        "sequence": 1,
        "result": 0,
        "reply": {
            "offset": 0,
            "size": 3,
            "total": 3,
            "file_md5": "900150983cd24fb0d6963f7d28e17f72",
        },
    }
    result = reply.consume(json.dumps(meta).encode() + b"\n\n" + data)
    assert result["bytes"] == data and result["md5"] == meta["reply"]["file_md5"]
    with pytest.raises(control.ControlError):
        reply.consume(json.dumps(meta).encode() + b"\n\n" + data)
    meta["reply"]["offset"] = 1
    with pytest.raises(control.ControlError):
        control.Reply(op).consume(json.dumps(meta).encode() + b"\n\n" + data)
    with pytest.raises(control.ControlError):
        control.request({"operation": "download", "path": "/x/../private"})


def test_av_framing_and_frame_reassembly():
    from pybambu.tutk_direct import av

    def part(i, last, data):
        p = bytearray(20 + len(data))
        p[0] = 5
        p[1] = int(last)
        struct.pack_into("<HHH", p, 4, 2, 0 if last else i, len(data))
        struct.pack_into("<I", p, 12, 3)
        p[20:] = data
        return bytes(p)

    frame = av.Frames()
    assert frame.add(part(1, True, b"b")) is None
    assert frame.add(part(0, False, b"a")) == b"ab"
    with pytest.raises(av.AvError):
        av.parse_slice(bytes(19))
    ctrl = av.ioctrl(0x3001, b"{}", 0, 1)
    assert struct.unpack_from("<I", ctrl, 36)[0] == 0x3001 and ctrl[40:] == b"{}"


def test_transcode_original_cpp_oracle_vector():
    # Produced from pinned IotcClient.cpp using input bytes 0..63.
    expected = bytes.fromhex(
        "debe8d014a30803a2d6b181c00e6ba88dfbf8c115b30813b2c7b191d01f7ba89dcbcaf016a3282380f6b1a1e02c6b88addbdae117b3283390e7b1b1f03d7b88b"
    )
    assert wire.transform(bytes(range(64))) == expected
    assert wire.transform(expected, decode=True) == bytes(range(64))


def test_fec_packet_recovers_lost_frame_slice():
    from pybambu.tutk_direct import av

    def slice_packet(index, last, value):
        s = bytearray(21)
        s[0] = 5
        s[1] = int(last)
        struct.pack_into("<HHH", s, 4, 2, 0 if last else index, 1)
        struct.pack_into("<I", s, 12, 17)
        s[20:] = value
        return bytes(s)

    data = [slice_packet(0, False, b"a"), slice_packet(1, True, b"b")]
    parity = fec.encode(data, 2)

    def packet(index, body):
        p = av.header(12, 0, index, 16 + len(body))
        struct.pack_into("<HBBI", p, 8, 8, index, 2, 1)
        p[16:] = body
        return bytes(p)

    parity_header = bytearray(20)
    struct.pack_into("<H", parity_header, 8, len(parity))
    groups = av.FecGroups()
    frames = av.Frames()
    first = groups.add(packet(0, data[0]))
    assert len(first) == 1 and frames.add(first[0]) is None
    recovered = groups.add(packet(2, bytes(parity_header) + parity))
    assert len(recovered) == 1
    assert frames.add(recovered[0]) == b"ab"
    assert groups.add(packet(2, bytes(parity_header) + parity)) == []


def test_malformed_frame_and_fec_cannot_exceed_bounds():
    from pybambu.tutk_direct import av

    payload = bytearray(21)
    payload[0] = 5
    struct.pack_into("<HHH", payload, 4, 5000, 0, 1)
    with pytest.raises(av.AvError):
        av.parse_slice(bytes(payload))
    group = av.header(12, 0, 0, 17)
    struct.pack_into("<HBBI", group, 8, 0, 0, 65, 1)
    group[16] = 1
    with pytest.raises(av.AvError):
        av.FecGroups().add(bytes(group))


def test_dns_correlation_alias_and_malformed_pointers():
    from pybambu.tutk_direct import dns

    tid = b"\x12\x34"
    q = dns._name("us-m1.iotcplatform.com") + bytes.fromhex("00010001")
    header = tid + bytes.fromhex("81800001000100000000")
    response = header + q + bytes.fromhex("c00c000100010000003c0004c0000201")
    assert dns.parse(response, tid, "us-m1.iotcplatform.com") == ["192.0.2.1"]
    with pytest.raises(dns.DnsError):
        dns.parse(response, b"\x00\x00", "us-m1.iotcplatform.com")
    with pytest.raises(dns.DnsError):
        dns.parse(response[:-1], tid, "us-m1.iotcplatform.com")
    bad = (
        tid
        + bytes.fromhex("81800001000000000000")
        + b"\xc0\x0c"
        + bytes.fromhex("00010001")
    )
    with pytest.raises(dns.DnsError):
        dns.parse(bad, tid, "us-m1.iotcplatform.com")


def test_lan_search_original_cpp_oracle_and_bounded_lookup():
    expected = bytes.fromhex(
        "6e4c9d8c40d140ca2d2de82dc0e6cadcca8ad9020d2594ce796a0c2814a04fbc6e2e8d8c40d040ca386d0d2940b0cbd84d0dbe9a75a313492d6e280c00e48ae86e38fd843466069d2d6d280c40e4cbd8206c72615865693a"
    )
    packet = wire.lan_search(
        "ABCDEFGHIJKLMNOPQRST", b"12345678", "authkey0-extra-private"
    )
    assert packet == expected
    decoded = wire.decode_datagram(packet)
    assert decoded[74:82] == b"authkey0" and b"extra-private" not in decoded
    assert decoded[16:36] == b"ABCDEFGHIJKLMNOPQRST" and decoded[56:64] == b"12345678"


def test_download_continuations_can_omit_md5_but_terminal_must_supply_matching_md5():
    import hashlib
    import json

    from pybambu.tutk_direct import control

    op = {"operation": "download", "path": "/safe/file.3mf"}

    def frame(offset, body, result, digest=None, total=6):
        reply = {"offset": offset, "size": len(body), "total": total}
        if digest is not None:
            reply["file_md5"] = digest
        return (
            json.dumps(
                {"cmdtype": 4, "sequence": 1, "result": result, "reply": reply}
            ).encode()
            + b"\n\n"
            + body
        )

    digest = hashlib.md5(b"abcdef").hexdigest()
    reader = control.Reply(op)
    assert reader.consume(frame(0, b"abc", 1)) is None
    assert reader.consume(frame(3, b"def", 0, digest)) == {
        "kind": "download",
        "bytes": b"abcdef",
        "md5": digest,
    }
    reader = control.Reply(op)
    reader.consume(frame(0, b"abc", 1))
    with pytest.raises(control.ControlError, match="invalid file fragment"):
        reader.consume(frame(3, b"def", 0))
    reader = control.Reply(op)
    reader.consume(frame(0, b"abc", 1))
    with pytest.raises(control.ControlError, match="checksum"):
        reader.consume(frame(3, b"def", 0, "0" * 32))
    reader = control.Reply(op)
    reader.consume(frame(0, b"abc", 1, digest))
    with pytest.raises(control.ControlError, match="inconsistent"):
        reader.consume(frame(3, b"def", 0, "0" * 32))
    reader = control.Reply(op)
    reader.consume(frame(0, b"abc", 1))
    with pytest.raises(control.ControlError, match="invalid file fragment"):
        reader.consume(frame(2, b"def", 0, digest))


def ordered_slice(number, data, *, index=0, count=1, kind=5):
    part = bytearray(20 + len(data))
    part[0] = kind
    part[1] = int(index == count - 1)
    struct.pack_into("<HHH", part, 4, count, 0 if part[1] else index, len(data))
    struct.pack_into("<I", part, 12, number)
    part[20:] = data
    return bytes(part)


def test_ordered_frames_wrap_duplicates_audio_and_gap():
    frames = av.OrderedFrames()
    assert frames.add(ordered_slice(0xFFFFFFFE, b"a")) == [b"a"]
    assert frames.add(ordered_slice(0, b"c")) == []
    assert frames.add(ordered_slice(0, b"c")) == []
    assert frames.add(ordered_slice(0xFFFFFFFF, b"ignored", kind=4)) == [b"c"]
    assert frames.add(ordered_slice(0xFFFFFFFF, b"ignored", kind=4)) == []
    assert frames.add(ordered_slice(2, b"e")) == []
    assert frames.add(ordered_slice(1, b"d")) == [b"d", b"e"]
    assert not frames.pending and frames.total == 0
    with pytest.raises(av.AvError, match="ambiguous"):
        frames.add(ordered_slice((frames.expected + 0x80000000) & 0xFFFFFFFF, b"x"))


def test_ordered_frames_bounds_preserve_missing_head(monkeypatch):
    assert (av.CTRL_MAX_PENDING, av.CTRL_MAX_FRAME, av.CTRL_MAX_TOTAL) == (
        16,
        4 * 1024 * 1024,
        16 * 1024 * 1024,
    )
    frames = av.OrderedFrames()
    assert frames.add(ordered_slice(0, b"a", index=0, count=2)) == []
    for number in range(1, 16):
        assert frames.add(ordered_slice(number, b"x")) == []
    with pytest.raises(av.AvError, match="too many pending"):
        frames.add(ordered_slice(16, b"x"))
    assert frames.add(ordered_slice(0, b"b", index=1, count=2)) == [b"ab"] + [b"x"] * 15
    monkeypatch.setattr(av, "CTRL_MAX_FRAME", 5)
    monkeypatch.setattr(av, "CTRL_MAX_TOTAL", 7)
    frames = av.OrderedFrames()
    frames.add(ordered_slice(0, b"aaa", index=0, count=2))
    with pytest.raises(av.AvError, match="frame too large"):
        frames.add(ordered_slice(0, b"bbb", index=1, count=2))
    frames.add(ordered_slice(1, b"bbbb"))
    with pytest.raises(av.AvError, match="buffer too large"):
        frames.add(ordered_slice(2, b"c"))
    assert frames.total == 7 and set(frames.pending) == {0, 1}


def test_camera_frames_still_deliver_later_complete_frame_immediately():
    frames = av.Frames()
    assert frames.add(ordered_slice(0, b"a", index=0, count=2)) is None
    assert frames.add(ordered_slice(1, b"jpeg")) == b"jpeg"
