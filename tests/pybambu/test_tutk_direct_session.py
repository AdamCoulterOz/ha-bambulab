"""Synthetic DTLS/session tests; no vendor network or credentials."""

import asyncio
import json
import struct
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from pybambu.tutk_direct import av, session


def framed(payload, number=7, group=1):
    piece = bytearray(20 + len(payload))
    piece[0] = 5
    piece[1] = 1
    struct.pack_into("<HHH", piece, 4, 1, 0, len(payload))
    struct.pack_into("<I", piece, 12, number)
    piece[20:] = payload
    packet = av.header(12, 0, group, 16 + len(piece))
    struct.pack_into("<HBBI", packet, 8, group, 0, 1, 0)
    packet[16:] = piece
    return bytes(packet)


def accepted():
    packet = av.header(0, 0x21, 1, 40)
    struct.pack_into("<I", packet, 36, 1)
    return bytes(packet)


class FakeDtls:
    def __init__(self, values):
        self.values = list(values)
        self.sent = []
        self.closed = False

    async def send(self, value):
        self.sent.append(value)

    async def receive(self, deadline):
        if self.values:
            return self.values.pop(0)
        await asyncio.sleep(0.01)
        return None

    def close(self):
        self.closed = True


def test_control_request_once_and_typed_list():
    async def run():
        reply = {
            "cmdtype": 1,
            "sequence": 1,
            "result": 0,
            "reply": {"file_lists": [{"name": "x.3mf", "size": 3}]},
        }
        dtls = FakeDtls([accepted(), framed(json.dumps(reply).encode())])
        cancel = threading.Event()
        result = await session._operation(
            dtls,
            {"passwd": "fixture"},
            {"operation": "list", "kind": "model", "storage": "internal"},
            cancel,
            time.monotonic() + 3,
        )
        assert result == {
            "kind": "list",
            "files": [{"type": "model", "name": "x.3mf", "size": 3}],
        }
        requests = [
            x
            for x in dtls.sent
            if len(x) > 40
            and x[0] == 12
            and struct.unpack_from("<I", x, 36)[0] == 0x3001
        ]
        assert len(requests) == 1

    asyncio.run(run())


def test_download_reordered_frames_keeps_offsets_and_terminal_checksum():
    import hashlib

    async def run():
        data = b"abcdefg"
        digest = hashlib.md5(data).hexdigest()

        def reply(index):
            metadata = {"offset": index, "size": 1, "total": len(data)}
            if index == 6:
                metadata["file_md5"] = digest
            return (
                json.dumps(
                    {
                        "cmdtype": 4,
                        "sequence": 1,
                        "result": int(index != 6),
                        "reply": metadata,
                    }
                ).encode()
                + b"\n\n"
                + data[index : index + 1]
            )

        order = [0, 1, 2, 3, 6, 4, 5]
        dtls = FakeDtls([accepted()] + [framed(reply(i), i, i + 1) for i in order])
        result = await session._operation(
            dtls,
            {"passwd": "fixture"},
            {"operation": "download", "path": "/safe/file"},
            threading.Event(),
            time.monotonic() + 3,
        )
        assert result == {
            "kind": "download",
            "bytes": data,
            "size": len(data),
            "md5": digest,
        }
        assert (
            sum(
                len(x) > 40
                and x[0] == 12
                and struct.unpack_from("<I", x, 36)[0] == 0x3001
                for x in dtls.sent
            )
            == 1
        )

    asyncio.run(run())


def test_cancel_with_missing_control_frame_does_not_replay():
    async def run():
        cancel = threading.Event()
        reply = {"cmdtype": 1, "sequence": 1, "result": 1, "reply": {"file_lists": []}}
        dtls = FakeDtls(
            [
                accepted(),
                framed(json.dumps(reply).encode(), 0, 1),
                framed(json.dumps(reply).encode(), 2, 2),
            ]
        )

        async def receive(deadline):
            if dtls.values:
                return dtls.values.pop(0)
            cancel.set()
            return None

        dtls.receive = receive
        with pytest.raises(session.DirectTutkError, match="cancel"):
            await session._operation(
                dtls,
                {"passwd": "fixture"},
                {"operation": "list", "kind": "model", "storage": "internal"},
                cancel,
                time.monotonic() + 3,
            )
        assert (
            sum(
                len(x) > 40
                and x[0] == 12
                and struct.unpack_from("<I", x, 36)[0] == 0x3001
                for x in dtls.sent
            )
            == 1
        )

    asyncio.run(run())


def test_cancel_never_sends_late_packet():
    async def run():
        cancel = threading.Event()
        cancel.set()
        dtls = FakeDtls([])
        with pytest.raises(session.DirectTutkError, match="cancelled"):
            await session._operation(
                dtls,
                {"passwd": "fixture"},
                {"operation": "camera"},
                cancel,
                time.monotonic() + 3,
            )
        assert not dtls.sent

    asyncio.run(run())


def test_camera_jpeg_single_frame():
    async def run():
        dtls = FakeDtls([accepted(), framed(b"\xff\xd8fixture\xff\xd9")])
        result = await session._operation(
            dtls,
            {"passwd": "fixture"},
            {"operation": "camera"},
            threading.Event(),
            time.monotonic() + 3,
        )
        assert result == {"kind": "camera", "bytes": b"\xff\xd8fixture\xff\xd9"}

    asyncio.run(run())


def test_synthetic_udp_rendezvous_and_socket_ownership():
    import socket

    from pybambu.tutk_direct import rendezvous, wire

    async def run():
        loop = asyncio.get_running_loop()
        server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        server.bind(("127.0.0.1", 0))
        server.setblocking(False)
        addr = server.getsockname()

        async def resolve(*args, **kwargs):
            return [addr]

        async def device():
            packet, src = await asyncio.wait_for(loop.sock_recvfrom(server, 2048), 2)
            assert wire.decode_datagram(packet)[8:11] == bytes.fromhex("071018")
            response = wire._control(bytes.fromhex("020612"), 24)
            await loop.sock_sendto(server, wire.transform(bytes(response)), src)
            knock, _ = await asyncio.wait_for(loop.sock_recvfrom(server, 2048), 2)
            assert wire.decode_datagram(knock)[8:11] == bytes.fromhex("010621")

        task = asyncio.create_task(device())
        try:
            with (
                patch(
                    "pybambu.tutk_direct.rendezvous.lan_discover",
                    new=AsyncMock(return_value=None),
                ),
                patch(
                    "pybambu.tutk_direct.rendezvous.dns.resolve", side_effect=resolve
                ),
            ):
                transport = await rendezvous.connect(
                    "ABCDEFGHIJKLMNOPQRST",
                    "fixture",
                    "us",
                    cancelled=lambda: False,
                    deadline=time.monotonic() + 3,
                )
            await task
            assert transport.peer.address == addr and not transport.closed
            transport.close()
            assert transport.closed and transport.sock.fileno() == -1
        finally:
            server.close()

    asyncio.run(run())


def test_public_api_settles_dtls_and_udp_after_success_and_cancel():
    from pybambu.tutk_direct.dtls import DtlsSession

    class Transport:
        def __init__(self):
            self.peer = SimpleNamespace(punched=False)
            self.closed = False

        async def aclose(self):
            self.closed = True

    async def run(cancel_early):
        cancel = threading.Event()
        transport = Transport()
        reply = {"cmdtype": 1, "sequence": 1, "result": 0, "reply": {"file_lists": []}}
        dtls = FakeDtls(
            [accepted(), framed(json.dumps(reply).encode())] if not cancel_early else []
        )
        if cancel_early:

            async def receive(_deadline):
                cancel.set()
                return None

            dtls.receive = receive
        fixture = {
            "uid": "ABCDEFGHIJKLMNOPQRST",
            "authkey": "fixture",
            "passwd": "fixture",
            "region": "us",
            "device": "fixture",
        }
        operation = {"operation": "list", "kind": "model", "storage": "internal"}
        with (
            patch(
                "pybambu.tutk_direct.rendezvous.connect",
                new=AsyncMock(return_value=transport),
            ),
            patch.object(DtlsSession, "connect", new=AsyncMock(return_value=dtls)),
        ):
            if cancel_early:
                with pytest.raises(session.DirectTutkError, match="cancel"):
                    await session.async_run_direct(
                        fixture,
                        operation,
                        cancelled=cancel,
                        deadline=time.monotonic() + 3,
                    )
            else:
                assert await session.async_run_direct(
                    fixture, operation, cancelled=cancel, deadline=time.monotonic() + 3
                ) == {"kind": "list", "files": []}
        assert dtls.closed and transport.closed

    asyncio.run(run(False))
    asyncio.run(run(True))


def test_local_ffmpeg_converts_synthetic_h264_without_network():
    import shutil
    import subprocess

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("local ffmpeg unavailable")
    process = subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=red:s=32x32:d=0.04",
            "-frames:v",
            "1",
            "-c:v",
            "libx264",
            "-f",
            "h264",
            "pipe:1",
        ],
        capture_output=True,
        timeout=10,
    )
    if process.returncode:
        pytest.skip("fixture encoder unavailable")

    async def run():
        data = await session._jpeg(
            process.stdout, threading.Event(), time.monotonic() + 10
        )
        assert data.startswith(b"\xff\xd8") and data.endswith(b"\xff\xd9")

    asyncio.run(run())


def test_task_cancellation_closes_dtls_and_udp():
    from pybambu.tutk_direct.dtls import DtlsSession

    class Transport:
        def __init__(self):
            self.peer = SimpleNamespace(punched=False)
            self.closed = False

        async def aclose(self):
            self.closed = True

    async def run():
        transport = Transport()
        dtls = FakeDtls([])
        entered = asyncio.Event()

        async def wait(_):
            entered.set()
            await asyncio.Event().wait()

        dtls.receive = wait
        fixture = {
            "uid": "ABCDEFGHIJKLMNOPQRST",
            "authkey": "fixture",
            "passwd": "fixture",
            "region": "us",
            "device": "fixture",
        }
        with (
            patch(
                "pybambu.tutk_direct.rendezvous.connect",
                new=AsyncMock(return_value=transport),
            ),
            patch.object(DtlsSession, "connect", new=AsyncMock(return_value=dtls)),
        ):
            task = asyncio.create_task(
                session.async_run_direct(
                    fixture,
                    {"operation": "camera"},
                    cancelled=threading.Event(),
                    deadline=time.monotonic() + 3,
                )
            )
            await entered.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert dtls.closed and transport.closed

    asyncio.run(run())


def test_loopback_dns_request_completes_and_closes():
    import socket

    from pybambu.tutk_direct import dns

    async def run():
        loop = asyncio.get_running_loop()
        server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        server.bind(("127.0.0.1", 0))
        server.setblocking(False)

        async def respond():
            packet, peer = await loop.sock_recvfrom(server, 4096)
            answer = (
                packet[:2]
                + bytes.fromhex("81800001000100000000")
                + packet[12:]
                + bytes.fromhex("c00c000100010000003c0004c0000201")
            )
            await loop.sock_sendto(server, answer, peer)

        task = asyncio.create_task(respond())
        try:
            result = await dns.resolve(
                "m1.iotcplatform.com",
                10240,
                cancelled=lambda: False,
                deadline=time.monotonic() + 2,
                nameservers=[server.getsockname()],
            )
            assert result == [("192.0.2.1", 10240)]
            await task
        finally:
            server.close()

    asyncio.run(run())


def test_synthetic_udp_server_relay_handshake():
    import socket

    from pybambu.tutk_direct import rendezvous, wire

    async def run():
        loop = asyncio.get_running_loop()
        server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        server.bind(("127.0.0.1", 0))
        server.setblocking(False)
        addr = server.getsockname()

        async def resolve(*args, **kwargs):
            return [addr]

        async def parse_master(frame, **kwargs):
            return []

        def addresses(_frame, **kwargs):
            return [addr] if kwargs.get("port") == 3478 else []

        async def device():
            while True:
                packet, src = await asyncio.wait_for(
                    loop.sock_recvfrom(server, 2048), 3
                )
                frame = wire.decode_datagram(packet)
                typ = frame[8:11]
                if typ == bytes.fromhex("071018"):
                    await loop.sock_sendto(
                        server,
                        wire.transform(
                            bytes(wire._control(bytes.fromhex("081083"), 32))
                        ),
                        src,
                    )
                elif typ == bytes.fromhex("140224"):
                    await loop.sock_sendto(
                        server,
                        wire.transform(
                            bytes(wire._control(bytes.fromhex("270242"), 24))
                        ),
                        src,
                    )
                elif typ == bytes.fromhex("040824"):
                    await loop.sock_sendto(
                        server,
                        wire.transform(
                            bytes(wire._control(bytes.fromhex("150242"), 24))
                        ),
                        src,
                    )
                elif typ == bytes.fromhex("030234"):
                    response = wire._control(bytes.fromhex("030343"), 40)
                    struct.pack_into("<I", response, 36, 123)
                    await loop.sock_sendto(server, wire.transform(bytes(response)), src)
                elif typ == bytes.fromhex("0c0324"):
                    return

        task = asyncio.create_task(device())
        try:
            with (
                patch(
                    "pybambu.tutk_direct.rendezvous.lan_discover",
                    new=AsyncMock(return_value=None),
                ),
                patch(
                    "pybambu.tutk_direct.rendezvous.dns.resolve", side_effect=resolve
                ),
                patch(
                    "pybambu.tutk_direct.rendezvous.wire.parse_addresses",
                    side_effect=addresses,
                ),
                patch("pybambu.tutk_direct.rendezvous._MASTER_WINDOW", 0.03),
            ):
                transport = await rendezvous.connect(
                    "ABCDEFGHIJKLMNOPQRST",
                    "fixture",
                    "us",
                    cancelled=lambda: False,
                    deadline=time.monotonic() + 3,
                )
            await task
            assert transport.peer.address == addr and transport.peer.relay_tag == 123
            transport.close()
        finally:
            server.close()

    asyncio.run(run())


def test_camera_legacy_fallback_sends_two_channels_and_decodes_frame():
    async def run():
        ack = av.header(0, 0x21, 1, 40)  # capability word zero => legacy camera only
        image = b"\xff\xd8legacy\xff\xd9"
        packet = av.header(3, 0, 2, 28 + len(image))
        struct.pack_into("<HH", packet, 10, 0, 1)
        struct.pack_into("<H", packet, 16, len(image))
        struct.pack_into("<I", packet, 20, 22)
        packet[28:] = image
        dtls = FakeDtls([bytes(ack), bytes(packet)])
        result = await session._operation(
            dtls,
            {"passwd": "fixture", "uid": "ABCDEFGHIJKLMNOPQRST"},
            {"operation": "camera"},
            threading.Event(),
            time.monotonic() + 3,
        )
        assert result["bytes"] == image
        starts = [
            x
            for x in dtls.sent
            if len(x) == 40
            and x[0] == 0
            and x[1] == 0x70
            and struct.unpack_from("<I", x, 28)[0] == 0x01FF
        ]
        assert [struct.unpack_from("<I", x, 32)[0] for x in starts] == [0, 1]

    asyncio.run(run())


def test_lan_lookup_udp_requires_matching_uid_and_token():
    import socket

    from pybambu.tutk_direct import rendezvous, wire

    async def run():
        loop = asyncio.get_running_loop()
        server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        server.bind(("127.0.0.1", 0))
        server.setblocking(False)
        addr = server.getsockname()

        async def printer():
            raw, src = await asyncio.wait_for(loop.sock_recvfrom(server, 2048), 2)
            search = wire.decode_datagram(raw)
            assert search[74:82] == b"authkey0" and b"not-sent" not in search
            reply = wire._control(bytes.fromhex("020612"), 200)
            reply[16:36] = search[16:36]
            reply[188:196] = b"wrongtok"
            await loop.sock_sendto(server, wire.transform(bytes(reply)), src)
            reply[188:196] = search[56:64]
            await loop.sock_sendto(server, wire.transform(bytes(reply)), src)
            unicast, _ = await asyncio.wait_for(loop.sock_recvfrom(server, 2048), 2)
            assert unicast == raw

        task = asyncio.create_task(printer())
        try:
            transport = await rendezvous.lan_discover(
                "ABCDEFGHIJKLMNOPQRST",
                "authkey0-not-sent",
                cancelled=lambda: False,
                deadline=time.monotonic() + 2,
                targets=[addr],
            )
            await task
            assert transport is not None and transport.peer.address == addr
            transport.close()
            assert transport.sock.fileno() == -1
        finally:
            server.close()

    asyncio.run(run())


def test_dropped_login_retry_short_ack_and_no_control_replay():
    async def run():
        reply = {"cmdtype": 1, "sequence": 1, "result": 0, "reply": {"file_lists": []}}
        dtls = FakeDtls([])
        stages = []

        async def receive(_):
            await asyncio.sleep(0.002)
            logins = [p for p in dtls.sent if len(p) == 570]
            if len(logins) >= 4 and not stages:
                stages.append(1)
                return bytes(av.header(0, 0x21, 1, 8))
            requests = [
                p
                for p in dtls.sent
                if len(p) > 40
                and p[0] == 12
                and struct.unpack_from("<I", p, 36)[0] == 0x3001
            ]
            if requests and len(stages) == 1:
                stages.append(2)
                return bytes(av.header(0, 0x21, 1, 8))
            if len(stages) == 2:
                stages.append(3)
                return framed(json.dumps(reply).encode())
            return None

        dtls.receive = receive
        with (
            patch.object(session, "_LOGIN_NEGOTIATION", 0.005),
            patch.object(session, "_LOGIN_RETRY", 0.02),
        ):
            result = await session._operation(
                dtls,
                {"passwd": "fixture"},
                {"operation": "list", "kind": "model", "storage": ""},
                threading.Event(),
                time.monotonic() + 1,
            )
        assert result == {"kind": "list", "files": []}
        assert len([p for p in dtls.sent if len(p) == 570]) == 4
        assert (
            len(
                [
                    p
                    for p in dtls.sent
                    if len(p) > 40
                    and p[0] == 12
                    and struct.unpack_from("<I", p, 36)[0] == 0x3001
                ]
            )
            == 1
        )

    asyncio.run(run())


def test_login_retry_limit_does_not_send_application_request():
    async def run():
        dtls = FakeDtls([])
        with (
            patch.object(session, "_LOGIN_RETRY", 0.01),
            patch.object(session, "_LOGIN_RETRIES", 2),
        ):
            with pytest.raises(session.DirectTutkError, match="login_timeout"):
                await session._operation(
                    dtls,
                    {"passwd": "fixture"},
                    {"operation": "list", "kind": "model", "storage": ""},
                    threading.Event(),
                    time.monotonic() + 1,
                )
        assert len([p for p in dtls.sent if len(p) == 570]) == 6
        assert not [
            p
            for p in dtls.sent
            if len(p) > 40
            and p[0] == 12
            and struct.unpack_from("<I", p, 36)[0] == 0x3001
        ]

    asyncio.run(run())


def test_initial_short_reply_does_not_authorize_ctrl_until_later_reply():
    async def run():
        short = bytes(av.header(0, 0x21, 1, 8))
        reply = {"cmdtype": 1, "sequence": 1, "result": 0, "reply": {"file_lists": []}}
        dtls = FakeDtls([short])
        steps = []

        async def receive(_):
            if dtls.values:
                return dtls.values.pop(0)
            requests = [
                p
                for p in dtls.sent
                if len(p) > 40
                and p[0] == 12
                and struct.unpack_from("<I", p, 36)[0] == 0x3001
            ]
            if not steps:
                assert not requests
                steps.append("late_ack")
                return short
            if requests:
                return framed(json.dumps(reply).encode())
            return None

        dtls.receive = receive
        assert await session._operation(
            dtls,
            {"passwd": "fixture"},
            {"operation": "list", "kind": "model", "storage": ""},
            threading.Event(),
            time.monotonic() + 3,
        ) == {"kind": "list", "files": []}
        assert [p[0] for p in dtls.sent[2:4]] == [10, 9]  # probe then CTRL heartbeat
        assert (
            len(
                [
                    p
                    for p in dtls.sent
                    if len(p) > 40
                    and p[0] == 12
                    and struct.unpack_from("<I", p, 36)[0] == 0x3001
                ]
            )
            == 1
        )

    asyncio.run(run())


def test_camera_frame_after_initial_timeout_needs_no_login_reply():
    async def run():
        image = b"\xff\xd8no-ack\xff\xd9"
        dtls = FakeDtls([None, framed(image)])
        result = await session._operation(
            dtls,
            {"passwd": "fixture"},
            {"operation": "camera"},
            threading.Event(),
            time.monotonic() + 3,
        )
        assert result["bytes"] == image
        assert [p[0] for p in dtls.sent[2:5]] == [
            10,
            12,
            9,
        ]  # probe, camera start, heartbeat

    asyncio.run(run())


def test_delete_marks_handoff_after_unique_listing_and_before_send():
    from pybambu.tutk_direct.mutations import MutationHandoff

    async def run():
        path = "/userdata/model/a.3mf"
        marker = MutationHandoff("delete", path)
        listing = {
            "cmdtype": 1,
            "sequence": 1,
            "result": 0,
            "reply": {"file_lists": [{"path": path, "size": 3}]},
        }
        reply = {"cmdtype": 3, "sequence": 2, "result": 0}
        dtls = FakeDtls(
            [
                accepted(),
                framed(json.dumps(listing).encode(), 1, 1),
                framed(json.dumps(reply).encode(), 2, 2),
            ]
        )
        base = dtls.send
        commands = []

        async def send(value):
            if (
                len(value) > 40
                and value[0] == 12
                and struct.unpack_from("<I", value, 36)[0] == 0x3001
            ):
                command = json.loads(value[40:])["cmdtype"]
                commands.append(command)
                assert marker.sent == (command == 3)
            await base(value)

        dtls.send = send
        result = await session._operation(
            dtls,
            {"passwd": "fixture"},
            {
                "operation": "delete",
                "path": path,
                "confirm": True,
                "kind": "model",
                "storage": "emmc",
                "expected_size": 3,
            },
            threading.Event(),
            time.monotonic() + 3,
            marker,
        )
        assert result["receipt"]["status"] == "acknowledged" and commands == [1, 3]

    asyncio.run(run())


def test_upload_session_marks_once_and_verifies_same_session_readback():
    from pybambu.tutk_direct.mutations import MutationHandoff, prepare_upload

    async def run():
        job = prepare_upload(b"abc", "fixture.3mf", "emmc", True)
        path = "/userdata/model/history/" + job["remote_name"]
        marker = MutationHandoff(
            "upload", job["remote_name"], {k: job[k] for k in ("sha256", "md5", "size")}
        )
        dtls = FakeDtls([accepted()])
        original = dtls.send
        requests = []
        number = 0

        async def send(packet):
            nonlocal number
            await original(packet)
            if (
                len(packet) <= 40
                or packet[0] != 12
                or struct.unpack_from("<I", packet, 36)[0] != 0x3001
            ):
                return
            raw = packet[40:]
            head, _, body = raw.partition(b"\n\n")
            v = json.loads(head)
            requests.append(v)
            number += 1
            if v["cmdtype"] == 5 and "total" in v["req"]:
                assert marker.sent
                reply = {
                    "cmdtype": 5,
                    "sequence": 1,
                    "result": 1,
                    "reply": {"chunk_size": 31, "offset": 0},
                }
            elif v["cmdtype"] == 5:
                reply = {"cmdtype": 5, "sequence": 1, "result": 0}
            elif v["cmdtype"] == 1:
                reply = {
                    "cmdtype": 1,
                    "sequence": 2,
                    "result": 0,
                    "reply": {"file_lists": [{"path": path}]},
                }
            else:
                reply = {
                    "cmdtype": 4,
                    "sequence": 3,
                    "result": 0,
                    "reply": {
                        "offset": 0,
                        "size": 3,
                        "total": 3,
                        "file_md5": job["md5"],
                    },
                }
                dtls.values.append(
                    framed(json.dumps(reply).encode() + b"\n\nabc", number, number)
                )
                return
            dtls.values.append(framed(json.dumps(reply).encode(), number, number))

        dtls.send = send
        result = await session._operation(
            dtls,
            {"passwd": "fixture"},
            {"operation": "upload", "job": job, "storage": "emmc"},
            threading.Event(),
            time.monotonic() + 3,
            marker,
        )
        assert (
            result["receipt"]["status"] == "verified" and result["actual_path"] == path
        )
        assert [x["cmdtype"] for x in requests] == [5, 5, 1, 4]

    asyncio.run(run())


def test_upload_multislice_order_and_unique_request_indices():
    from pybambu.tutk_direct.mutations import MutationHandoff, prepare_upload

    async def run():
        source = b"A" * 40000
        job = prepare_upload(source, "fixture.3mf", "emmc", True)
        marker = MutationHandoff(
            "upload", job["remote_name"], {k: job[k] for k in ("sha256", "md5", "size")}
        )
        dtls = FakeDtls([accepted()])
        original = dtls.send
        groups = {}
        requests = []
        indices = []
        number = 0

        async def send(packet):
            nonlocal number
            await original(packet)
            if len(packet) < 36 or packet[0] != 12 or packet[17] != 0x70:
                return
            count, part = struct.unpack_from("<HH", packet, 20)
            idx = struct.unpack_from("<I", packet, 28)[0]
            pieces = groups.setdefault(idx, {})
            pieces[part] = packet[36:]
            if len(pieces) != count:
                return
            indices.append(idx)
            full = b"".join(pieces[i] for i in range(count))
            assert struct.unpack_from("<I", full)[0] == 0x3001
            head, _, body = full[4:].partition(b"\n\n")
            value = json.loads(head)
            requests.append((value, body))
            if value["cmdtype"] == 5 and "total" in value["req"]:
                reply = {
                    "cmdtype": 5,
                    "sequence": 1,
                    "result": 1,
                    "reply": {"chunk_size": 31, "offset": 0},
                }
            elif value["cmdtype"] == 5 and "file_md5" in value["req"]:
                reply = {"cmdtype": 5, "sequence": 1, "result": 0}
            elif value["cmdtype"] == 1:
                reply = {
                    "cmdtype": 1,
                    "sequence": 2,
                    "result": 0,
                    "reply": {"file_lists": []},
                }
            else:
                return
            number += 1
            dtls.values.append(framed(json.dumps(reply).encode(), number, number))

        dtls.send = send
        result = await session._operation(
            dtls,
            {"passwd": "fixture"},
            {"operation": "upload", "job": job, "storage": "emmc"},
            threading.Event(),
            time.monotonic() + 3,
            marker,
        )
        assert result["receipt"]["status"] == "uploaded_unverified" and indices == [
            0,
            1,
            2,
            3,
        ]
        assert (
            b"".join(
                body
                for value, body in requests
                if value["cmdtype"] == 5 and "total" not in value["req"]
            )
            == source
        )

    asyncio.run(run())


def test_upload_cancellation_settles_owned_chunk_task_without_late_sends():
    from pybambu.tutk_direct.mutations import MutationHandoff, prepare_upload

    async def run():
        job = prepare_upload(b"A" * 40000, "fixture.3mf", "emmc", True)
        marker = MutationHandoff("upload", job["remote_name"])
        cancel = threading.Event()
        dtls = FakeDtls([accepted()])
        original = dtls.send
        controls = 0

        async def send(packet):
            nonlocal controls
            await original(packet)
            if (
                len(packet) > 40
                and packet[0] == 12
                and packet[17] == 0x70
                and struct.unpack_from("<H", packet, 22)[0] == 0
            ):
                controls += 1
                if controls == 1:
                    dtls.values.append(
                        framed(
                            json.dumps(
                                {
                                    "cmdtype": 5,
                                    "sequence": 1,
                                    "result": 1,
                                    "reply": {"chunk_size": 31, "offset": 0},
                                }
                            ).encode(),
                            1,
                            1,
                        )
                    )
                else:
                    cancel.set()

        dtls.send = send
        with pytest.raises(session.DirectTutkError):
            await session._operation(
                dtls,
                {"passwd": "fixture"},
                {"operation": "upload", "job": job, "storage": "emmc"},
                cancel,
                time.monotonic() + 3,
                marker,
            )
        sent = len(dtls.sent)
        await asyncio.sleep(0.1)
        assert marker.sent and controls == 2 and len(dtls.sent) == sent

    asyncio.run(run())


def test_upload_existing_destination_never_sends_chunks():
    from pybambu.tutk_direct.mutations import (
        MutationHandoff,
        UploadRejected,
        prepare_upload,
    )

    async def run():
        job = prepare_upload(b"abc", "fixture.3mf", "emmc", True)
        marker = MutationHandoff("upload", job["remote_name"])
        dtls = FakeDtls(
            [
                accepted(),
                framed(
                    json.dumps({"cmdtype": 5, "sequence": 1, "result": 19}).encode()
                ),
            ]
        )
        with pytest.raises(UploadRejected):
            await session._operation(
                dtls,
                {"passwd": "fixture"},
                {"operation": "upload", "job": job, "storage": "emmc"},
                threading.Event(),
                time.monotonic() + 3,
                marker,
            )
        assert (
            marker.sent
            and sum(
                len(x) > 40
                and x[0] == 12
                and struct.unpack_from("<I", x, 36)[0] == 0x3001
                for x in dtls.sent
            )
            == 1
        )

    asyncio.run(run())


def test_delete_duplicate_listing_never_marks_or_sends_mutation():
    from pybambu.tutk_direct.mutations import MutationHandoff

    async def run():
        path = "/userdata/model/a.3mf"
        marker = MutationHandoff("delete", path)
        listing = {
            "cmdtype": 1,
            "sequence": 1,
            "result": 0,
            "reply": {
                "file_lists": [{"path": path, "size": 3}, {"path": path, "size": 4}]
            },
        }
        dtls = FakeDtls([accepted(), framed(json.dumps(listing).encode(), 1, 1)])
        with pytest.raises(session.DirectTutkError):
            await session._operation(
                dtls,
                {"passwd": "fixture"},
                {
                    "operation": "delete",
                    "path": path,
                    "confirm": True,
                    "kind": "model",
                    "storage": "emmc",
                    "expected_size": 3,
                },
                threading.Event(),
                time.monotonic() + 3,
                marker,
            )
        assert (
            not marker.sent
            and sum(
                len(x) > 40
                and x[0] == 12
                and struct.unpack_from("<I", x, 36)[0] == 0x3001
                for x in dtls.sent
            )
            == 1
        )

    asyncio.run(run())
