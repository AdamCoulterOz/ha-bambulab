# SPDX-License-Identifier: MIT
"""Fail-closed executable G-code validation for a checked project plate.

This intentionally supports a small proven command subset; additional vendor
commands require independently reviewed semantics, not a permissive fallback.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass


class ProjectGcodeError(ValueError):
    """The selected plate has an unsupported or unsafe executable command."""


@dataclass(frozen=True)
class ProjectGcodeReport:
    max_nozzle_temperature: float
    max_bed_temperature: float
    max_chamber_temperature: float
    filament_positions: tuple[int, ...]
    command_count: int
    model: str
    bounds: tuple[float, float, float]


# Hardware limits are independent of editable slicer profiles. Dimensions
# conservatively describe printable volume, not service/parking coordinates.
# Vendor references and derived policy are recorded by the upstream integration:
# https://github.com/DMontgomery40/bambu-printer-mcp/blob/main/src/safety/limits.ts
_MODEL_BOUNDS = {
    "P1P": (256.0, 256.0, 256.0),
    "P1S": (256.0, 256.0, 256.0),
    "P2S": (256.0, 256.0, 256.0),
    "A1": (256.0, 256.0, 256.0),
    "A1MINI": (180.0, 180.0, 180.0),
    "X1": (256.0, 256.0, 256.0),
    "X1C": (256.0, 256.0, 256.0),
    "X1E": (256.0, 256.0, 256.0),
    "H2D": (350.0, 320.0, 325.0),
    "H2DPRO": (350.0, 320.0, 325.0),
    "H2C": (330.0, 320.0, 325.0),
    "H2S": (340.0, 320.0, 340.0),
    "X2D": (256.0, 256.0, 260.0),
}
_HARDWARE_TEMPERATURES = {
    "P1P": (300.0, 100.0, 0.0),
    "P1S": (300.0, 100.0, 0.0),
    "P2S": (300.0, 110.0, 0.0),
    "A1": (300.0, 100.0, 0.0),
    "A1MINI": (300.0, 80.0, 0.0),
    "X1": (300.0, 110.0, 0.0),
    "X1C": (300.0, 110.0, 0.0),
    "X1E": (320.0, 110.0, 60.0),
    "H2D": (350.0, 120.0, 65.0),
    "H2DPRO": (350.0, 120.0, 65.0),
    "H2C": (350.0, 120.0, 65.0),
    "H2S": (350.0, 120.0, 65.0),
    "X2D": (300.0, 120.0, 65.0),
}
_DUAL_NOZZLE = {"H2D", "H2DPRO", "H2C", "X2D"}
# Conservative independent material-policy ceilings, not recommended settings.
_MATERIAL_LIMITS = {
    "PLA": (260.0, 70.0, 45.0),
    "PETG": (300.0, 90.0, 45.0),
    "ABS": (300.0, 110.0, 60.0),
    "ASA": (300.0, 110.0, 60.0),
    "TPU": (290.0, 60.0, 40.0),
    "PVA": (290.0, 60.0, 40.0),
    "BVOH": (290.0, 60.0, 40.0),
    "HIPS": (300.0, 110.0, 60.0),
    "PP": (300.0, 110.0, 60.0),
    "POM": (250.0, 110.0, 60.0),
    "PET": (350.0, 110.0, 60.0),
    "PA": (350.0, 110.0, 60.0),
    "PC": (350.0, 110.0, 60.0),
    "PPA": (350.0, 110.0, 60.0),
    "PPS": (350.0, 110.0, 60.0),
    "SUPPORT-PLA": (290.0, 70.0, 45.0),
    "SUPPORT-PA": (350.0, 110.0, 60.0),
}
# Exact no-heater X2D literals from the installed official Bambu Studio 2.9.1
# machine-start, machine-end, filament-change and time-lapse templates. These
# are bounded protocol facts; variable/unknown forms are validated separately.
_X2D_START_LITERALS = frozenset(
    {
        "G150.1",
        "G150.1 F8000",
        "G150.2",
        "G150.3",
        "G383.4",
        "M17",
        "M17 D",
        "M18 E",
        "M1006 A53 B9 L50 C53 D9 M50 E53 F9 N50",
        "M1006 A56 B9 L50 C56 D9 M50 E56 F9 N50",
        "M1006 A61 B18 L50 C61 D18 M50 E61 F18 N50",
        "M1006 A61 B9 L50 C61 D9 M50 E61 F9 N50",
        "M1006 S1",
        "M1006 W",
        "M1012.1 T1100",
        "M1012.5 N1 R1",
        "M1015.3 S0",
        "M1028 S0",
        "M1028 S1",
        "M1040 E0 B1",
        "M562 P1 E0 B1",
        "M562 P1 E1 B1",
        "M562 P2 E0 B1",
        "M562 P2 E1 B1",
        "M622 J0",
        "M622 J1",
        "M622 J2",
        "M622.1 S0",
        "M623",
        "M628 S0",
        "M629",
        "M630 S0 P1",
        "M73.2 R1.0",
        "M960 S1 P0",
        "M960 S2 P0",
        "M960 S5 P1",
        "M970.2 Q0 W73 K1 Z0.01",
        "M970.3 Q0 A7 K0 O1",
        "M970.3 Q1 A5 K0 L0 T15 O3 F1 U2",
        "M970.3 Q1 A5 K0 O1",
        "M9714 A0",
        "M972 S19 P0",
        "M972 S24 P0",
        "M972 S26 P0 C0",
        "M972 S31 P0",
        "M972 S34 P0",
        "M974 S2 P0",
        "M975 S1",
        "M982.2 S1",
        "M983.1 M1",
        "M983.4 S0",
        "M993 A0 B0 C0",
        "M500 D1",
        "M211 X0 Y0 Z0",
    }
)
_X2D_END_LITERALS = frozenset(
    {
        "M201.2 K1.0",
        "G150.1 F8000",
        "G150.3",
        "M211 Z1",
        "M17",
        "M17 R",
        "M17 S",
        "M17 Z0.4",
        "M18",
        "M1003 S0",
        "M1006 A0 B15 L0 C0 D15 M0 E0 F15 N0",
        "M1006 A48 B10 L50 C48 D10 M50 E48 F10 N50",
        "M1006 A53 B10 L50 C53 D10 M50 E53 F10 N50",
        "M1006 A57 B10 L50 C57 D10 M50 E57 F10 N50",
        "M1006 A60 B10 L50 C60 D10 M50 E60 F10 N50",
        "M1006 S1",
        "M1006 W",
        "M1015.3 S0",
        "M1015.4 S0 K0",
        "M622 J1",
        "M622 J2",
        "M622.1 S0",
        "M623",
        "M73.2 R1.0",
    }
)
_X2D_RUNTIME_LITERALS = frozenset(
    {
        "M1004 S5 P1",
        "M1015.3 S0",
        "M622 J1",
        "M622.1 S0",
        "M622.1 S1",
        "M623",
        "M628 S0",
        "M629",
        "M971 S11 C10 O0 T0",
    }
)
_WORD = re.compile(r"([A-Za-z])([+-]?(?:\d+(?:\.\d*)?|\.\d+))")
_COMMAND = re.compile(r"^([GMT]\d+(?:\.\d+)?)(?:\s+|$)", re.IGNORECASE)


def _fail(reason: str) -> None:
    raise ProjectGcodeError(reason)


def _words(text: str) -> dict[str, float]:
    values: dict[str, float] = {}
    offset = 0
    while offset < len(text):
        if text[offset].isspace():
            offset += 1
            continue
        match = _WORD.match(text, offset)
        if not match:
            _fail("Malformed or unsupported command argument.")
        key = match.group(1).upper()
        value = float(match.group(2))
        if key in values or not math.isfinite(value):
            _fail("Ambiguous command argument.")
        values[key] = value
        offset = match.end()
    return values


def _keys(words: dict[str, float], allowed: str) -> None:
    if any(k not in allowed for k in words):
        _fail("Unsupported command argument.")


def _bounded(value: float, high: float) -> None:
    if not 0 <= value <= high:
        _fail("Motion leaves the verified printable envelope.")


def _arc(
    start: tuple[float, float],
    end: tuple[float, float],
    offset: tuple[float, float],
    clockwise: bool,
    bounds: tuple[float, float, float],
) -> None:
    cx, cy = start[0] + offset[0], start[1] + offset[1]
    radius = math.hypot(*offset)
    if radius <= 0 or abs(math.hypot(end[0] - cx, end[1] - cy) - radius) > 0.05:
        _fail("Arc geometry is ambiguous.")
    start_angle = math.atan2(start[1] - cy, start[0] - cx)
    end_angle = math.atan2(end[1] - cy, end[0] - cx)
    tau = 2 * math.pi
    sweep = (
        (start_angle - end_angle) if clockwise else (end_angle - start_angle)
    ) % tau
    if abs(start[0] - end[0]) < 1e-9 and abs(start[1] - end[1]) < 1e-9:
        sweep = tau
    for angle in (0, math.pi / 2, math.pi, 3 * math.pi / 2):
        delta = ((start_angle - angle) if clockwise else (angle - start_angle)) % tau
        if delta <= sweep + 1e-9:
            _bounded(cx + radius * math.cos(angle), bounds[0])
            _bounded(cy + radius * math.sin(angle), bounds[1])


def validate_project_gcode(
    gcode: bytes,
    *,
    model: str,
    materials: tuple[str, ...],
    filament_nozzles: tuple[int, ...],
    nozzle_diameters: tuple[float, ...],
) -> ProjectGcodeReport:
    if not isinstance(gcode, bytes) or not 0 < len(gcode) <= 128 * 1024 * 1024:
        _fail("G-code is empty or exceeds its size limit.")
    normalized = re.sub(r"[^A-Z0-9]", "", str(model).upper()).removeprefix("BAMBULAB")
    if normalized == "X1CARBON":
        normalized = "X1C"
    if normalized not in _MODEL_BOUNDS:
        _fail("Printer model is not supported by executable validation.")
    if not isinstance(materials, tuple) or not materials or len(materials) > 64:
        _fail("Material declarations are incomplete.")
    if any(type(x) is not str or x.upper() not in _MATERIAL_LIMITS for x in materials):
        _fail("Material is not supported by executable validation.")
    nozzle_count = 2 if normalized in _DUAL_NOZZLE else 1
    if (
        not isinstance(nozzle_diameters, tuple)
        or len(nozzle_diameters) != nozzle_count
        or any(
            type(x) not in (int, float) or not math.isfinite(x) or not 0.1 <= x <= 2
            for x in nozzle_diameters
        )
        or not isinstance(filament_nozzles, tuple)
        or len(filament_nozzles) != len(materials)
        or any(
            type(x) is not int or not 0 <= x < nozzle_count for x in filament_nozzles
        )
    ):
        _fail("Physical nozzle mapping is incomplete or ambiguous.")
    limits = tuple(
        min(
            _HARDWARE_TEMPERATURES[normalized][i],
            *(_MATERIAL_LIMITS[x.upper()][i] for x in materials),
        )
        for i in range(3)
    )
    try:
        text = gcode.decode("utf-8")
    except UnicodeError as exc:
        raise ProjectGcodeError("G-code is not valid UTF-8.") from exc
    if "\x00" in text:
        _fail("G-code contains invalid data.")
    bounds = _MODEL_BOUNDS[normalized]
    position: dict[str, float | None] = {"X": None, "Y": None, "Z": None}
    absolute = True
    extruder_absolute = True
    extruder_position = 0.0
    z_offset = 0.0
    active: int | None = 0 if len(materials) == 1 else None
    maxima = [0.0, 0.0, 0.0]
    count = 0
    startup = False
    ending = False
    avoidance_pending = False
    stock_home_x_seen = False
    conditional_stack = []
    lines = text.splitlines()
    patterns = (
        "EXECUTABLE_BLOCK_START",
        "MACHINE_START_GCODE_END",
        "MACHINE_END_GCODE_START",
        "EXECUTABLE_BLOCK_END",
    )
    markers = {
        name: [
            index
            for index, raw in enumerate(lines)
            if re.fullmatch(r"\s*;\s*" + name + r"\s*", raw)
        ]
        for name in patterns
    }
    phase_marked = any(markers.values())
    if phase_marked:
        if any(len(markers[name]) != 1 for name in patterns):
            _fail("G-code phase markers are incomplete or duplicated.")
        marker_indices = [markers[name][0] for name in patterns]
        layer_indices = [
            index
            for index, raw in enumerate(lines)
            if re.fullmatch(r"\s*;\s*(?:CHANGE_LAYER|LAYER_CHANGE)\s*", raw)
        ]
        if not (
            marker_indices == sorted(marker_indices)
            and len(set(marker_indices)) == 4
            and layer_indices
            and marker_indices[1] < layer_indices[0] < marker_indices[2]
            and all(
                marker_indices[1] < index < marker_indices[2] for index in layer_indices
            )
        ):
            _fail("G-code phase markers are out of order.")
    printed = False
    for line_index, raw in enumerate(lines):
        if phase_marked and line_index in marker_indices:
            if conditional_stack or avoidance_pending:
                _fail("G-code phase changes inside a firmware conditional.")
            if line_index == marker_indices[0]:
                startup = True
            elif line_index == marker_indices[1]:
                startup = False
            elif line_index == marker_indices[2]:
                if not printed:
                    _fail("End phase starts before print deposition.")
                ending = True
            else:
                ending = False
        line = raw.split(";", 1)[0].strip()
        if not line:
            continue
        if phase_marked and not marker_indices[0] < line_index < marker_indices[3]:
            _fail("Executable command is outside the verified print block.")
        if len(line) > 4096:
            _fail("G-code line exceeds its size limit.")
        count += 1
        literal = re.sub(r"\s+", " ", line)
        if avoidance_pending and literal != "G380 S2 Z-12 F1200":
            _fail("End-stop avoidance sequence is incomplete.")
        if literal in ("M622 J0", "M622 J1", "M622 J2"):
            if normalized != "X2D" or len(conditional_stack) >= 16 or avoidance_pending:
                _fail("Unsupported firmware conditional.")
            conditional_stack.append(
                (
                    position.copy(),
                    absolute,
                    extruder_absolute,
                    extruder_position,
                    z_offset,
                    active,
                    stock_home_x_seen,
                    printed,
                )
            )
            continue
        if literal == "M623":
            if normalized != "X2D" or not conditional_stack or avoidance_pending:
                _fail("Unbalanced firmware conditional.")
            (
                old_position,
                old_absolute,
                old_extruder_absolute,
                old_extruder_position,
                old_z_offset,
                old_active,
                old_home,
                old_printed,
            ) = conditional_stack.pop()
            position = {
                axis: position[axis] if position[axis] == old_position[axis] else None
                for axis in "XYZ"
            }
            absolute = absolute if absolute == old_absolute else None
            extruder_absolute = (
                extruder_absolute
                if extruder_absolute == old_extruder_absolute
                else None
            )
            extruder_position = (
                extruder_position
                if extruder_position == old_extruder_position
                else None
            )
            z_offset = z_offset if z_offset == old_z_offset else None
            active = active if active == old_active else None
            stock_home_x_seen = stock_home_x_seen and old_home
            printed = printed and old_printed
            continue
        if (
            normalized == "X2D"
            and startup
            and literal in ("G28 X T300 R", "G28 Z P0 T400", "G28 R")
        ):
            # Only mark the explicitly homed axis as known; R has no proven
            # physical-axis meaning at this boundary.
            if literal.startswith("G28 X "):
                position["X"] = 0.0
                stock_home_x_seen = True
            if literal.startswith("G28 Z "):
                position["Z"] = 0.0
            continue
        if (
            normalized == "X2D"
            and startup
            and absolute
            and stock_home_x_seen
            and literal == "G1 Y128 F30000"
        ):
            # Exact manufacturer startup transition: the specified endpoint is
            # bounded, but the previous Y position is not inferred as homed.
            position["Y"] = 128.0
            continue
        if (
            normalized == "X2D"
            and startup
            and literal in ("G380 S2 Z22 F1200", "G380 S2 Z-12 F1200")
        ):
            # Exact manufacturer startup end-stop avoidance; its endpoint is
            # not a printable coordinate, so no later Z motion can use it as
            # an established origin until a supported homing command occurs.
            if (
                absolute is not False
                or (literal == "G380 S2 Z-12 F1200") != avoidance_pending
            ):
                _fail("End-stop avoidance sequence is unsupported.")
            avoidance_pending = literal == "G380 S2 Z22 F1200"
            position["Z"] = None
            continue
        if normalized == "X2D" and (
            literal in _X2D_RUNTIME_LITERALS
            or (startup and literal in _X2D_START_LITERALS)
            or (ending and literal in _X2D_END_LITERALS)
        ):
            continue
        match = _COMMAND.match(line)
        if not match:
            _fail("Unsupported executable command.")
        command = match.group(1).upper()
        arguments = line[match.end() :].strip()
        if command == "G29":
            if normalized != "X2D" or not startup or not arguments.endswith(" R"):
                _fail("Unsupported bed probing command.")
            probe = _words(arguments[:-2])
            if (
                set(probe) != {"A", "X", "Y", "I", "J"}
                or probe["A"] not in (1, 2)
                or probe["I"] <= 0
                or probe["J"] <= 0
            ):
                _fail("Unsupported bed probing arguments.")
            for value, limit in (
                (probe["X"], bounds[0]),
                (probe["Y"], bounds[1]),
                (probe["X"] + probe["I"], bounds[0]),
                (probe["Y"] + probe["J"], bounds[1]),
            ):
                _bounded(value, limit)
            # Firmware probing moves the tool; don't infer its final position.
            position = {"X": None, "Y": None, "Z": None}
            continue
        if command in ("M620", "M621"):
            if normalized != "X2D":
                _fail("Unsupported model-specific filament command.")
            flags = re.findall(r"[AMB](?=\s|$)", arguments)
            if len(flags) != len(set(flags)):
                _fail("Ambiguous filament command flags.")
            numeric = re.sub(r"[AMB](?=\s|$)", "", arguments)
            values = _words(numeric)
            _keys(values, "SHD")
            if ("M" in flags and (command != "M620" or len(flags) != 1 or values)) or (
                "A" in flags and "S" not in values
            ):
                _fail("Unsupported filament command flags.")
            if "S" in values and (
                not values["S"].is_integer()
                or (
                    values["S"] not in (254, 255, 65279, 65535)
                    and not 0 <= values["S"] < len(materials)
                )
            ):
                _fail("Undeclared filament position.")
            if any(values.get(key, -1) != -1 for key in ("H", "D")):
                _fail("Unsupported filament command selector.")
            continue
        if command == "M1002":
            if not (
                re.fullmatch(r"gcode_claim_action\s*:\s*\d{1,3}", arguments)
                or re.fullmatch(r"set_gcode_claim_speed_level\s*:\s*[0-9]", arguments)
                or re.fullmatch(
                    r"judge_flag\s+(?:auto_cali_toolhead_offset_flag|timelapse_record_flag|print_finish_air_filt_flag|extrude_cali_flag|g29_before_print_flag)",
                    arguments,
                )
                or (
                    arguments.startswith("set_filament_type:")
                    and arguments.partition(":")[2].strip() in (*materials, "UNKNOWN")
                )
            ):
                _fail("Unsupported executable command.")
            continue
        if command in ("M104", "M109") and re.search(
            r"(?:^|\s)[AM](?=\s|$)", arguments
        ):
            tokens = arguments.split()
            bare = [token for token in tokens if token in ("A", "M")]
            if len(bare) != 1 or (
                bare[0] == "M"
                and (
                    command != "M104" or any(token[0] not in "MST" for token in tokens)
                )
            ):
                _fail("Unsupported heater command arguments.")
            arguments = " ".join(token for token in tokens if token not in ("A", "M"))
        words = _words(arguments)
        if command in ("G90", "G91", "G17", "G21", "M82", "M83"):
            _keys(words, "")
            if command in ("G90", "G91"):
                absolute = command == "G90"
            if command in ("M82", "M83"):
                extruder_absolute = command == "M82"
        elif command == "G28":
            _keys(words, "")
            position = {"X": 0.0, "Y": 0.0, "Z": 0.0}
        elif command == "G29.99":
            if normalized != "X2D" or not startup or words:
                _fail("Unsupported probing completion command.")
            position = {"X": None, "Y": None, "Z": None}
        elif command == "G29.1":
            if set(words) != {"Z"} or not -0.05 <= words["Z"] <= 0.05:
                _fail("Bed offset is outside supported bounds.")
            z_offset = words["Z"]
            if position["Z"] is not None:
                _bounded(position["Z"] + z_offset, bounds[2])
        elif command == "G29.2":
            if set(words) != {"S"} or words["S"] not in (0, 1):
                _fail("Bed-leveling mode is unsupported.")
        elif command == "G92":
            _keys(words, "E")
            if not words:
                _fail("Coordinate reset is ambiguous.")
            extruder_position = words["E"]
        elif command in ("G0", "G1", "G2", "G3"):
            _keys(words, "XYZEFIJP" if command in ("G2", "G3") else "XYZEF")
            if "F" in words and not 0 < words["F"] <= 60000:
                _fail("Motion feed rate is outside the supported range.")
            movement = 0.0
            if "E" in words:
                if extruder_absolute is None or (
                    extruder_absolute and extruder_position is None
                ):
                    _fail("Extrusion mode or position is ambiguous.")
                movement = (
                    words["E"] - extruder_position if extruder_absolute else words["E"]
                )
                if abs(movement) > 100:
                    _fail("Extrusion is outside the supported range.")
                extruder_position = (
                    words["E"]
                    if extruder_absolute
                    else (
                        None
                        if extruder_position is None
                        else extruder_position + words["E"]
                    )
                )
            previous = position.copy()
            for axis, limit in zip("XYZ", bounds, strict=True):
                if axis in words:
                    if absolute is None:
                        _fail("Motion mode is ambiguous after a conditional.")
                    if position[axis] is None and not absolute:
                        _fail("Relative motion has no verified origin.")
                    position[axis] = (
                        words[axis] if absolute else position[axis] + words[axis]
                    )  # type: ignore[operator]
                    _bounded(position[axis], limit)  # type: ignore[arg-type]
                    if axis == "Z":
                        if z_offset is None:
                            _fail("Bed offset is ambiguous after a conditional.")
                        _bounded(position[axis] + z_offset, limit)  # type: ignore[operator]
            if movement > 0 and active is None:
                _fail("Extrusion has no verified material.")
            if movement > 0 and ("X" in words or "Y" in words):
                if any(position[axis] is None for axis in "XYZ"):
                    _fail("Deposition has no verified position.")
                if phase_marked and (
                    startup
                    or ending
                    or line_index < layer_indices[0]
                    or line_index > marker_indices[2]
                ):
                    _fail("Deposition occurs outside the print phase.")
                printed = True
            if command in ("G2", "G3"):
                if (
                    ("P" in words and (words["P"] != 1 or "X" in words or "Y" in words))
                    or not ("I" in words or "J" in words)
                    or any(previous[k] is None or position[k] is None for k in "XY")
                ):
                    _fail("Arc geometry is unsupported or ambiguous.")
                _arc(
                    (previous["X"], previous["Y"]),
                    (position["X"], position["Y"]),  # type: ignore[arg-type]
                    (words.get("I", 0), words.get("J", 0)),
                    command == "G2",
                    bounds,
                )
        elif command in ("M104", "M109", "M140", "M190", "M141", "M191"):
            _keys(words, "SRTN" if command in ("M104", "M109") else "SR")
            if ("S" in words) == ("R" in words):
                _fail("Heater target is missing or ambiguous.")
            for selector in ("T", "N"):
                if selector in words and (
                    not words[selector].is_integer()
                    or not 0 <= words[selector] < nozzle_count
                ):
                    _fail("Nozzle selector is ambiguous.")
            if "T" in words and "N" in words:
                _fail("Nozzle selector is ambiguous.")
            component = (
                0
                if command in ("M104", "M109")
                else 1
                if command in ("M140", "M190")
                else 2
            )
            target = words.get("S", words.get("R"))
            if target is None or target < 0 or target > limits[component]:
                _fail("Heater target exceeds the printer or material limit.")
            maxima[component] = max(maxima[component], target)
        elif command == "M1015.4":
            if normalized != "X2D" or not (
                (
                    set(words) == {"S", "K", "H"}
                    and words["S"] == words["K"] == 1
                    and words["H"] in nozzle_diameters
                )
                or (set(words) == {"S", "K"} and words["S"] == words["K"] == 0)
            ):
                _fail("Unsupported nozzle calibration arguments.")
        elif command == "G130":
            if (
                normalized != "X2D"
                or not startup
                or set(words) != {"O", "X", "Y", "Z", "F", "L", "E", "D"}
                or words["O"] != 0
                or words["X"] != 100
                or words["Y"] != -0.2
                or words["Z"] != 0.6
                or not 0 <= words["F"] <= 20
                or words["L"] != 40
                or words["E"] != 12
                or words["D"] != 4
            ):
                _fail("Unsupported startup purge movement.")
            # This firmware routine moves axes internally without a reported end position.
            position = {"X": None, "Y": None, "Z": None}
        elif command == "M620.6":
            if (
                normalized != "X2D"
                or set(words) != {"I", "H", "W"}
                or words["W"] != 1
                or not words["I"].is_integer()
                or not 0 <= words["I"] < len(materials)
                or words["H"] not in (-1, 0, 1)
            ):
                _fail("Unsupported filament detection arguments.")
        elif command == "M1003":
            # Studio emits these exact power-loss recovery switches per layer.
            if set(words) != {"S"} or words["S"] not in (0, 1):
                _fail("Unsupported recovery arguments.")
        elif command == "M981":
            # Official Studio GCode.cpp emits this exact detector toggle.
            if (
                set(words) != {"S", "P"}
                or words["S"] not in (0, 1)
                or words["P"] != 20000
            ):
                _fail("Unsupported detector arguments.")
        elif command == "M991":
            if (
                normalized != "X2D"
                or set(words) != {"S", "P"}
                or words["S"] != 0
                or not words["P"].is_integer()
                or not -1 <= words["P"] <= 100000
            ):
                _fail("Unsupported layer marker arguments.")
        elif command == "M983.3":
            if (
                normalized != "X2D"
                or set(words) != {"F", "A"}
                or not 0 <= words["F"] <= 100
                or words["A"] not in nozzle_diameters
            ):
                _fail("Unsupported calibration arguments.")
        elif command == "M620.11":
            if normalized != "X2D" or not (
                (
                    set(words) == {"P", "L", "I", "B", "E"}
                    and words["P"] in (0, 1)
                    and words["L"].is_integer()
                    and 0 <= words["L"] < len(materials)
                    and words["I"].is_integer()
                    and 0 <= words["I"] < len(materials)
                    and words["B"] == -1
                    and words["E"] == 0
                )
                or (
                    set(words) == {"K", "I", "B", "R"}
                    and words["K"] == 0
                    and words["I"].is_integer()
                    and 0 <= words["I"] < len(materials)
                    and words["B"] == -1
                    and words["R"] == 0
                )
            ):
                _fail("Unsupported filament setup arguments.")
        elif command in ("G150", "G383", "G383.3", "M620.10", "M620.17", "M620.22"):
            if normalized not in ("X2D", "H2D", "H2DPRO"):
                _fail("Unsupported model-specific command.")
            if command == "G150":
                _keys(words, "T")
                if set(words) != {"T"}:
                    _fail("Unsupported wipe temperature arguments.")
                targets = [words["T"]]
            elif command in ("G383", "G383.3"):
                _keys(words, "OMTL")
                if command == "G383.3" and set(words) != {"T", "L"}:
                    _fail("Unsupported probing arguments.")
                targets = [words["T"]] if "T" in words else []
            elif command == "M620.10":
                _keys(words, "AFHTPS")
                if (
                    words.get("A") not in (0, 1)
                    or not {"T", "P"}.issubset(words)
                    or ("F" in words and not 0 <= words["F"] <= 1000)
                    or ("H" in words and not 0 <= words["H"] <= 2)
                    or ("S" in words and words["S"] not in (0, 1))
                ):
                    _fail("Unsupported filament setup arguments.")
                targets = [words["T"], words["P"]]
            elif command == "M620.17":
                if (
                    set(words) != {"S", "L", "T"}
                    or not words["T"].is_integer()
                    or not 0 <= words["T"] < nozzle_count
                    or not words["L"].is_integer()
                    or not -1 <= words["L"] < len(materials)
                ):
                    _fail("Unsupported physical nozzle setup.")
                targets = [words["S"]]
            else:
                if (
                    normalized != "X2D"
                    or set(words) != {"I", "P"}
                    or words["P"] != 1
                    or not words["I"].is_integer()
                    or not 0 <= words["I"] < len(materials)
                ):
                    _fail("Unsupported filament purge setup.")
                targets = []
            if "L" in words and (
                not words["L"].is_integer() or not -1 <= words["L"] < len(materials)
            ):
                _fail("Undeclared filament position.")
            if any(not 0 <= target <= limits[0] for target in targets):
                _fail("Heater target exceeds the printer or material limit.")
            if targets:
                maxima[0] = max(maxima[0], *targets)
        elif command in ("M201", "M203", "M204", "M205"):
            _keys(words, "XYZEFPRST")
            if not words or any(value < 0 or value > 30000 for value in words.values()):
                _fail("Motion settings are outside supported bounds.")
        elif command == "M145":
            if (
                normalized not in ("X2D", "H2D", "H2DPRO", "H2C", "H2S", "P2S")
                or set(words) != {"P"}
                or words["P"] not in (0, 1)
            ):
                _fail("Airduct mode is unsupported.")
        elif command == "M142":
            _keys(words, "PRS UVO".replace(" ", ""))
            if (
                normalized not in ("X2D", "H2D", "H2DPRO", "H2C", "H2S", "P2S")
                or any(
                    not 0 <= words[key] <= 65 for key in ("R", "S", "O") if key in words
                )
                or any(not 0 <= words[key] <= 1 for key in ("U", "V") if key in words)
                or ("P" in words and words["P"] not in (1, 6))
            ):
                _fail("Chamber fan thresholds are unsupported.")
        elif command in ("M220", "M221"):
            if set(words) != {"S"} or not 0 <= words["S"] <= 100:
                _fail("Speed or extrusion override is outside supported bounds.")
        elif command == "M400":
            _keys(words, "PS")
            if len(words) > 1 or any(
                value < 0 or value > 600000 for value in words.values()
            ):
                _fail("Wait command is outside supported bounds.")
        elif command == "M73":
            _keys(words, "PRL")
            if any(v < 0 or v > 100000 for v in words.values()):
                _fail("Progress command is outside supported bounds.")
        elif command in ("M106", "M107"):
            _keys(words, "PS")
            if ("S" in words and not 0 <= words["S"] <= 255) or (
                "P" in words and words["P"] not in (0, 1, 2, 3, 10)
            ):
                _fail("Fan command is outside supported bounds.")
        elif command.startswith("T") and command[1:].isdigit():
            if words and not (normalized == "X2D" and words == {"H": -1.0}):
                _fail("Unsupported tool selection arguments.")
            selection = int(command[1:])
            if normalized == "X2D" and selection in (65279, 65535):
                active = None
            elif selection >= len(materials):
                _fail("Selected filament is undeclared.")
            else:
                active = selection
        else:
            _fail("Unsupported executable command.")
    if avoidance_pending:
        _fail("End-stop avoidance sequence is incomplete.")
    if conditional_stack:
        _fail("Unbalanced firmware conditional.")
    if not count:
        _fail("G-code contains no executable commands.")
    return ProjectGcodeReport(
        *maxima, tuple(range(len(materials))), count, normalized, bounds
    )
