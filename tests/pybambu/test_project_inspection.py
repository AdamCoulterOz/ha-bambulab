"""Tests for bounded project metadata and fresh preflight validation."""

from __future__ import annotations

import json
import zipfile

import pytest
from pybambu.project_inspection import (
    ProjectInspectionError,
    checked_project_snapshot,
    inspect_project,
    normalize_mapping,
    validate_preflight,
)


def write_project(path, **changes):
    project = {
        "printer_model": "Bambu Lab X2D",
        "nozzle_diameter": ["0.4", "0.4"],
        "physical_extruder_map": ["1", "0"],
        "filament_map": ["1"],
        "filament_type": ["PLA"],
    }
    project.update(changes)
    plate = {"filament_ids": [0], "bed_type": "textured_plate"}
    model = (
        '<config><plate><metadata key="plater_id" value="1"/>'
        '<metadata key="filament_maps" value="1"/>'
        '<metadata key="gcode_file" value="Metadata/plate_1.gcode"/>'
        "</plate></config>"
    )
    sliced = (
        '<config><plate><metadata key="index" value="1"/>'
        '<metadata key="outside" value="false"/>'
        '<filament id="1" type="PLA" tray_info_idx="GFA01"/>'
        "</plate></config>"
    )
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("Metadata/project_settings.config", json.dumps(project))
        archive.writestr("Metadata/plate_1.json", json.dumps(plate))
        archive.writestr("Metadata/model_settings.config", model)
        archive.writestr("Metadata/slice_info.config", sliced)
        archive.writestr("Metadata/plate_1.gcode", "; sliced\nG1 X1 Y1\n")


def good_report():
    return {
        "gcode_state": "FINISH",
        "print_error": 0,
        "hms": [],
        "queue": 0,
        "upload": {"status": "idle"},
        "device": {
            "nozzle": {"info": [{"id": 0, "diameter": 0.4}, {"id": 1, "diameter": 0.4}]}
        },
        "ams": {
            "ams": [
                {
                    "id": "0",
                    "tray": [
                        {
                            "id": "3",
                            "state": 11,
                            "tray_type": "PLA",
                            "tray_info_idx": "GFA01",
                        }
                    ],
                }
            ]
        },
    }


def test_selected_plate_physical_nozzle_and_live_mapping(tmp_path):
    source = tmp_path / "part.3mf"
    write_project(source)
    with checked_project_snapshot(str(source), lambda _: True) as snapshot:
        plan = inspect_project(snapshot, 1, "X2D")
        assert plan.model == "X2D"
        assert plan.size == source.stat().st_size
        assert len(plan.sha256) == 64
        assert plan.filament_nozzles == (1,)
        assert plan.filaments[0].filament_id == "GFA01"
        mapping = normalize_mapping(plan, True, "3")
        assert mapping == (3,)
        validate_preflight(good_report(), plan, mapping)


@pytest.mark.parametrize(
    "changes",
    [
        {"printer_model": "Bambu Lab A1"},
        {"physical_extruder_map": ["1", "1"]},
        {"physical_extruder_map": []},
        {"filament_map": ["3"]},
        {"filament_type": ["PETG"]},
    ],
)
def test_ambiguous_or_conflicting_metadata_fails_closed(tmp_path, changes):
    source = tmp_path / "part.3mf"
    write_project(source, **changes)
    with pytest.raises(ProjectInspectionError):
        inspect_project(source, 1, "X2D")


def test_duplicate_archive_member_and_mismatched_plate_fail(tmp_path):
    source = tmp_path / "part.3mf"
    write_project(source)
    with pytest.warns(UserWarning):
        with zipfile.ZipFile(source, "a") as archive:
            archive.writestr("Metadata/plate_1.gcode", "G1 X2")
    with pytest.raises(ProjectInspectionError):
        inspect_project(source, 1, "X2D")


@pytest.mark.parametrize(
    "alias",
    [
        "metadata/plate_1.gcode",
        "Metadata/./plate_1.gcode",
        "Metadata//plate_1.gcode",
        "Metadata/plate_1.gcode/",
    ],
)
def test_noncanonical_and_case_colliding_paths_are_rejected(tmp_path, alias):
    source = tmp_path / "part.3mf"
    write_project(source)
    with zipfile.ZipFile(source, "a") as archive:
        archive.writestr(alias, "G1 X2")
    with pytest.raises(ProjectInspectionError):
        inspect_project(source, 1, "X2D")


@pytest.mark.parametrize(
    "field,value",
    [
        ("gcode_state", "RUNNING"),
        ("print_error", 1),
        ("hms", [{"code": 1}]),
        ("queue", 1),
        ("queue_sts", 1),
        ("fail_reason", "1"),
        ("upload", {"status": "uploading"}),
    ],
)
def test_busy_error_or_active_transfer_blocks_preflight(tmp_path, field, value):
    source = tmp_path / "part.3mf"
    write_project(source)
    plan = inspect_project(source, 1, "X2D")
    report = good_report()
    report[field] = value
    with pytest.raises(ProjectInspectionError):
        validate_preflight(report, plan, (3,))


def test_wrong_nozzle_and_material_are_rejected(tmp_path):
    source = tmp_path / "part.3mf"
    write_project(source)
    plan = inspect_project(source, 1, "X2D")
    report = good_report()
    report["device"]["nozzle"]["info"][1]["diameter"] = 0.6
    with pytest.raises(ProjectInspectionError):
        validate_preflight(report, plan, (3,))
    report = good_report()
    report["ams"]["ams"][0]["tray"][0]["tray_info_idx"] = "GFA00"
    with pytest.raises(ProjectInspectionError):
        validate_preflight(report, plan, (3,))


def test_path_allowlist_and_explicit_mapping_are_enforced(tmp_path):
    source = tmp_path / "part.3mf"
    write_project(source)
    with pytest.raises(ProjectInspectionError):
        with checked_project_snapshot(str(source), lambda _: False):
            pass
    plan = inspect_project(source, 1, "X2D")
    for mapping in (None, "", "-1", "17", "3,1"):
        with pytest.raises(ProjectInspectionError):
            normalize_mapping(plan, True, mapping)
