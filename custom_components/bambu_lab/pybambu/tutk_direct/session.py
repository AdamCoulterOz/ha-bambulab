# SPDX-License-Identifier: MIT
"""Request-scoped AV protocol session and bounded native media conversion."""

from __future__ import annotations

import asyncio
import inspect
import json
import math
import os
import shutil
import struct
import time

from . import av, control, rendezvous
from .mutations import (
    MutationFailure,
    MutationHandoff,
    UploadReceipt,
    UploadRejected,
    delete_request,
)


class DirectTutkError(ValueError):
    """Safe error containing only a bounded stage/code, never session data."""

    def __init__(self, stage, code):
        self.stage = stage
        self.code = code
        super().__init__(f"{stage}: {code}")


def _validate(session, operation, cancelled, deadline):
    if (
        not isinstance(session, dict)
        or not {"uid", "authkey", "passwd", "region", "device"} <= set(session)
        or not isinstance(operation, dict)
        or not callable(getattr(cancelled, "is_set", None))
        or not isinstance(deadline, (int, float))
        or isinstance(deadline, bool)
        or not math.isfinite(deadline)
        or deadline <= time.monotonic()
        or deadline > time.monotonic() + 180
    ):
        raise DirectTutkError("validation", "invalid_request")
    if operation.get("operation") == "upload":
        if (
            set(operation) != {"operation", "job", "storage"}
            or operation["storage"] not in ("emmc", "udisk")
            or not isinstance(operation["job"], dict)
        ):
            raise DirectTutkError("validation", "invalid_operation")
    elif operation.get("operation") == "camera":
        if set(operation) != {"operation"}:
            raise DirectTutkError("validation", "invalid_operation")
    else:
        try:
            control.request(operation)
        except control.ControlError:
            raise DirectTutkError("validation", "invalid_operation") from None
    if any(
        not isinstance(session.get(k), str)
        or not session[k]
        or len(session[k]) > 256
        or "\0" in session[k]
        for k in ("uid", "authkey", "passwd", "region", "device")
    ):
        raise DirectTutkError("validation", "invalid_session")


def _check(cancelled, deadline):
    if cancelled.is_set() or time.monotonic() >= deadline:
        raise DirectTutkError("cancel", "cancelled_or_expired")


async def _jpeg(data, cancelled, deadline):
    if (
        data.startswith(b"\xff\xd8")
        and data.endswith(b"\xff\xd9")
        and len(data) <= 4 * 1024 * 1024
    ):
        return data
    if (
        not (data.startswith(b"\0\0\1") or data.startswith(b"\0\0\0\1"))
        or len(data) > 4 * 1024 * 1024
    ):
        raise DirectTutkError("transfer", "unsupported_video")
    executable = shutil.which("ffmpeg")
    if not executable:
        raise DirectTutkError("transfer", "decoder_unavailable")
    _check(cancelled, deadline)
    process = await asyncio.create_subprocess_exec(
        executable,
        "-hide_banner",
        "-loglevel",
        "error",
        "-protocol_whitelist",
        "pipe",
        "-f",
        "h264",
        "-i",
        "pipe:0",
        "-frames:v",
        "1",
        "-f",
        "image2pipe",
        "-vcodec",
        "mjpeg",
        "pipe:1",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )

    async def feed():
        try:
            process.stdin.write(data)
            await process.stdin.drain()
        finally:
            process.stdin.close()

    feeder = asyncio.create_task(feed())
    output = bytearray()
    try:
        while True:
            _check(cancelled, deadline)
            try:
                chunk = await asyncio.wait_for(process.stdout.read(65536), 0.1)
            except TimeoutError:
                continue
            if not chunk:
                break
            output.extend(chunk)
            if len(output) > 4 * 1024 * 1024:
                raise DirectTutkError("transfer", "image_too_large")
        while process.returncode is None:
            _check(cancelled, deadline)
            try:
                await asyncio.wait_for(process.wait(), 0.1)
            except TimeoutError:
                pass
        if (
            process.returncode != 0
            or len(output) < 4
            or not output.startswith(b"\xff\xd8")
            or not output.endswith(b"\xff\xd9")
        ):
            raise DirectTutkError("transfer", "decode_failed")
        return bytes(output)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
        if not feeder.done():
            feeder.cancel()
        await asyncio.gather(feeder, return_exceptions=True)


_LOGIN_NEGOTIATION = 0.8
_LOGIN_RETRY = 1.5
_LOGIN_RETRIES = 5


async def _operation_inner(
    dtls, session, operation, cancelled, deadline, mutation, owned_tasks
):
    async def send(data):
        _check(cancelled, deadline)
        if mutation is not None and mutation.authority is not None:
            mutation.authority()
        await dtls.send(data)

    nonce = int.from_bytes(os.urandom(4), "little")
    password = session["passwd"]
    camera = operation["operation"] == "camera"

    async def framed_login():
        await send(av.login(0, nonce, password))
        await send(av.login(0x20, (nonce + 1) & 0xFFFFFFFF, password))

    await framed_login()
    sequence = 1
    index = 0
    logged_in = False
    legacy = False
    legacy_ack_count = 1
    request_sent = False
    uploading = operation["operation"] == "upload"
    upload = UploadReceipt(operation["job"]) if uploading else None
    upload_phase = "init"
    upload_task = None
    upload_path = None
    all_chunks_started = False
    slice_counter = 0
    ctrl_index = 0
    deleting = operation["operation"] == "delete"
    delete_stage = "list"
    reader = (
        None
        if camera or uploading
        else control.Reply(
            {
                "operation": "list",
                "kind": operation["kind"],
                "storage": operation["storage"],
            }
            if deleting
            else operation
        )
    )
    frames = av.Frames() if camera else av.OrderedFrames()
    groups = av.FecGroups()
    legacy_frames = av.LegacyFrames()
    first_probe = True
    heartbeat_count = 0
    rx_count = 0
    newest = None
    previous = None
    video = bytearray()
    initial_deadline = min(deadline, time.monotonic() + _LOGIN_NEGOTIATION)
    first = await dtls.receive(initial_deadline)
    _check(cancelled, deadline)
    if (
        first is not None
        and isinstance(first, bytes)
        and len(first) >= 40
        and first[0] == 0
        and first[1] == 0x21
        and struct.unpack_from("<H", first, 2)[0] == 11
    ):
        if struct.unpack_from("<I", first, 36)[0] == 0:
            if not camera:
                raise DirectTutkError("auth", "framed_transport_unavailable")
            legacy = True
            await send(
                av.login(0, sequence, password, framed=False, uid=session["uid"])
            )
            sequence = (sequence + 1) & 65535
            await send(
                av.login(0x20, sequence, password, framed=False, uid=session["uid"])
            )
            sequence = (sequence + 1) & 65535
            for channel in (0, 1):
                await send(
                    av.legacy_ioctrl(
                        0x01FF, struct.pack("<I", channel) + bytes(4), sequence
                    )
                )
                sequence = (sequence + 1) & 65535
        else:
            logged_in = True
    if not legacy:
        await send(av.probe(sequence, True))
        sequence = (sequence + 1) & 65535
        first_probe = False
        if camera:
            await send(av.ioctrl(0x01FF, bytes(8), index, sequence))
            index += 1
            sequence = (sequence + 1) & 65535
        await send(av.heartbeat(sequence, heartbeat_count))
        sequence = (sequence + 1) & 65535
        heartbeat_count += 1
        previous = 0xFFFF
    last_hb = last_probe = last_login = time.monotonic()
    retries = 0

    async def start_control():
        nonlocal sequence, index, request_sent, slice_counter, ctrl_index
        if request_sent:
            return
        request = operation["job"]["init"] if uploading else control.request(operation)
        if mutation is not None and not deleting:
            mutation.before_send()
        await send(av.ioctrl(0x3001, request, index, sequence))
        index += 1
        sequence = (sequence + 1) & 65535
        slice_counter = index
        ctrl_index = index
        request_sent = True

    async def send_chunks(chunks):
        nonlocal sequence, slice_counter, ctrl_index, all_chunks_started
        for i, chunk in enumerate(chunks):
            packets = av.ioctrl_slices(0x3001, chunk, 0, slice_counter, ctrl_index)
            slice_counter = (slice_counter + len(packets)) & 65535
            ctrl_index = (ctrl_index + 1) & 65535
            for j, packet in enumerate(packets):
                if i == len(chunks) - 1 and j == len(packets) - 1:
                    all_chunks_started = True
                packet = bytearray(packet)
                struct.pack_into("<H", packet, 4, sequence)
                sequence = (sequence + 1) & 65535
                await send(bytes(packet))
            if i < len(chunks) - 1:
                await asyncio.sleep(0.05)

    while True:
        _check(cancelled, deadline)
        now = time.monotonic()
        if not camera and logged_in and not request_sent:
            await start_control()
        if (camera or not logged_in) and now - last_login >= _LOGIN_RETRY:
            if retries >= _LOGIN_RETRIES:
                raise DirectTutkError("auth", "login_timeout")
            if legacy:
                await send(
                    av.login(0, sequence, password, framed=False, uid=session["uid"])
                )
                sequence = (sequence + 1) & 65535
                await send(
                    av.login(0x20, sequence, password, framed=False, uid=session["uid"])
                )
                sequence = (sequence + 1) & 65535
            else:
                await framed_login()
            retries += 1
            last_login = now
        if not legacy and now - last_hb >= 0.1:
            await send(av.heartbeat(sequence, heartbeat_count, newest, previous, now))
            sequence = (sequence + 1) & 65535
            heartbeat_count += 1
            previous = newest
            last_hb = now
        if not legacy and now - last_probe >= 0.2:
            await send(av.probe(sequence, first_probe, now))
            sequence = (sequence + 1) & 65535
            first_probe = False
            last_probe = now
        incoming = await dtls.receive(min(deadline, time.monotonic() + 0.05))
        if incoming is None:
            continue
        if (
            not isinstance(incoming, bytes)
            or len(incoming) < 8
            or len(incoming) > 65535
            or struct.unpack_from("<H", incoming, 2)[0] != 11
        ):
            raise DirectTutkError("transfer", "invalid_av_packet")
        rx_count += 1
        kind, flag = incoming[0], incoming[1]
        if kind == 0 and flag == 0x21:
            if not camera:
                logged_in = True
            continue
        complete = []
        if legacy:
            if kind == 0 and flag in (0x10, 0x70) and len(incoming) >= 24:
                reply = bytearray(incoming[:24])
                reply[1] = 0x11 if flag == 0x10 else 0x71
                if flag == 0x10:
                    reply[9] = 0x11
                reply[16:18] = b"\0\0"
                await send(bytes(reply))
                continue
            if flag & 8:
                await send(
                    av.legacy_ack(
                        sequence,
                        struct.unpack_from("<H", incoming, 4)[0],
                        legacy_ack_count,
                    )
                )
                sequence = (sequence + 1) & 65535
                legacy_ack_count += 1
            frame = legacy_frames.add(incoming)
            if frame is not None:
                complete.append(frame)
        else:
            if kind == 10 and len(incoming) >= 16:
                await send(
                    av.probe_ack(struct.unpack_from("<H", incoming, 8)[0], rx_count)
                )
                rx_count = 0
                continue
            if kind != 12:
                continue
            if incoming[1] & 8 and len(incoming) >= 16:
                await send(
                    av.probe_ack(struct.unpack_from("<H", incoming, 8)[0], rx_count)
                )
                rx_count = 0
            parts = groups.add(incoming)
            group_offset = 16 if incoming[1] & 8 else 8
            if len(incoming) >= group_offset + 8 and incoming[group_offset + 3] > 0:
                packet_sequence = struct.unpack_from("<H", incoming, 4)[0]
                if (
                    newest is None
                    or ((packet_sequence - newest + 32768) & 65535) - 32768 > 0
                ):
                    newest = packet_sequence
            for part in parts:
                frame = frames.add(part)
                if camera:
                    if frame is not None:
                        complete.append(frame)
                else:
                    complete.extend(frame)
        for frame in complete:
            if camera:
                if frame.startswith(b"\xff\xd8"):
                    image = await _jpeg(frame, cancelled, deadline)
                    if legacy:
                        for channel in (0, 1):
                            await send(
                                av.legacy_ioctrl(
                                    0x02FF,
                                    struct.pack("<I", channel) + bytes(4),
                                    sequence,
                                )
                            )
                            sequence = (sequence + 1) & 65535
                    else:
                        await send(av.ioctrl(0x02FF, bytes(8), index, sequence))
                    return {"kind": "camera", "bytes": image}
                if frame.startswith((b"\0\0\1", b"\0\0\0\1")):
                    start = max(0, len(video) - 4)
                    video.extend(frame)
                    if len(video) > 4 * 1024 * 1024:
                        raise DirectTutkError("transfer", "video_too_large")
                    if any(
                        (video[i + 3] & 31) == 5
                        for i in range(start, len(video) - 3)
                        if video[i : i + 3] == b"\0\0\1"
                    ):
                        image = await _jpeg(bytes(video), cancelled, deadline)
                        if legacy:
                            for channel in (0, 1):
                                await send(
                                    av.legacy_ioctrl(
                                        0x02FF,
                                        struct.pack("<I", channel) + bytes(4),
                                        sequence,
                                    )
                                )
                                sequence = (sequence + 1) & 65535
                        else:
                            await send(av.ioctrl(0x02FF, bytes(8), index, sequence))
                        return {"kind": "camera", "bytes": image}
            else:
                if not request_sent:
                    continue
                if uploading and upload_phase in ("init", "terminal"):
                    head, _, _ = frame.partition(b"\n\n")

                    def unique(pairs):
                        output = {}
                        for key, item in pairs:
                            if key in output:
                                raise ValueError("duplicate field")
                            output[key] = item
                        return output

                    try:
                        value = json.loads(head, object_pairs_hook=unique)
                    except ValueError, UnicodeError:
                        raise DirectTutkError("transfer", "invalid_control") from None
                    if not isinstance(value, dict):
                        raise DirectTutkError("transfer", "invalid_control")
                    if value.get("cmdtype") in (0x100, 0x101, 0xFFFFFFFF):
                        continue
                    if upload_phase == "init":
                        chunks = upload.initialized(value)
                        upload_phase = "terminal"
                        upload_task = asyncio.create_task(send_chunks(chunks))
                        owned_tasks.add(upload_task)
                        continue
                    if not all_chunks_started:
                        raise DirectTutkError("transfer", "premature_ack")
                    await upload_task
                    upload.completed(value)
                    mutation.mark_acknowledged()
                    upload_phase = "list"
                    next_op = {
                        "operation": "list",
                        "kind": "model",
                        "storage": operation["storage"],
                    }
                    reader = control.Reply(next_op, 2)
                    await send(
                        av.ioctrl_slices(
                            0x3001,
                            control.request(next_op, 2),
                            sequence,
                            slice_counter,
                            ctrl_index,
                        )[0]
                    )
                    slice_counter = (slice_counter + 1) & 65535
                    ctrl_index = (ctrl_index + 1) & 65535
                    sequence = (sequence + 1) & 65535
                    continue
                result = reader.consume(frame)
                if result is not None:
                    if deleting and delete_stage == "list":
                        matches = [
                            entry
                            for entry in result["files"]
                            if entry.get("path") == operation["path"]
                        ]
                        if len(matches) != 1 or (
                            "expected_size" in operation
                            and matches[0].get("size") != operation["expected_size"]
                        ):
                            raise DirectTutkError("validation", "file_precheck_failed")
                        delete_stage = "delete"
                        reader = control.Reply(operation, 2)
                        request = delete_request(operation["path"], True, 2)
                        mutation.before_send()
                        await send(av.ioctrl(0x3001, request, index, sequence))
                        index += 1
                        sequence = (sequence + 1) & 65535
                        continue
                    if uploading and upload_phase == "list":
                        matches = [
                            entry["path"]
                            for entry in result["files"]
                            if isinstance(entry.get("path"), str)
                            and entry["path"].rsplit("/", 1)[-1]
                            == operation["job"]["remote_name"]
                        ]
                        if len(matches) != 1:
                            return {
                                "kind": "upload",
                                "receipt": mutation.receipt(
                                    "uploaded_unverified", "path_not_unique"
                                ),
                                "actual_path": None,
                            }
                        upload_path = matches[0]
                        upload_phase = "download"
                        next_op = {"operation": "download", "path": upload_path}
                        reader = control.Reply(next_op, 3)
                        await send(
                            av.ioctrl_slices(
                                0x3001,
                                control.request(next_op, 3),
                                sequence,
                                slice_counter,
                                ctrl_index,
                            )[0]
                        )
                        slice_counter = (slice_counter + 1) & 65535
                        ctrl_index = (ctrl_index + 1) & 65535
                        sequence = (sequence + 1) & 65535
                        continue
                    if uploading and upload_phase == "download":
                        checked = upload.verified(result["bytes"])
                        return {
                            "kind": "upload",
                            "receipt": mutation.receipt(checked["status"]),
                            "actual_path": upload_path,
                        }
                    if result["kind"] == "download":
                        result["size"] = len(result["bytes"])
                    if result["kind"] == "delete":
                        return {
                            "kind": "delete",
                            "receipt": mutation.receipt(
                                "acknowledged" if result["result"] == 0 else "rejected"
                            ),
                        }
                    return result


async def _operation(dtls, session, operation, cancelled, deadline, mutation=None):
    owned_tasks = set()
    try:
        return await _operation_inner(
            dtls, session, operation, cancelled, deadline, mutation, owned_tasks
        )
    finally:
        for task in owned_tasks:
            if not task.done():
                task.cancel()
        if owned_tasks:
            await asyncio.gather(*owned_tasks, return_exceptions=True)


async def async_run_direct(session, operation, *, cancelled, deadline, mutation=None):
    """One complete operation; settle socket, TLS and subprocess before returning."""
    _validate(session, operation, cancelled, deadline)
    mutation = (
        (mutation or MutationHandoff("delete", operation["path"]))
        if operation.get("operation") == "delete"
        else (
            mutation
            or MutationHandoff(
                "upload",
                operation["job"]["remote_name"],
                {
                    **{k: operation["job"][k] for k in ("md5", "sha256", "size")},
                    "historyRotationAllowed": operation["storage"] == "emmc",
                },
            )
        )
        if operation.get("operation") == "upload"
        else None
    )
    stage = "rendezvous"
    transport = dtls = None
    try:
        _check(cancelled, deadline)
        transport = await rendezvous.connect(
            session["uid"],
            session["authkey"],
            session["region"],
            cancelled=cancelled.is_set,
            deadline=deadline,
        )
        stage = "handshake"
        from .dtls import DtlsSession

        dtls = await DtlsSession.connect(
            transport,
            session["passwd"],
            deadline=deadline,
            send_probe=transport.send_probe if transport.peer.punched else None,
        )
        transport.established = True
        stage = "transfer"
        return await _operation(dtls, session, operation, cancelled, deadline, mutation)
    except UploadRejected:
        if mutation is not None:
            raise MutationFailure(
                mutation.receipt("rejected", "printer_refused")
            ) from None
        raise
    except DirectTutkError:
        if mutation is not None:
            raise mutation.failure() from None
        raise
    except Exception:
        if mutation is not None:
            raise mutation.failure() from None
        if cancelled.is_set() or time.monotonic() >= deadline:
            raise DirectTutkError("cancel", "cancelled_or_expired") from None
        raise DirectTutkError(stage, "failed") from None
    finally:
        if dtls is not None:
            try:
                result = dtls.close()
                if inspect.isawaitable(result):
                    await result
            finally:
                if transport is not None:
                    await transport.aclose()
        elif transport is not None:
            await transport.aclose()
