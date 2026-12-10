import json

import pytest

from custom_components.bambu_lab.pybambu.tutk_direct.mutations import (
    correlated_mutation_reply,
    delete_request,
    prepare_upload,
)


def test_delete_requires_exact_confirmed_path_and_correlated_reply():
    assert json.loads(delete_request("/userdata/model/a.3mf", True))["req"][
        "paths"
    ] == ["/userdata/model/a.3mf"]
    for path in ("/x/*", "/x/../a", "/x/"):
        with pytest.raises(ValueError):
            delete_request(path, True)
    with pytest.raises(ValueError):
        delete_request("/x", False)
    assert (
        correlated_mutation_reply({"cmdtype": 3, "sequence": 1, "result": 0}, 3, 1) == 0
    )
    with pytest.raises(ValueError):
        correlated_mutation_reply({"cmdtype": 3, "sequence": 2, "result": 0}, 3, 1)


def test_upload_rotation_and_final_chunk_digest():
    source = bytes([7]) * 40000
    with pytest.raises(ValueError):
        prepare_upload(source, "part.3mf", "emmc", False)
    with pytest.raises(ValueError):
        prepare_upload(source, "part.3mf", "udisk", False)
    job = prepare_upload(source, "part.3mf", "emmc", True)
    chunks = list(job["chunks"](31, 0))
    assert len(chunks) == 2
    first, body = chunks[0].split(b"\n\n", 1)
    last, _ = chunks[1].split(b"\n\n", 1)
    assert (
        "file_md5" not in json.loads(first)["req"]
        and json.loads(last)["req"]["file_md5"] == job["md5"]
    )
    assert body == source[: 31 * 1024]
    with pytest.raises(ValueError):
        list(job["chunks"](32, 0))
    with pytest.raises(ValueError):
        list(job["chunks"](31, 1))


def test_multi_slice_control_wrap_and_single_slice_compatibility():
    import struct

    from custom_components.bambu_lab.pybambu.tutk_direct.av import ioctrl, ioctrl_slices

    body = bytes([7]) * 2500
    slices = ioctrl_slices(0x3001, body, 65535, 65535, 8)
    assert len(slices) == 3
    assert struct.unpack_from("<H", slices[0], 4)[0] == 65535
    assert struct.unpack_from("<H", slices[1], 4)[0] == 0
    assert struct.unpack_from("<H", slices[1], 18)[0] == 0
    assert b"".join(p[36:] for p in slices) == struct.pack("<I", 0x3001) + body
    assert ioctrl_slices(0x3001, b"abc", 1, 2, 2) == [ioctrl(0x3001, b"abc", 2, 1)]


def test_receipt_requires_terminal_ack_and_matching_readback():
    from custom_components.bambu_lab.pybambu.tutk_direct.mutations import UploadReceipt

    job = prepare_upload(b"hello", "x.3mf", "emmc", True)
    with pytest.raises(ValueError):
        UploadReceipt(job).initialized({"cmdtype": 5, "sequence": 1, "result": 19})
    r = UploadReceipt(job)
    assert (
        len(
            r.initialized(
                {
                    "cmdtype": 5,
                    "sequence": 1,
                    "result": 1,
                    "reply": {"chunk_size": 31, "offset": 0},
                }
            )
        )
        == 1
    )
    with pytest.raises(ValueError):
        r.verified(b"hello")
    r.completed({"cmdtype": 5, "sequence": 1, "result": 0})
    with pytest.raises(ValueError):
        r.verified(b"wrong")
    assert r.verified(b"hello")["status"] == "verified"
    r = UploadReceipt(job)
    r.initialized(
        {
            "cmdtype": 5,
            "sequence": 1,
            "result": 1,
            "reply": {"chunk_size": 31, "offset": 0},
        }
    )
    r.completed({"cmdtype": 5, "sequence": 1, "result": 0})
    assert r.unreadable()["status"] == "uploaded_unverified"


def test_handoff_marks_possible_delivery_and_never_retries():
    from custom_components.bambu_lab.pybambu.tutk_direct.mutations import (
        MutationHandoff,
    )

    marker = MutationHandoff(
        "upload",
        "unique.3mf",
        {"sha256": "a", "md5": "b", "size": 1, "historyRotationAllowed": True},
    )
    assert marker.failure().receipt["status"] == "not_sent"
    marker.before_send()
    receipt = marker.failure().receipt
    assert (
        receipt["status"] == "unknown"
        and receipt["retryable"] is False
        and receipt["historyEffectsUncertain"] is True
    )
    with pytest.raises(ValueError):
        marker.before_send()


def test_delete_rejects_escaped_and_utf8_wire_payload_over_one_packet():
    with pytest.raises(ValueError):
        delete_request("/" + '"' * 600, True)
    with pytest.raises(ValueError):
        delete_request("/" + "é" * 495, True)
