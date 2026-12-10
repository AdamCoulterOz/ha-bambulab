"""Fresh AMS drying snapshots only use complete, single, non-retained reports."""

import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from pybambu.bambu_client import BambuClient
from pybambu.models import AMSInstance, AMSList

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def packet():
    return {
        "command": "push_status",
        "gcode_state": "FINISH",
        "ams_status": 0,
        "ams": {"tray_now": "255", "ams": [unit("0")]},
    }


def unit(index):
    return {
        "id": index,
        "humidity_raw": "45",
        "temp": "28.7",
        "dry_time": 0,
        "tray": [
            {"id": "0", "tray_type": "PLA", "tray_sub_brands": "Basic"},
            {"id": "1", "tray_type": "PLA", "tray_sub_brands": "Matte"},
            {"id": "2", "tray_type": "PETG", "tray_sub_brands": ""},
            {"id": "3"},
        ],
    }


def ams_list():
    ams = AMSList(MagicMock())
    ams.data[0] = AMSInstance(MagicMock(), "AMS 2 Pro", 0)
    return ams


def record(ams, data, seconds=10, requested=None):
    return ams.record_drying_telemetry(
        data, NOW + timedelta(seconds=seconds), seconds, requested
    )


def test_snapshot_is_an_immutable_copy_of_only_report_fields():
    ams = ams_list()
    data = packet()
    data["ams"]["ams"][0]["tray"][0]["tag_uid"] = "not-exported"
    assert record(ams, data)
    snapshot = ams.data[0].drying_telemetry
    assert snapshot.received_at == NOW + timedelta(seconds=10)
    attributes = snapshot.attributes()
    assert {
        key: attributes[key]
        for key in (
            "humidity",
            "temperature",
            "remaining_drying_minutes",
            "printer_state",
            "ams_status",
            "active_tray",
        )
    } == {
        "humidity": 45,
        "temperature": 28.7,
        "remaining_drying_minutes": 0,
        "printer_state": "finish",
        "ams_status": 0,
        "active_tray": 255,
    }
    assert [
        {key: tray[key] for key in ("id", "type", "sub_brand")}
        for tray in attributes["trays"]
    ] == [
        {"id": 0, "type": "PLA", "sub_brand": "Basic"},
        {"id": 1, "type": "PLA", "sub_brand": "Matte"},
        {"id": 2, "type": "PETG", "sub_brand": ""},
        {"id": 3, "type": "", "sub_brand": ""},
    ]
    assert not attributes["material_detection_complete"]
    data["ams"]["ams"][0]["tray"][0]["tray_type"] = "changed"
    assert snapshot.attributes()["trays"][0]["type"] == "PLA"
    assert "not-exported" not in str(snapshot.attributes())


@pytest.mark.parametrize(
    "change",
    [
        lambda p: p.pop("gcode_state"),
        lambda p: p.pop("ams_status"),
        lambda p: p["ams"].pop("tray_now"),
        lambda p: p["ams"]["ams"][0].pop("humidity_raw"),
        lambda p: p["ams"]["ams"][0].update(temp="nan"),
        lambda p: p["ams"]["ams"][0].update(dry_time=-1),
        lambda p: p["ams"]["ams"][0]["tray"].pop(),
        lambda p: p["ams"]["ams"][0]["tray"][1].update(id="0"),
        lambda p: p["ams"]["ams"][0]["tray"][0].pop("tray_sub_brands"),
        lambda p: p["ams"]["ams"].append(deepcopy(p["ams"]["ams"][0])),
    ],
)
def test_incomplete_or_ambiguous_packet_does_not_refresh(change):
    ams = ams_list()
    assert record(ams, packet())
    previous = ams.data[0].drying_telemetry
    data = packet()
    change(data)
    assert not record(ams, data, 100)
    assert ams.data[0].drying_telemetry is previous


def test_unchanged_values_refresh_after_interval_or_explicit_request():
    ams = ams_list()
    assert record(ams, packet())
    assert not record(ams, packet(), 11)
    assert record(ams, packet(), 12, requested=11)
    assert not record(ams, packet(), 13, requested=11)
    assert record(ams, packet(), 28)
    assert ams.data[0].drying_telemetry.received_at == NOW + timedelta(seconds=28)


def test_mixed_ams_complete_units_are_isolated():
    ams = ams_list()
    ams.data[1] = AMSInstance(MagicMock(), "AMS 2 Pro", 1)
    data = packet()
    second = unit("1")
    second.pop("temp")
    data["ams"]["ams"].append(second)
    assert record(ams, data)
    assert ams.data[0].drying_telemetry is not None
    assert ams.data[1].drying_telemetry is None
    assert ams.invalidate_drying_telemetry()
    assert ams.data[0].drying_telemetry is None


def test_ht_requires_exact_single_slot_and_3h_is_excluded():
    ams = ams_list()
    ams.data[128] = AMSInstance(MagicMock(), "AMS HT", 128)
    ams.data[32] = AMSInstance(MagicMock(), "AMS 3H", 32)
    ht = unit("128")
    ht["tray"] = [{"id": "0"}]
    h3 = unit("32")
    data = packet()
    data["ams"]["ams"] = [ht, h3]
    assert record(ams, data)
    assert ams.data[128].drying_telemetry is not None
    assert ams.data[32].drying_telemetry is None


def test_retained_and_disconnect_never_leave_fresh_snapshot():
    client = BambuClient({"host": "", "serial": "TEST", "device_type": "X2D"})
    client.client = MagicMock()
    client._callback = MagicMock()
    client._loaded_slicer_settings = True
    client._on_device_confirmed = MagicMock()
    client._device.print_update = MagicMock()
    client._device.ams.data[0] = AMSInstance(client, "AMS 2 Pro", 0)
    message = SimpleNamespace(
        topic="device/TEST/report",
        payload=json.dumps({"print": packet()}).encode(),
        retain=True,
    )
    client.on_message(client.client, None, message)
    assert client._device.ams.data[0].drying_telemetry is None
    message.retain = False
    client.on_message(client.client, None, message)
    assert client._device.ams.data[0].drying_telemetry is not None
    client.disconnect()
    assert client._device.ams.data[0].drying_telemetry is None


def test_force_refresh_accepts_a_second_unchanged_complete_packet():
    import asyncio

    client = BambuClient({"host": "", "serial": "TEST", "device_type": "X2D"})
    client.client = MagicMock()
    client.client.publish.return_value.rc = 0
    client._loaded_slicer_settings = True
    client._on_device_confirmed = MagicMock()
    client._device.print_update = MagicMock()
    client._device.ams.data[0] = AMSInstance(client, "AMS 2 Pro", 0)
    message = SimpleNamespace(
        topic="device/TEST/report",
        payload=json.dumps({"print": packet()}).encode(),
        retain=False,
    )
    client.on_message(client.client, None, message)
    first = client._device.ams.data[0].drying_telemetry
    asyncio.run(client.refresh())
    client.on_message(client.client, None, message)
    assert client._device.ams.data[0].drying_telemetry.received_at > first.received_at


def test_disconnect_during_packet_processing_cannot_restore_stale_snapshot():
    client = BambuClient({"host": "", "serial": "TEST", "device_type": "X2D"})
    client.client = MagicMock()
    monitor = client.client
    client._loaded_slicer_settings = True
    client._on_device_confirmed = MagicMock()
    client._device.ams.data[0] = AMSInstance(client, "AMS 2 Pro", 0)
    client._device.print_update = MagicMock(
        side_effect=lambda **kwargs: client.disconnect()
    )
    message = SimpleNamespace(
        topic="device/TEST/report",
        payload=json.dumps({"print": packet()}).encode(),
        retain=False,
    )
    client.on_message(monitor, None, message)
    assert client._device.ams.data[0].drying_telemetry is None


def _message_client():
    client = BambuClient({"host": "", "serial": "TEST", "device_type": "X2D"})
    client.client = MagicMock()
    client._loaded_slicer_settings = True
    client._on_device_confirmed = MagicMock()
    client._device.print_update = MagicMock()
    client._device.ams.data[0] = AMSInstance(client, "AMS 2 Pro", 0)
    return client


def test_old_callback_cannot_stamp_replaced_monitor_session():
    client = _message_client()
    old_monitor = client.client

    class ReplacedMessage:
        retain = False
        payload = json.dumps({"print": packet()}).encode()

        @property
        def topic(self):
            # Replacement at the old source-check/capture gap.
            with client._signing_lock:
                client.client = MagicMock()
                client._connect_generation += 1
                client._drying_snapshot_epoch += 1
            return "device/TEST/report"

    client.on_message(old_monitor, None, ReplacedMessage())
    assert client._device.ams.data[0].drying_telemetry is None


def test_monitor_disconnect_during_processing_cannot_restore_snapshot():
    client = _message_client()
    client._device.print_update.side_effect = lambda **kwargs: client._on_disconnect()
    message = SimpleNamespace(
        topic="device/TEST/report",
        payload=json.dumps({"print": packet()}).encode(),
        retain=False,
    )
    client.on_message(client.client, None, message)
    assert client._device.ams.data[0].drying_telemetry is None


@pytest.mark.parametrize("security", [{}, {"command": "app_cert_install"}])
def test_security_envelope_never_certifies_a_drying_snapshot(security):
    client = _message_client()
    message = SimpleNamespace(
        topic="device/TEST/report",
        retain=False,
        payload=json.dumps({"print": packet(), "security": security}).encode(),
    )
    client.on_message(client.client, None, message)
    assert client._device.ams.data[0].drying_telemetry is None


def test_delayed_old_packet_cannot_consume_new_force_refresh(monkeypatch):
    import pybambu.bambu_client as module

    client = _message_client()
    ams = client._device.ams
    assert ams.record_drying_telemetry(packet(), NOW, 10)
    clock = {"now": 11}
    monkeypatch.setattr(module.time, "monotonic", lambda: clock["now"])
    mock_datetime = MagicMock()
    mock_datetime.now.side_effect = lambda zone: NOW + timedelta(seconds=clock["now"])
    monkeypatch.setattr(module, "datetime", mock_datetime)

    def delayed_processing(**kwargs):
        clock["now"] = 1000
        client._drying_snapshot_requested_at = 999

    client._device.print_update.side_effect = delayed_processing
    message = SimpleNamespace(
        topic="device/TEST/report",
        retain=False,
        payload=json.dumps({"print": packet()}).encode(),
    )
    client.on_message(client.client, None, message)
    assert ams.data[0].drying_telemetry.received_at == NOW
    client._device.print_update.side_effect = None
    client.on_message(client.client, None, message)
    assert ams.data[0].drying_telemetry.received_at == NOW + timedelta(seconds=1000)


def test_drying_time_supported_domain_is_at_most_24_hours():
    ams = ams_list()
    data = packet()
    data["ams"]["ams"][0]["dry_time"] = 1440
    assert record(ams, data)
    previous = ams.data[0].drying_telemetry
    data["ams"]["ams"][0]["dry_time"] = 1441
    assert not record(ams, data, 100)
    assert ams.data[0].drying_telemetry is previous


def detected_packet():
    data = packet()
    data["ams"].update(
        tray_exist_bits="7", tray_read_done_bits="7", tray_is_bbl_bits="7"
    )
    trays = data["ams"]["ams"][0]["tray"]
    for index, tray in enumerate(trays[:3]):
        tray.update(
            state=11,
            tray_info_idx=f"GFA0{index}",
            tag_uid=f"{index + 1:016x}",
            tray_uuid=f"{index + 11:032x}",
            drying_temp="55",
            drying_time="8",
        )
    trays[3] = {"id": "3", "state": 0}
    return data


def test_detected_slots_and_mask_confirmed_empty_have_safe_metadata():
    ams = ams_list()
    data = detected_packet()
    assert record(ams, data)
    attributes = ams.data[0].drying_telemetry.attributes()
    assert attributes["material_detection_complete"]
    tray = attributes["trays"][0]
    assert tray["filament_id"] == "GFA00"
    assert tray["rfid_read_complete"] is True and tray["reported_bambu"] is True
    assert len(tray["identity_hash"]) == 64
    assert (
        tray["reported_drying_temperature"] == 55 and tray["reported_drying_time"] == 8
    )
    assert attributes["trays"][3]["type"] == ""
    assert attributes["trays"][3]["reported_bambu"] is None
    assert data["ams"]["ams"][0]["tray"][0]["tag_uid"] not in str(attributes)
    assert data["ams"]["ams"][0]["tray"][0]["tray_uuid"] not in str(attributes)


def test_fresh_same_material_different_reel_changes_identity_hash():
    ams = ams_list()
    data = detected_packet()
    assert record(ams, data)
    previous = ams.data[0].drying_telemetry.attributes()["trays"][0]
    data["ams"]["ams"][0]["tray"][0]["tag_uid"] = "00000000000000ff"
    assert record(ams, data, 30)
    current = ams.data[0].drying_telemetry.attributes()["trays"][0]
    assert current["filament_id"] == previous["filament_id"]
    assert current["identity_hash"] != previous["identity_hash"]


@pytest.mark.parametrize(
    "field,value",
    [
        ("tray_exist_bits", None),
        ("tray_read_done_bits", None),
        ("tray_is_bbl_bits", None),
        ("tray_read_done_bits", "6"),
        ("tray_is_bbl_bits", "garbage"),
    ],
)
def test_missing_or_unread_masks_never_claim_detection_complete(field, value):
    ams = ams_list()
    data = detected_packet()
    # Use legacy ID-only empty if the occupancy mask is missing: state=0 is
    # accepted only when the same packet confirms the slot is unoccupied.
    if field == "tray_exist_bits":
        data["ams"]["ams"][0]["tray"][3] = {"id": "3"}
    data["ams"][field] = value
    assert record(ams, data)
    assert not ams.data[0].drying_telemetry.material_detection_complete


@pytest.mark.parametrize(
    "field,value",
    [
        ("tag_uid", "0000000000000000"),
        ("tray_uuid", "00000000000000000000000000000000"),
        ("tray_info_idx", ""),
        ("tag_uid", "bad"),
        ("state", 1),
    ],
)
def test_unknown_reel_profile_or_pending_state_is_not_complete(field, value):
    ams = ams_list()
    data = detected_packet()
    data["ams"]["ams"][0]["tray"][0][field] = value
    assert record(ams, data)
    assert not ams.data[0].drying_telemetry.material_detection_complete


@pytest.mark.parametrize(
    "mutate",
    [
        lambda p: p["ams"].pop("tray_exist_bits"),
        lambda p: p["ams"].update(tray_exist_bits="f"),
        lambda p: p["ams"].update(tray_exist_bits="6"),
        lambda p: p["ams"]["ams"][0]["tray"][0].update(state=0),
        lambda p: p["ams"]["ams"][0]["tray"][3].update(tray_type="PLA"),
    ],
)
def test_conflicting_occupancy_or_unverifiable_empty_never_refreshes(mutate):
    ams = ams_list()
    data = detected_packet()
    mutate(data)
    assert not record(ams, data)
    assert ams.data[0].drying_telemetry is None


def test_rfid_data_is_not_reused_from_previous_report():
    ams = ams_list()
    data = detected_packet()
    assert record(ams, data)
    data["ams"]["ams"][0]["tray"][0].pop("tray_info_idx")
    data["ams"]["ams"][0]["tray"][0].pop("tag_uid")
    assert record(ams, data, 30)
    attributes = ams.data[0].drying_telemetry.attributes()
    assert not attributes["material_detection_complete"]
    assert attributes["trays"][0]["filament_id"] is None
    assert attributes["trays"][0]["identity_hash"] is None


def test_missing_occupancy_does_not_report_official_flags():
    ams = ams_list()
    data = detected_packet()
    data["ams"].pop("tray_exist_bits")
    data["ams"]["ams"][0]["tray"][3] = {"id": "3"}
    assert record(ams, data)
    attributes = ams.data[0].drying_telemetry.attributes()
    assert not attributes["material_detection_complete"]
    assert attributes["trays"][0]["rfid_read_complete"] is None
    assert attributes["trays"][0]["reported_bambu"] is None


def test_reported_non_bambu_is_never_converted_to_official():
    ams = ams_list()
    data = detected_packet()
    data["ams"]["tray_is_bbl_bits"] = "6"
    assert record(ams, data)
    attributes = ams.data[0].drying_telemetry.attributes()
    assert attributes["material_detection_complete"]
    assert attributes["trays"][0]["rfid_read_complete"] is True
    assert attributes["trays"][0]["reported_bambu"] is False


@pytest.mark.parametrize(
    "value,expected",
    [
        ([], []),
        ([2, 9999], [2, 9999]),
        (None, None),
        ("", None),
        ([True], None),
        (["1"], None),
        ([-1], None),
        ([1.5], None),
        ([2147483648], None),
        ([1] * 65, None),
    ],
)
def test_refusal_reasons_are_nullable_and_from_this_report_only(value, expected):
    ams = ams_list()
    data = detected_packet()
    data["ams"]["ams"][0]["dry_sf_reason"] = value
    assert record(ams, data)
    assert (
        ams.data[0].drying_telemetry.attributes()["drying_refusal_reasons"] == expected
    )
    if isinstance(value, list):
        value.append(777)
        assert (
            ams.data[0].drying_telemetry.attributes()["drying_refusal_reasons"]
            == expected
        )


def test_missing_refusal_reason_is_unknown_and_does_not_reuse_previous():
    ams = ams_list()
    data = detected_packet()
    data["ams"]["ams"][0]["dry_sf_reason"] = []
    assert record(ams, data)
    assert ams.data[0].drying_telemetry.attributes()["drying_refusal_reasons"] == []
    data["ams"]["ams"][0].pop("dry_sf_reason")
    assert record(ams, data, 30)
    assert ams.data[0].drying_telemetry.attributes()["drying_refusal_reasons"] is None


def test_each_ams_refusal_reason_comes_from_its_own_unit():
    ams = ams_list()
    ams.data[1] = AMSInstance(MagicMock(), "AMS 2 Pro", 1)
    data = detected_packet()
    data["ams"]["ams"][0]["dry_sf_reason"] = []
    second = unit("1")
    second["dry_sf_reason"] = [1]
    data["ams"]["ams"].append(second)
    data["ams"].update(
        tray_exist_bits="77", tray_read_done_bits="77", tray_is_bbl_bits="77"
    )
    assert record(ams, data)
    assert ams.data[0].drying_telemetry.attributes()["drying_refusal_reasons"] == []
    assert ams.data[1].drying_telemetry.attributes()["drying_refusal_reasons"] == [1]


def test_mask_hex_format_matches_existing_parser():
    ams = ams_list()
    data = detected_packet()
    data["ams"].update(
        tray_exist_bits="0x7", tray_read_done_bits=" 7 ", tray_is_bbl_bits=7
    )
    assert record(ams, data)
    assert ams.data[0].drying_telemetry.material_detection_complete


@pytest.mark.parametrize("state", [None, "invalid", 1, 2, 8])
def test_missing_invalid_or_unstable_state_keeps_basic_snapshot_incomplete(state):
    ams = ams_list()
    data = detected_packet()
    tray = data["ams"]["ams"][0]["tray"][0]
    if state is None:
        tray.pop("state")
    else:
        tray["state"] = state
    assert record(ams, data)
    assert not ams.data[0].drying_telemetry.material_detection_complete
    assert ams.data[0].drying_telemetry.attributes()["trays"][0]["type"] == "PLA"


@pytest.mark.parametrize(
    "reading,expected", [("0", True), ("1", False), ("invalid", False), (None, False)]
)
def test_optional_reading_mask_rejects_active_or_invalid_scanning(reading, expected):
    ams = ams_list()
    data = detected_packet()
    data["ams"]["tray_reading_bits"] = reading
    assert record(ams, data)
    assert ams.data[0].drying_telemetry.material_detection_complete is expected
