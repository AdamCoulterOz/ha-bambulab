"""Independent literal cross-language protocol fixtures; no live data."""

import json
from pathlib import Path

import pytest
from pybambu.tutk_direct import av, control, fec

P = Path(__file__).resolve().parents[1] / "fixtures/tutk-wire/vectors.json"
V = {v["name"]: v for v in json.loads(P.read_text())["vectors"]}


@pytest.mark.parametrize(
    "name",
    [
        "framed_camera_start_channel_0",
        "framed_camera_stop_channel_0",
        "framed_list_model_internal",
        "framed_file_download",
    ],
)
def test_literal_ioctrl(name):
    v = V[name]
    i = v["input"]
    data = bytes.fromhex(i["data_hex"]) if "data_hex" in i else i["json_utf8"].encode()
    assert av.ioctrl(
        i["io_type"], data, i["request_index"], i["packet_sequence"]
    ) == bytes.fromhex(v["packet_hex"])


def test_literal_reassembly_and_duplicate_suppression():
    v = V["framed_ctrl_reply_two_slices"]
    groups = av.FecGroups()
    frames = av.Frames()
    result = []
    for packet in v["packet_hex"]:
        for piece in groups.add(bytes.fromhex(packet)):
            item = frames.add(piece)
            if item is not None:
                result.append(item)
    assert result == [v["input"]["expected_utf8"].encode()]
    assert frames.add(bytes.fromhex(v["slice_hex"][0])) is None
    assert frames.add(bytes.fromhex(v["slice_hex"][1])) is None


def test_literal_download_and_notifications():
    v = V["download_terminal_with_binary"]
    reader = control.Reply(
        {"operation": "download", "path": "/synthetic/sample.3mf"},
        sequence=v["sequence"],
    )
    assert reader.consume(V["unsolicited_notification"]["frame_utf8"].encode()) is None
    result = reader.consume(bytes.fromhex(v["frame_hex"]))
    assert (
        result["bytes"] == bytes.fromhex(v["binary_hex"]) and result["md5"] == v["md5"]
    )


def test_literal_fec_and_probe():
    v = V["fec_k2_parity_row2"]
    assert fec.encode([bytes.fromhex(x) for x in v["data_hex"]], 2) == bytes.fromhex(
        v["parity_hex"]
    )
    v = V["probe_ack"]
    assert av.probe_ack(v["echo_ms16"], v["received_since_ack"]) == bytes.fromhex(
        v["packet_hex"]
    )


@pytest.mark.parametrize(
    "name", ["invalid_slice_zero_count", "invalid_slice_truncated"]
)
def test_literal_bad_slice(name):
    with pytest.raises(av.AvError):
        av.parse_slice(bytes.fromhex(V[name]["slice_hex"]))


def test_literal_av_login_and_initial_packets():
    data = json.loads((P.parent / "av-login.json").read_text())
    i = data["inputs"]
    items = {x["name"]: x for x in data["requests"]}
    assert av.login(0, i["framed_nonce"], i["password_ascii"]) == bytes.fromhex(
        items["framed_step_00"]["hex"]
    )
    assert av.login(0x20, i["framed_nonce"] + 1, i["password_ascii"]) == bytes.fromhex(
        items["framed_step_20"]["hex"]
    )
    assert av.login(
        0, 1, i["password_ascii"], framed=False, uid=i["synthetic_uid_ascii"]
    ) == bytes.fromhex(items["legacy_step_00"]["hex"])
    assert av.login(
        0x20, 2, i["password_ascii"], framed=False, uid=i["synthetic_uid_ascii"]
    ) == bytes.fromhex(items["legacy_step_20"]["hex"])
    packets = {x["name"]: x for x in data["synthetic_initial_packets"]}
    assert av.probe(1, True, 4.66) == bytes.fromhex(packets["first_probe"]["hex"])
    assert av.heartbeat(2, 0, now=4.66) == bytes.fromhex(
        packets["first_ctrl_heartbeat"]["hex"]
    )
