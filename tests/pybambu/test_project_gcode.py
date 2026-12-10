"""Offline executable checks; unsupported vendor commands fail closed."""

from dataclasses import FrozenInstanceError

import pytest
from pybambu.project_gcode import ProjectGcodeError, validate_project_gcode

BASE = dict(
    model="X2D", materials=("PLA",), filament_nozzles=(1,), nozzle_diameters=(0.4, 0.4)
)


def check(text, **overrides):
    return validate_project_gcode(text.encode(), **(BASE | overrides))


def test_valid_motion_temperatures_and_relative_state():
    result = check(
        "G28\nM104 S220 N1\nM140 S55\nM141 S40\nG90\nG1 X10 Y10 Z1 F1200\nG91\nG1 X2 Y-1\nG90\nG92 E0\nM83\nG1 E5\n"
    )
    assert (
        result.max_nozzle_temperature,
        result.max_bed_temperature,
        result.max_chamber_temperature,
    ) == (220, 55, 40)
    with pytest.raises(FrozenInstanceError):
        result.command_count = 0


@pytest.mark.parametrize(
    "line",
    [
        "M104 S261",
        "M109 S300 T0",
        "M140 S71",
        "M190 S121",
        "M141 S46",
        "M191 S80",
        "M104 S220 N2",
        "M104 S220 T1 N0",
        "M104 S220 S30",
        "M109 S220 H300",
        "M104 M S200 T1 N0",
    ],
)
def test_heaters_and_nozzle_selectors_are_bounded(line):
    with pytest.raises(ProjectGcodeError):
        check(line)


def test_exact_bare_layer_marker_is_checked():
    assert check("M104 M S220 T1").max_nozzle_temperature == 220
    with pytest.raises(ProjectGcodeError):
        check("M104 M S261")


@pytest.mark.parametrize(
    "line",
    [
        "G28\nG1 X257",
        "G28\nG91\nG1 X-1",
        "G28\nG92 X0",
        "G91\nG1 X1",
        "G28\nG1 E101",
        "M3 S1",
        "M98 P1",
        "M620.10 A0 T300 P220",
        "M993 A0 B0 C0",
        "G1 Xnan",
        "G28\nG1 X1 G1 X2",
    ],
)
def test_unsafe_and_unknown_executable_forms_fail(line):
    with pytest.raises(ProjectGcodeError):
        check(line)


def test_arc_extrema_are_checked_not_only_endpoints():
    assert check("G28\nG1 X10 Y10\nG3 X20 Y10 I5 J0").command_count == 3
    with pytest.raises(ProjectGcodeError):
        check("G28\nG1 X1 Y1\nG3 X1 Y1 I-5 J0")


def test_unknown_model_material_or_nozzle_mapping_fails():
    for override in (
        {"model": "H3C"},
        {"materials": ("UNKNOWN",)},
        {"filament_nozzles": (2,)},
        {"filament_nozzles": ()},
    ):
        with pytest.raises(ProjectGcodeError):
            check("M104 S0", **override)


def test_generic_known_model_and_material_policy_is_independent():
    assert (
        check(
            "G28\nM104 S250\nM140 S80",
            model="P1S",
            materials=("PETG",),
            filament_nozzles=(0,),
            nozzle_diameters=(0.4,),
        ).max_nozzle_temperature
        == 250
    )
    with pytest.raises(ProjectGcodeError):
        check(
            "M104 S301",
            model="P1S",
            materials=("PETG",),
            filament_nozzles=(0,),
            nozzle_diameters=(0.4,),
        )


@pytest.mark.parametrize(
    "line",
    [
        "M620.10 A0 F500 H0.4 T261 P220 S1",
        "M620.10 A0 T220 P261",
        "M620.17 T0 S261 L0",
        "G383 O0 M1 T261",
        "G150 T261",
        "M620.22 I1 P1",
        "M620.17 T3 S220 L0",
    ],
)
def test_vendor_thermal_targets_and_mappings_remain_bounded(line):
    with pytest.raises(ProjectGcodeError):
        check(line)


def test_vendor_thermal_shapes_and_bare_all_nozzle_flag():
    result = check(
        "M109 S140 A\nG150 T220\nG383 O1 T220 L0\nM620.10 A1 F548 H0.4 T240 P220 S1\nM620.17 T0 S220 L0\nM620.22 I0 P1"
    )
    assert result.max_nozzle_temperature == 240


def phase(start="", body="G28\nM83\nG1 X1 Y1 Z1 E1", end=""):
    return (
        "; EXECUTABLE_BLOCK_START\n" + start + "\n; MACHINE_START_GCODE_END\n"
        "; CHANGE_LAYER\n"
        + body
        + "\n; MACHINE_END_GCODE_START\n"
        + end
        + "\n; EXECUTABLE_BLOCK_END\n"
    )


def test_stock_literal_requires_the_unique_correct_x2d_phase():
    assert check(phase(start="M993 A0 B0 C0")).command_count == 4
    for code in (
        "M993 A0 B0 C0",
        phase(start="M993 A0 B0 C1"),
        phase(start="; EXECUTABLE_BLOCK_START"),
        phase(body="G28\nM83\nG1 X1 Y1 Z1 E1\nM993 A0 B0 C0"),
    ):
        with pytest.raises(ProjectGcodeError):
            check(code)


def test_stock_endstop_avoidance_invalidates_z_until_homed():
    with pytest.raises(ProjectGcodeError, match="origin"):
        check(phase(start="G28\nG91\nG380 S2 Z22 F1200\nG380 S2 Z-12 F1200\nG1 Z1"))
    with pytest.raises(ProjectGcodeError):
        check(phase(start="G380 S2 Z23 F1200"))


def test_phase_order_requires_unconditional_print_before_ending():
    malformed = [
        phase(start="G28\nM83\nG1 X1 Y1 Z1 E1"),
        phase(body="G28\nM83\nG1 X1 Y1 Z1 E1", end="G1 X2 E1"),
        phase(body="G28\nM83\nM622 J1\nG1 X1 Y1 Z1 E1\nM623"),
        phase(body="G28\nM83\nG1 X1 Y1 Z1 E1").replace(
            "; CHANGE_LAYER", "; MACHINE_END_GCODE_START\n; CHANGE_LAYER", 1
        ),
        phase(body="G28\nM83\nG1 X1 Y1 Z1 E1").replace(
            "; CHANGE_LAYER", "; CHANGE_LAYER\n; MACHINE_START_GCODE_END", 1
        ),
        phase(body="G28\nM83\nG1 X1 Y1 Z1 E1").replace(
            "; CHANGE_LAYER", "G28\nM83\nG1 X1 Y1 Z1 E1\n; CHANGE_LAYER", 1
        ),
    ]
    for code in malformed:
        with pytest.raises(ProjectGcodeError):
            check(code)


def test_conditionally_skipped_state_never_proves_home_position_or_tool():
    for code in (
        "M622 J1\nG28\nM623\nG91\nG1 X1",
        "G28\nM622 J1\nG1 X10\nM623\nG91\nG1 X1",
        "G28\nM622 J1\nG1 X10\nM623\nG3 X20 Y0 I5 J0",
        "G28\nM622 J1\nT0\nM623\nM83\nG1 X1 Y1 Z1 E1",
        "G28\nM622 J1\nG91\nM623\nG1 X1",
    ):
        kwargs = (
            {"materials": ("PLA", "PLA"), "filament_nozzles": (0, 1)}
            if "T0" in code
            else {}
        )
        with pytest.raises(ProjectGcodeError):
            check(code, **kwargs)
    assert (
        check("M622 J1\nG28\nM623\nG90\nG1 X1 Y1 Z1\nM83\nG1 X2 E1").command_count == 7
    )


@pytest.mark.parametrize("initial,conditional", [("G90", "G91"), ("G91", "G90")])
def test_endstop_avoidance_requires_definitely_relative_mode(initial, conditional):
    startup = f"{initial}\nM622 J1\n{conditional}\nM623\nG380 S2 Z22 F1200\nG380 S2 Z-12 F1200"
    with pytest.raises(ProjectGcodeError, match="End-stop avoidance"):
        check(phase(start=startup))


def test_vendor_setup_rejects_oversized_feed_and_unmapped_filament():
    with pytest.raises(ProjectGcodeError):
        check("M620.10 A0 F99999 H0.4 T220 P220 S1")
    with pytest.raises(ProjectGcodeError):
        check("M620 S1A H-1 B")


def test_conditional_blocks_are_balanced_and_all_branches_checked():
    assert check("M622 J1\nM104 S220\nM623").max_nozzle_temperature == 220
    for code in ("M622 J1\nM104 S261\nM623", "M623", "M622 J1\nM104 S220"):
        with pytest.raises(ProjectGcodeError):
            check(code)


def test_p1_full_circle_checks_extrema_and_unknown_material_blocks_deposition():
    assert check("G28\nG1 X10 Y10 Z1\nG3 Z1 I2 J0 P1").command_count == 3
    with pytest.raises(ProjectGcodeError):
        check("G28\nG1 X1 Y1 Z1\nG3 I-2 J0 P1")
    with pytest.raises(ProjectGcodeError):
        check("G28\nT65535\nG1 X1 Y1 Z1 E1")
