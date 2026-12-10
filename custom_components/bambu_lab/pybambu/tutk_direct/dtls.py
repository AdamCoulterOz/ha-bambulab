# SPDX-License-Identifier: MIT
"""The DTLS 1.2 client profile used inside an established Bambu IOTC path.

Wire reference: open-bamboo-networking 77de55a8c696c53125ca297bdf3fdf1258772335,
research/06.07-tutk.md §6.7.2 and src/camera/tutk/IotcClient.cpp:554–1297.
The injected transport handles IOTC envelopes, peer selection and socket lifetime.
"""

import asyncio
import hashlib
import hmac
import math
import secrets
from collections import deque
from collections.abc import Awaitable, Callable, Coroutine, Iterator
from dataclasses import dataclass
from time import monotonic
from typing import Any, Protocol, TypeVar

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import (
    X25519PrivateKey,
    X25519PublicKey,
)
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

_DTLS12 = b"\xfe\xfd"
_DTLS10 = b"\xfe\xff"
_HANDSHAKE = 22
_CHANGE_CIPHER = 20
_ALERT = 21
_APPLICATION = 23
_AES_CBC = 0xC038
_CHACHA = 0xCCAC
_IDENTITY = b"AUTHPWD_admin"
_X25519_PARAMS = b"\x03\x00\x1d\x20"
_MAX_PLAINTEXT = 16_384
_MAX_CIPHERTEXT = _MAX_PLAINTEXT + 320
_MAX_DATAGRAM = 65_479  # IPv4 UDP payload less the 28-byte IOTC envelope
_MAX_SEQUENCE = 1 << 48
_WINDOW = 64
_WINDOW_MASK = (1 << _WINDOW) - 1
_T = TypeVar("_T")


class DtlsError(Exception):
    """The peer, deadline or transport did not produce a usable DTLS session."""


class _InvalidRecord(DtlsError):
    """A malformed or unauthenticated record must never reach the AV layer."""


class DtlsTransport(Protocol):
    """An IOTC path that supplies only datagrams from the chosen peer."""

    async def send(self, data: bytes, *, epoch: int, sequence: int) -> None: ...

    async def receive(self, deadline: float) -> bytes | None: ...


def _u16(value: int) -> bytes:
    return value.to_bytes(2, "big")


def _u24(value: int) -> bytes:
    return value.to_bytes(3, "big")


def _number(value: bytes) -> int:
    return int.from_bytes(value, "big")


def _vector16(value: bytes) -> bytes:
    return _u16(len(value)) + value


def _psk(password: str) -> bytes:
    encoded = password.encode("utf-8")
    if not encoded or len(encoded) > 1024 or b"\0" in encoded:
        raise DtlsError("Invalid DTLS ticket password")
    digest = hashlib.sha256(encoded).digest()
    # The printer stores the digest as a C string in a zero-filled 32-byte field.
    return digest.split(b"\0", 1)[0].ljust(32, b"\0")


def _prf(digest: str, secret: bytes, label: bytes, seed: bytes, length: int) -> bytes:
    label_seed = label + seed
    blocks = bytearray()
    state = label_seed
    while len(blocks) < length:
        state = hmac.digest(secret, state, digest)
        blocks.extend(hmac.digest(secret, state + label_seed, digest))
    return bytes(blocks[:length])


def _message(kind: int, number: int, body: bytes) -> bytes:
    length = _u24(len(body))
    return bytes([kind]) + length + _u16(number) + b"\0\0\0" + length + body


def _messages(data: bytes) -> Iterator[tuple[int, int, bytes, bytes]]:
    while data:
        if len(data) < 12:
            raise DtlsError("Truncated DTLS handshake message")
        size = _number(data[1:4])
        if data[6:9] != b"\0\0\0" or data[9:12] != data[1:4] or size + 12 > len(data):
            raise DtlsError("Unsupported DTLS handshake fragmentation")
        end = 12 + size
        yield data[0], _number(data[4:6]), data[12:end], data[:end]
        data = data[end:]


def _record(
    kind: int, epoch: int, number: int, body: bytes, version: bytes = _DTLS12
) -> bytes:
    return (
        bytes([kind])
        + version
        + _u16(epoch)
        + number.to_bytes(6, "big")
        + _vector16(body)
    )


@dataclass(frozen=True, slots=True)
class _Record:
    kind: int
    version: bytes
    epoch: int
    number: int
    data: bytes

    def associated_data(self, size: int) -> bytes:
        return (
            _u16(self.epoch)
            + self.number.to_bytes(6, "big")
            + bytes([self.kind])
            + self.version
            + _u16(size)
        )


def _records(datagram: bytes) -> list[_Record]:
    if not datagram or len(datagram) > _MAX_DATAGRAM:
        raise _InvalidRecord("Invalid DTLS datagram size")
    records = []
    offset = 0
    while offset < len(datagram):
        if len(datagram) - offset < 13:
            raise _InvalidRecord("Truncated DTLS record")
        size = _number(datagram[offset + 11 : offset + 13])
        end = offset + 13 + size
        if size > _MAX_CIPHERTEXT or end > len(datagram) or len(records) == 128:
            raise _InvalidRecord("Invalid DTLS record length")
        version = datagram[offset + 1 : offset + 3]
        epoch = _number(datagram[offset + 3 : offset + 5])
        if version != _DTLS12 and (version != _DTLS10 or epoch != 0):
            raise _InvalidRecord("Unexpected DTLS record version")
        sequence = _number(datagram[offset + 5 : offset + 11])
        records.append(
            _Record(
                datagram[offset], version, epoch, sequence, datagram[offset + 13 : end]
            )
        )
        offset = end
    return records


def _extension(kind: int, data: bytes = b"") -> bytes:
    return _u16(kind) + _vector16(data)


def _client_hello(random: bytes) -> bytes:
    groups = b"".join(map(_u16, (29, 23, 30, 25, 24)))
    signatures = b"".join(
        map(
            _u16,
            (
                0x0403,
                0x0503,
                0x0603,
                0x0807,
                0x0808,
                0x0809,
                0x080A,
                0x080B,
                0x0804,
                0x0805,
                0x0806,
                0x0401,
                0x0501,
                0x0601,
                0x0303,
                0x0301,
                0x0302,
                0x0402,
                0x0502,
                0x0602,
            ),
        )
    )
    extensions = b"".join(
        (
            _extension(11, b"\x03\x00\x01\x02"),  # EC point formats
            _extension(10, _vector16(groups)),
            _extension(35),  # session ticket, with no resumption state
            _extension(22),  # encrypt-then-MAC
            _extension(23),  # extended master secret
            _extension(13, _vector16(signatures)),
        )
    )
    suites = _u16(_AES_CBC) + _u16(_CHACHA) + _u16(0xFF)
    body = (
        _DTLS12
        + random
        + b"\0\0"
        + _vector16(suites)
        + b"\x01\0"
        + _vector16(extensions)
    )
    return _message(1, 0, body)


def _server_hello(body: bytes) -> tuple[int, bytes, bool]:
    if len(body) < 40 or body[:2] != _DTLS12 or body[34] > 32:
        raise DtlsError("Invalid DTLS ServerHello")
    selection = 35 + body[34]
    if len(body) < selection + 5 or body[selection + 2] != 0:
        raise DtlsError("Invalid DTLS cipher or compression selection")
    suite = _number(body[selection : selection + 2])
    if suite not in (_AES_CBC, _CHACHA):
        raise DtlsError("Unsupported DTLS cipher suite")
    rest = body[selection + 3 :]
    if _number(rest[:2]) != len(rest) - 2:
        raise DtlsError("Invalid DTLS ServerHello extensions")
    extensions: dict[int, bytes] = {}
    rest = rest[2:]
    while rest:
        if len(rest) < 4:
            raise DtlsError("Truncated DTLS ServerHello extension")
        kind, size = _number(rest[:2]), _number(rest[2:4])
        if size + 4 > len(rest) or kind in extensions:
            raise DtlsError("Invalid DTLS ServerHello extension")
        extensions[kind] = rest[4 : 4 + size]
        rest = rest[4 + size :]
    if extensions.get(23) != b"" or (suite == _AES_CBC and extensions.get(22) != b""):
        raise DtlsError("Required DTLS cipher protections were not negotiated")
    if 35 in extensions and extensions[35]:
        raise DtlsError("Invalid DTLS ticket extension")
    return suite, body[2:34], 35 in extensions


@dataclass(frozen=True, slots=True)
class _RecordKeys:
    key: bytes
    mac_key: bytes
    iv: bytes

    def _nonce(self, record: _Record) -> bytes:
        counter = record.associated_data(0)[:8].rjust(12, b"\0")
        return bytes(a ^ b for a, b in zip(self.iv, counter, strict=True))

    def seal(self, record: _Record) -> bytes:
        if not self.mac_key:
            aad = record.associated_data(len(record.data))
            return ChaCha20Poly1305(self.key).encrypt(
                self._nonce(record), record.data, aad
            )
        pad_size = 16 - len(record.data) % 16
        padded = record.data + bytes([pad_size - 1]) * pad_size
        iv = secrets.token_bytes(16)
        cipher = Cipher(algorithms.AES(self.key), modes.CBC(iv)).encryptor()
        fragment = iv + cipher.update(padded) + cipher.finalize()
        tag = hmac.digest(
            self.mac_key, record.associated_data(len(fragment)) + fragment, "sha384"
        )
        return fragment + tag

    def open(self, record: _Record) -> bytes:
        if not self.mac_key:
            if not 16 <= len(record.data) <= _MAX_PLAINTEXT + 16:
                raise _InvalidRecord("Invalid DTLS AEAD length")
            aad = record.associated_data(len(record.data) - 16)
            try:
                return ChaCha20Poly1305(self.key).decrypt(
                    self._nonce(record), record.data, aad
                )
            except InvalidTag:
                raise _InvalidRecord("Invalid DTLS record authentication") from None
        fragment, tag = record.data[:-48], record.data[-48:]
        if len(fragment) < 32 or len(fragment) % 16:
            raise _InvalidRecord("Invalid DTLS CBC length")
        expected = hmac.digest(
            self.mac_key, record.associated_data(len(fragment)) + fragment, "sha384"
        )
        if not hmac.compare_digest(tag, expected):
            raise _InvalidRecord("Invalid DTLS record authentication")
        cipher = Cipher(algorithms.AES(self.key), modes.CBC(fragment[:16])).decryptor()
        padded = cipher.update(fragment[16:]) + cipher.finalize()
        pad_size = padded[-1] + 1
        if pad_size > len(padded) or not hmac.compare_digest(
            padded[-pad_size:], bytes([pad_size - 1]) * pad_size
        ):
            raise _InvalidRecord("Invalid DTLS record padding")
        plaintext = padded[:-pad_size]
        if len(plaintext) > _MAX_PLAINTEXT:
            raise _InvalidRecord("Invalid DTLS plaintext length")
        return plaintext


class DtlsSession:
    """One request-scoped, authenticated DTLS session. Read one record at a time."""

    def __init__(self, transport: DtlsTransport, deadline: float) -> None:
        self._transport: DtlsTransport | None = transport
        self._deadline = deadline
        self._pending: set[asyncio.Task[Any]] = set()
        self._records: deque[_Record] = deque()
        self._tx: _RecordKeys | None = None
        self._rx: _RecordKeys | None = None
        self._next = 1
        self._highest = -1
        self._seen = 0
        self._reading = False

    @classmethod
    async def connect(
        cls,
        transport: DtlsTransport,
        password: str,
        *,
        deadline: float,
        handshake_timeout: float = 15.0,
        send_probe: Callable[[], Awaitable[None]] | None = None,
    ) -> DtlsSession:
        """Authenticate within a phase timeout, then use the operation deadline.

        Both limits are in seconds. The operation deadline is absolute monotonic.
        """
        now = monotonic()
        if (
            not math.isfinite(deadline)
            or deadline <= now
            or not 0 < handshake_timeout < math.inf
        ):
            raise DtlsError("Invalid DTLS deadline")
        handshake_deadline = min(now + handshake_timeout, deadline)
        session = cls(transport, deadline)
        try:
            async with asyncio.timeout(max(0, handshake_deadline - monotonic())):
                await session._handshake(_psk(password), send_probe, handshake_deadline)
            if monotonic() >= handshake_deadline:
                raise TimeoutError
            session._live()
            return session
        except TimeoutError:
            session.close()
            raise DtlsError("DTLS handshake deadline expired") from None
        except BaseException:
            session.close()
            raise

    def _live(self) -> DtlsTransport:
        if self._transport is None:
            raise DtlsError("DTLS session is closed")
        if monotonic() >= self._deadline:
            raise DtlsError("DTLS deadline expired")
        return self._transport

    async def _wait(
        self, operation: Callable[[], Coroutine[Any, Any, _T]], deadline: float
    ) -> _T:
        async def run() -> _T:
            self._live()
            if monotonic() >= deadline:
                raise TimeoutError
            return await operation()

        task = asyncio.create_task(run())
        self._pending.add(task)
        try:
            async with asyncio.timeout(max(0, deadline - monotonic())):
                return await task
        finally:
            self._pending.discard(task)

    async def _send(self, data: bytes, sequence: int, deadline: float) -> None:
        transport = self._live()
        # IOTC keeps an independent, 16-bit packet counter and uses a zero epoch
        # in the outer envelope even for protected DTLS epoch-1 records.
        await self._wait(
            lambda: transport.send(data, epoch=0, sequence=sequence & 0xFFFF), deadline
        )
        self._live()
        if monotonic() >= deadline:
            raise TimeoutError

    async def _receive(self, deadline: float) -> _Record | None:
        deadline = min(self._deadline, deadline)
        while monotonic() < deadline:
            transport = self._live()
            if self._records:
                return self._records.popleft()
            try:
                data = await self._wait(
                    lambda transport=transport: transport.receive(deadline), deadline
                )
            except TimeoutError:
                return None
            if data is None or monotonic() >= deadline:
                return None
            self._live()
            self._records.extend(_records(data))
        return None

    async def _handshake(
        self,
        psk: bytes,
        send_probe: Callable[[], Awaitable[None]] | None,
        deadline: float,
    ) -> None:
        client_random = secrets.token_bytes(32)
        hello = _client_hello(client_random)
        hello_flight = _record(_HANDSHAKE, 0, 0, hello, _DTLS10)
        await self._send(hello_flight, 0, deadline)
        await self._send(hello_flight, 0, deadline)
        if send_probe is not None:
            self._live()
            if monotonic() >= deadline:
                raise TimeoutError
            await send_probe()

        # Repeat only the identical initial datagram before any peer reply.
        # Never repeat the key exchange or an application operation.
        received: dict[int, tuple[int, bytes, bytes]] = {}
        for attempt in range(3):
            if attempt and not received:
                await self._send(hello_flight, 0, deadline)
            wait_until = min(deadline, monotonic() + 1)
            while (
                len(received) < 3
                and (record := await self._receive(wait_until)) is not None
            ):
                if record.kind != _HANDSHAKE or record.epoch != 0:
                    raise DtlsError("Unexpected DTLS server hello flight")
                for kind, number, body, message in _messages(record.data):
                    if number > 2 or kind != (2, 12, 14)[number]:
                        raise DtlsError("Unexpected DTLS server hello message")
                    entry = (kind, body, message)
                    if number in received and received[number] != entry:
                        raise DtlsError("Conflicting DTLS server hello messages")
                    received[number] = entry
            if len(received) == 3:
                break
            if monotonic() >= deadline:
                break
        if len(received) != 3 or received[2][1]:
            raise DtlsError("Incomplete DTLS server hello flight")

        suite, server_random, ticket_expected = _server_hello(received[0][1])
        server_key = received[1][1]
        if len(server_key) != 38 or server_key[:6] != b"\0\0" + _X25519_PARAMS:
            raise DtlsError("Unsupported DTLS server key exchange")
        private_key = X25519PrivateKey.generate()
        try:
            shared = private_key.exchange(
                X25519PublicKey.from_public_bytes(server_key[6:])
            )
        except ValueError:
            raise DtlsError("Invalid DTLS X25519 public key") from None
        client_key = private_key.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )
        exchange = _message(
            16, 1, _vector16(_IDENTITY) + bytes([len(client_key)]) + client_key
        )
        transcript = (
            hello + b"".join(received[index][2] for index in range(3)) + exchange
        )
        digest = "sha384" if suite == _AES_CBC else "sha256"
        master = _prf(
            digest,
            _vector16(shared) + _vector16(psk),
            b"extended master secret",
            hashlib.new(digest, transcript).digest(),
            48,
        )
        key_block = _prf(
            digest,
            master,
            b"key expansion",
            server_random + client_random,
            160 if suite == _AES_CBC else 88,
        )
        if suite == _AES_CBC:
            self._tx = _RecordKeys(key_block[96:128], key_block[:48], b"")
            self._rx = _RecordKeys(key_block[128:160], key_block[48:96], b"")
        else:
            self._tx = _RecordKeys(key_block[:32], b"", key_block[64:76])
            self._rx = _RecordKeys(key_block[32:64], b"", key_block[76:88])

        verify = _prf(
            digest,
            master,
            b"client finished",
            hashlib.new(digest, transcript).digest(),
            12,
        )
        finished = _message(20, 2, verify)
        transcript += finished
        await self._send(
            _record(_HANDSHAKE, 0, 1, exchange)
            + _record(_CHANGE_CIPHER, 0, 2, b"\x01")
            + self._seal(_HANDSHAKE, 0, finished),
            1,
            deadline,
        )

        ticket = b""
        saw_ccs = False
        peer_finished: _Record | None = None
        wait_until = min(deadline, monotonic() + 4)
        while (record := await self._receive(wait_until)) is not None:
            if (
                record.kind == _CHANGE_CIPHER
                and record.epoch == 0
                and record.data == b"\x01"
            ):
                saw_ccs = True
            elif record.kind == _HANDSHAKE and record.epoch == 1 and record.number == 0:
                if peer_finished is not None and peer_finished != record:
                    raise DtlsError("Conflicting DTLS Finished records")
                peer_finished = record
            elif record.kind == _HANDSHAKE and record.epoch == 0:
                for kind, number, body, message in _messages(record.data):
                    if number < 3 and received[number][2] == message:
                        continue  # harmless retransmission of the first server flight
                    if not ticket_expected or kind != 4 or number != 3 or len(body) < 6:
                        raise DtlsError("Unexpected DTLS final handshake message")
                    if _number(body[4:6]) != len(body) - 6 or (
                        ticket and ticket != message
                    ):
                        raise DtlsError("Invalid DTLS session ticket message")
                    ticket = message
            else:
                raise DtlsError("Unexpected DTLS final handshake flight")
            if (
                saw_ccs
                and peer_finished is not None
                and (ticket or not ticket_expected)
            ):
                if self._rx is None:
                    raise DtlsError("DTLS session is closed")
                plain = self._rx.open(peer_finished)
                expected = _prf(
                    digest,
                    master,
                    b"server finished",
                    hashlib.new(digest, transcript + ticket).digest(),
                    12,
                )
                if not hmac.compare_digest(
                    plain, _message(20, 4 if ticket else 3, expected)
                ):
                    raise DtlsError("DTLS server authentication failed")
                self._highest, self._seen = 0, 1
                return
        raise DtlsError("Incomplete DTLS Finished flight")

    def _seal(self, kind: int, number: int, data: bytes) -> bytes:
        if self._tx is None:
            raise DtlsError("DTLS session is closed")
        sealed = self._tx.seal(_Record(kind, _DTLS12, 1, number, data))
        return _record(kind, 1, number, sealed)

    async def send(self, data: bytes) -> None:
        """Write one protected record, retiring the session if handoff fails."""
        if not 0 < len(data) <= _MAX_PLAINTEXT or self._next >= _MAX_SEQUENCE:
            raise DtlsError("Invalid DTLS send length or sequence")
        try:
            self._live()
            number = self._next
            self._next += 1
            await self._send(
                self._seal(_APPLICATION, number, data), number + 1, self._deadline
            )
        except TimeoutError:
            self.close()
            raise DtlsError("DTLS send deadline expired") from None
        except BaseException:
            self.close()
            raise

    def _accept(self, record: _Record) -> bytes | None:
        if record.epoch != 1 or self._rx is None:
            return None
        shift = self._highest - record.number
        if shift >= _WINDOW or (shift >= 0 and self._seen & (1 << shift)):
            return None
        if record.kind not in (_APPLICATION, _ALERT):
            return None
        plain = self._rx.open(
            record
        )  # An unverified sequence must never move the window.
        if shift < 0:
            self._seen = (
                (self._seen << -shift) & _WINDOW_MASK if shift > -_WINDOW else 0
            ) | 1
            self._highest = record.number
        else:
            self._seen |= 1 << shift
        if record.kind == _ALERT:
            raise DtlsError("The DTLS peer closed the session")
        return plain

    async def receive(self, deadline: float) -> bytes | None:
        """Return one authenticated record or None on the caller's read timeout."""
        self._live()
        if not math.isfinite(deadline) or self._reading:
            raise DtlsError("Invalid or concurrent DTLS receive")
        self._reading = True
        try:
            while True:
                try:
                    record = await self._receive(deadline)
                    if record is None:
                        return None
                    if (data := self._accept(record)) is not None:
                        return data
                except _InvalidRecord:
                    continue
        except BaseException:
            self.close()
            raise
        finally:
            self._reading = False

    def close(self) -> None:
        """Revoke local keys and pending transport I/O. The caller owns the socket."""
        self._transport = self._tx = self._rx = None
        self._records.clear()
        for pending in self._pending:
            pending.cancel()
        self._pending.clear()
