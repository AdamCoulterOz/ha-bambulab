"""Provider reference evidence only; no printer calls or POST requests."""

from copy import deepcopy

import pytest
from pybambu.cloud_reprint import (
    OriginalFileRequired,
    resolve_completed_job_reference,
    revalidate_completed_job_reference,
)


def fixture():
    task = {
        "id": "12345678901234567890",
        "deviceId": "20PTEST",
        "status": 2,
        "isPrintable": True,
        "isDelete": False,
        "mode": "cloud_file",
        "modelId": "model_123",
        "profileId": 456,
        "instanceId": 789,
        "plateIndex": 2,
        "deviceModel": "X2D",
        "bedType": "textured_plate",
        "useAms": True,
        "isPublicProfile": False,
        "amsMapping": [0, 1],
        "nozzleMapping": [0, 1],
        "amsMapping2": [{"amsId": 0, "slotId": 0}, {"amsId": 0, "slotId": 1}],
        "secret": "must not pass",
    }
    task["amsDetailMapping"] = [
        {"ams": 0, "amsId": 0, "slotId": 0, "nozzleId": 0, "filamentId": "discard"},
        {"ams": 1, "amsId": 0, "slotId": 1, "nozzleId": 1},
    ]
    profile = {
        "profileId": 456,
        "modelId": "model_123",
        "extention": {
            "modelInfo": {
                "plates": [
                    {
                        "index": 1,
                        "nozzleDiameters": [0.4],
                        "filaments": [{"id": "1", "type": "PETG"}],
                    },
                    {
                        "index": 2,
                        "nozzleDiameters": [0.4, 0.4],
                        "filaments": [
                            {"id": "1", "type": "PLA"},
                            {"id": "2", "type": "PETG"},
                        ],
                    },
                ]
            }
        },
    }
    calls = []

    def task_read(ident):
        calls.append(("task", ident))
        return deepcopy(task)

    def profile_read(model, ident):
        calls.append(("profile", model, ident))
        return deepcopy(profile)

    return task, profile, calls, task_read, profile_read


def test_resolve_and_revalidate_only_allowlisted_completed_job_reference():
    task, profile, calls, read_task, read_profile = fixture()
    ref = resolve_completed_job_reference(
        task["id"], "20PTEST", read_task, read_profile
    )
    assert (
        ref["verification"] == "provider_completed_job_reference"
        and ref["payload"]["mode"] == "auto_repeat"
    )
    assert ref["sourceTaskId"] == task["id"] and ref["payload"]["plateIndex"] == 2
    assert ref["declared"]["materials"] == [
        {"id": 1, "type": "PLA", "nozzle": 0},
        {"id": 2, "type": "PETG", "nozzle": 1},
    ]
    assert (
        ref["declared"]["physicalNozzleIndices"] == [0, 1]
        and "filamentId" not in ref["payload"]["amsDetailMapping"][0]
    )
    assert "must not pass" not in str(ref)
    assert revalidate_completed_job_reference(ref, read_task, read_profile) == ref
    assert len(calls) == 4


@pytest.mark.parametrize(
    "edit",
    [
        lambda t, p: t.update(id="999"),
        lambda t, p: t.update(deviceId="OTHER"),
        lambda t, p: t.update(status=3),
        lambda t, p: t.update(isPrintable=False),
        lambda t, p: t.update(mode="cloud_slice"),
        lambda t, p: t.pop("instanceId"),
        lambda t, p: t.pop("deviceModel"),
        lambda t, p: p.update(profileId=555),
        lambda t, p: p["extention"]["modelInfo"]["plates"].pop(),
        lambda t, p: p["extention"]["modelInfo"]["plates"][1].pop("nozzleDiameters"),
        lambda t, p: p["extention"]["modelInfo"]["plates"][1].update(filaments=[]),
        lambda t, p: t.pop("amsMapping"),
        lambda t, p: p["extention"]["modelInfo"]["plates"][1]["filaments"][1].update(
            id="1"
        ),
        lambda t, p: t.update(
            nozzleInfos=[{"id": 0, "diameter": 0.8}, {"id": 1, "diameter": 0.4}]
        ),
        lambda t, p: t["amsMapping2"].pop(),
        lambda t, p: t.update(profileId=2**53),
    ],
)
def test_ineligible_or_incomplete_reference_refuses(edit):
    task, profile, _, read_task, read_profile = fixture()
    edit(task, profile)
    with pytest.raises(OriginalFileRequired, match="requires_original_file"):
        resolve_completed_job_reference(
            "12345678901234567890", "20PTEST", read_task, read_profile
        )


def test_changed_metadata_and_modified_reference_are_rejected():
    task, profile, _, read_task, read_profile = fixture()
    ref = resolve_completed_job_reference(
        task["id"], "20PTEST", read_task, read_profile
    )
    profile["extention"]["modelInfo"]["plates"][1]["filaments"][0]["type"] = "ABS"
    with pytest.raises(OriginalFileRequired):
        revalidate_completed_job_reference(ref, read_task, read_profile)
    profile["extention"]["modelInfo"]["plates"][1]["filaments"][0]["type"] = "PLA"
    ref["payload"]["bedType"] = "other"
    with pytest.raises(OriginalFileRequired):
        revalidate_completed_job_reference(ref, read_task, read_profile)


def test_changed_source_mode_rejected():
    task, profile, _, read_task, read_profile = fixture()
    ref = resolve_completed_job_reference(
        task["id"], "20PTEST", read_task, read_profile
    )
    task["mode"] = "lan_file"
    with pytest.raises(OriginalFileRequired):
        revalidate_completed_job_reference(ref, read_task, read_profile)


def test_wire_nozzle_alias_and_task_nozzles_sort_by_physical_id():
    task, profile, _, read_task, read_profile = fixture()
    plate = profile["extention"]["modelInfo"]["plates"][1]
    plate.pop("nozzleDiameters")
    plate["nozzle_diameters"] = "0.4 0.4"
    task["nozzleInfos"] = [{"id": 1, "diameter": 0.4}, {"id": 0, "diameter": 0.4}]
    ref = resolve_completed_job_reference(
        task["id"], "20PTEST", read_task, read_profile
    )
    assert ref["declared"]["nozzleSource"] == "task_and_profile"
    plate.pop("nozzle_diameters")
    ref = resolve_completed_job_reference(
        task["id"], "20PTEST", read_task, read_profile
    )
    assert ref["declared"]["nozzleSource"] == "task"


@pytest.mark.parametrize(
    "edit",
    [
        lambda t, p: t.update(
            nozzleInfos=[{"id": 1, "diameter": 0.4}, {"id": 1, "diameter": 0.4}]
        ),
        lambda t, p: t.update(nozzleInfos=[{"id": 14, "diameter": 0.4}]),
        lambda t, p: p["extention"]["modelInfo"]["plates"][1].update(
            nozzle_diameters="0.8 0.4"
        ),
    ],
)
def test_ambiguous_nozzle_data_fails(edit):
    task, profile, _, read_task, read_profile = fixture()
    edit(task, profile)
    with pytest.raises(OriginalFileRequired):
        resolve_completed_job_reference(task["id"], "20PTEST", read_task, read_profile)


@pytest.mark.parametrize(
    "edit",
    [
        lambda t: t["amsDetailMapping"].pop(),
        lambda t: t["amsDetailMapping"].append(dict(t["amsDetailMapping"][0])),
        lambda t: t["amsDetailMapping"][0].update(slotId=1),
        lambda t: t["amsDetailMapping"][0].update(nozzleId=1),
        lambda t: t["amsDetailMapping"][0].pop("slotId"),
    ],
)
def test_nozzle_join_fails_closed(edit):
    task, _, _, read_task, read_profile = fixture()
    edit(task)
    with pytest.raises(ValueError):
        resolve_completed_job_reference(task["id"], "20PTEST", read_task, read_profile)


def test_flat_legacy_join():
    task, _, _, read_task, read_profile = fixture()
    for row in task["amsDetailMapping"]:
        row.pop("amsId")
        row.pop("slotId")
    assert resolve_completed_job_reference(
        task["id"], "20PTEST", read_task, read_profile
    )["declared"]["physicalNozzleIndices"] == [0, 1]


def test_retained_history_shaped_conflict_requires_current_mapping():
    task, profile, _, read_task, read_profile = fixture()
    profile["extention"]["modelInfo"]["plates"][1]["filaments"] = [
        {"id": "2", "type": "PETG"},
        {"id": "3", "type": "PLA-S"},
    ]
    task.update(
        amsMapping=[-1, 1, 128, -1, -1],
        amsMapping2=[
            {"amsId": 255, "slotId": 255},
            {"amsId": 0, "slotId": 1},
            {"amsId": 128, "slotId": 0},
            {"amsId": 255, "slotId": 255},
            {"amsId": 255, "slotId": 255},
        ],
        nozzleMapping=None,
        amsDetailMapping=[
            {"ams": 1, "amsId": 0, "slotId": 0, "nozzleId": 1},
            {"ams": 128, "amsId": 0, "slotId": 0, "nozzleId": 0},
        ],
    )
    with pytest.raises(ValueError, match="requires_current_mapping"):
        resolve_completed_job_reference(task["id"], "20PTEST", read_task, read_profile)


def test_explicit_selection_keeps_original_nozzles():
    task, _, _, read_task, read_profile = fixture()
    task["amsDetailMapping"][0]["slotId"] = 3
    selected = [
        {"filamentId": 1, "ams": 2, "amsId": 0, "slotId": 2},
        {"filamentId": 2, "ams": 128, "amsId": 128, "slotId": 0},
    ]
    ref = resolve_completed_job_reference(
        task["id"], "20PTEST", read_task, read_profile, current_mapping=selected
    )
    assert ref["declared"]["mappingSource"] == "explicit_current_selection" and ref[
        "declared"
    ]["physicalNozzleIndices"] == [0, 1]
    assert ref["payload"]["amsMapping"] == [2, 128] and [
        d["nozzleId"] for d in ref["payload"]["amsDetailMapping"]
    ] == [0, 1]
    assert (
        revalidate_completed_job_reference(
            ref, read_task, read_profile, current_mapping=selected
        )
        == ref
    )
    task["amsDetailMapping"][0]["nozzleId"] = 1
    with pytest.raises(OriginalFileRequired):
        revalidate_completed_job_reference(
            ref, read_task, read_profile, current_mapping=selected
        )


@pytest.mark.parametrize(
    "selection",
    [
        [{"filamentId": 1, "ams": 1, "amsId": 0, "slotId": 1}],
        [
            {"filamentId": 1, "ams": 1, "amsId": 0, "slotId": 1},
            {"filamentId": 1, "ams": 2, "amsId": 0, "slotId": 2},
        ],
        [
            {"filamentId": 1, "ams": 1, "amsId": 0, "slotId": 2},
            {"filamentId": 2, "ams": 128, "amsId": 128, "slotId": 0},
        ],
        [
            {"filamentId": 1, "ams": 1, "amsId": 0, "slotId": 1, "nozzle": 1},
            {"filamentId": 2, "ams": 128, "amsId": 128, "slotId": 0},
        ],
    ],
)
def test_invalid_current_selection_rejected(selection):
    task, _, _, read_task, read_profile = fixture()
    with pytest.raises(OriginalFileRequired):
        resolve_completed_job_reference(
            task["id"], "20PTEST", read_task, read_profile, current_mapping=selection
        )


def test_historical_flat_structured_conflict_needs_selection_even_when_detail_agrees():
    task, _, _, read_task, read_profile = fixture()
    task["amsMapping2"][0]["slotId"] = 2
    task["amsDetailMapping"][0]["slotId"] = 2
    with pytest.raises(ValueError, match="requires_current_mapping"):
        resolve_completed_job_reference(task["id"], "20PTEST", read_task, read_profile)
    selection = [
        {"filamentId": 1, "ams": 2, "amsId": 0, "slotId": 2},
        {"filamentId": 2, "ams": 128, "amsId": 128, "slotId": 0},
    ]
    ref = resolve_completed_job_reference(
        task["id"], "20PTEST", read_task, read_profile, current_mapping=selection
    )
    assert ref["declared"]["physicalNozzleIndices"] == [0, 1] and ref["payload"][
        "amsMapping"
    ] == [2, 128]


def test_historical_duplicate_physical_target_needs_selection():
    task, _, _, read_task, read_profile = fixture()
    task["amsMapping"][1] = 0
    task["amsMapping2"][1] = {"amsId": 0, "slotId": 0}
    with pytest.raises(ValueError, match="requires_current_mapping"):
        resolve_completed_job_reference(task["id"], "20PTEST", read_task, read_profile)
