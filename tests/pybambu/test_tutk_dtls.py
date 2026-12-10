"""Synthetic provider interoperability and DTLS lifecycle regression tests."""

import asyncio
import shlex
import shutil
import socket
import subprocess
from contextlib import asynccontextmanager
from pathlib import Path
from time import monotonic

import pytest
from pybambu.tutk_direct.dtls import DtlsError, DtlsSession

# Synthetic password with a zero in the SHA-256 digest. The fixture supplies
# the expected already-normalized digest independently of the client code.
PASSWORD = "test-only-password-22"
PSK = "3e1fc53db232825e0b6200000000000000000000000000000000000000000000"
SUITES = ("ECDHE-PSK-AES256-CBC-SHA384", "ECDHE-PSK-CHACHA20-POLY1305")


@pytest.fixture(scope="module")
def peer_binary(tmp_path_factory):
    if not shutil.which("cc") or not shutil.which("pkg-config"):
        pytest.skip(
            "The optional OpenSSL loopback fixture needs a C compiler and pkg-config"
        )
    flags = subprocess.run(
        ["pkg-config", "--cflags", "--libs", "openssl"],
        capture_output=True,
        text=True,
        check=False,
    )
    if flags.returncode:
        pytest.skip(
            "The optional OpenSSL loopback fixture needs OpenSSL development headers"
        )
    output = tmp_path_factory.mktemp("tutk-dtls-peer") / "peer"
    source = Path(__file__).with_name("fixtures") / "tutk_dtls_peer.c"
    subprocess.run(
        ["cc", "-o", str(output), str(source), *shlex.split(flags.stdout)],
        check=True,
        timeout=10,
    )
    return output


class LoopbackPath:
    def __init__(self, port):
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.socket.setblocking(False)
        self.socket.connect(("127.0.0.1", port))
        self.loop = asyncio.get_running_loop()
        self.sent = []
        self.injected = []

    async def send(self, data, *, epoch, sequence):
        self.sent.append((epoch, sequence, data))
        await self.loop.sock_sendall(self.socket, data)

    async def receive(self, deadline):
        return (
            self.injected.pop(0)
            if self.injected
            else await self.loop.sock_recv(self.socket, 65536)
        )


@asynccontextmanager
async def loopback_peer(binary, suite, echoes):
    peer = await asyncio.create_subprocess_exec(
        binary,
        suite,
        PSK,
        str(echoes),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    transport = None
    try:
        port = int(await asyncio.wait_for(peer.stdout.readline(), 2))
        transport = LoopbackPath(port)
        yield transport, peer
    finally:
        if transport is not None:
            transport.socket.close()
        if peer.returncode is None:
            peer.kill()
        await peer.wait()


@pytest.mark.parametrize("suite", SUITES)
def test_real_peer_replay_and_authentication(peer_binary, suite):
    async def run():
        async with loopback_peer(peer_binary, suite, echoes=3) as (path, peer):
            started = monotonic()
            session = await DtlsSession.connect(
                path, PASSWORD, deadline=started + 6, handshake_timeout=1
            )
            try:
                assert [(e, s) for e, s, _ in path.sent] == [(0, 0), (0, 0), (0, 1)]
                assert path.sent[0][2] == path.sent[1][2]
                # The session survives the handshake phase bound.
                await asyncio.sleep(max(0, started + 1.01 - monotonic()))
                for payload in (b"first", b"second", b"third"):
                    await session.send(payload)
                async with asyncio.timeout(2):
                    first, second, third = [
                        await path.receive(monotonic() + 2) for _ in range(3)
                    ]
                forged = bytearray(first)
                forged[5:11] = (
                    b"\xff" * 6
                )  # A fake high sequence must not slide the replay window.
                altered = first[:-1] + bytes([first[-1] ^ 1])
                path.injected.extend(
                    [bytes(forged), altered, third, first, first, second]
                )
                for payload in (b"third", b"first", b"second"):
                    assert await session.receive(monotonic() + 1) == payload
                assert await session.receive(monotonic() + 0.02) is None
                assert await asyncio.wait_for(peer.wait(), 2) == 0
                waiting = asyncio.create_task(session.receive(monotonic() + 2))
                await asyncio.sleep(0)
                session.close()
                with pytest.raises(asyncio.CancelledError):
                    await waiting
            finally:
                session.close()
            with pytest.raises(DtlsError, match="closed"):
                await session.send(b"after closure")

    asyncio.run(run())


@pytest.mark.parametrize("suite", SUITES)
def test_real_peer_rejects_wrong_password(peer_binary, suite):
    async def run():
        async with loopback_peer(peer_binary, suite, echoes=1) as (path, _):
            # The peer can alert or silently discard unauthenticated records.
            with pytest.raises(
                DtlsError,
                match="final handshake flight|deadline expired|Finished flight",
            ):
                await DtlsSession.connect(
                    path, "incorrect", deadline=monotonic() + 6, handshake_timeout=1
                )
            assert [sequence for _, sequence, _ in path.sent] == [0, 0, 1]

    asyncio.run(run())


def test_cancelled_handshake_settles_pending_transport():
    class PendingPath:
        def __init__(self):
            self.sent = []
            self.receiving = asyncio.Event()
            self.settled = asyncio.Event()

        async def send(self, data, *, epoch, sequence):
            self.sent.append((epoch, sequence, data))

        async def receive(self, deadline):
            self.receiving.set()
            try:
                await asyncio.Future()
            finally:
                self.settled.set()

    async def run():
        path = PendingPath()
        task = asyncio.create_task(
            DtlsSession.connect(path, PASSWORD, deadline=monotonic() + 10)
        )
        await asyncio.wait_for(path.receiving.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert path.settled.is_set()
        assert len(path.sent) == 2
        assert path.sent[0] == path.sent[1]

    asyncio.run(run())


@pytest.mark.parametrize(
    ("suite", "extensions", "error"),
    (
        (b"\x00\xa8", b"\x00\x17\0\0", "cipher suite"),
        (b"\xcc\xac", b"", "cipher protections"),
        (b"\xc0\x38", b"\x00\x17\0\0", "cipher protections"),
    ),
)
def test_rejects_an_unrecognized_or_downgraded_server_selection(
    suite, extensions, error
):
    def handshake(kind, sequence, body):
        size = len(body).to_bytes(3, "big")
        return (
            bytes([kind]) + size + sequence.to_bytes(2, "big") + bytes(3) + size + body
        )

    body = (
        b"\xfe\xfd"
        + bytes(33)
        + suite
        + b"\0"
        + len(extensions).to_bytes(2, "big")
        + extensions
    )
    messages = handshake(2, 0, body) + handshake(12, 1, b"") + handshake(14, 2, b"")
    flight = b"\x16\xfe\xfd" + bytes(8) + len(messages).to_bytes(2, "big") + messages

    class ScriptedPath:
        def __init__(self):
            self.sent = []

        async def send(self, data, *, epoch, sequence):
            self.sent.append(sequence)

        async def receive(self, deadline):
            return flight

    async def run():
        path = ScriptedPath()
        with pytest.raises(DtlsError, match=error):
            await DtlsSession.connect(path, PASSWORD, deadline=monotonic() + 1)
        assert path.sent == [0, 0]

    asyncio.run(run())
