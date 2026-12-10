"""Inspect bounded sliced project snapshots before a printer storage transfer.

This parser deliberately accepts only unambiguous slicer metadata. It never
extracts archive paths and does not execute, interpret, or modify G-code.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
MAX_UNCOMPRESSED_BYTES = 128 * 1024 * 1024
MAX_METADATA_BYTES = 1024 * 1024
MAX_ENTRIES = 4096
MAX_FILAMENTS = 64


class ProjectInspectionError(ValueError):
    """A project cannot be safely identified or mapped to the printer."""


@dataclass(frozen=True)
class ProjectFilament:
    index: int
    material: str
    filament_id: str
    nozzle: int


@dataclass(frozen=True)
class ProjectPlan:
    model: str
    plate: int
    sha256: str
    size: int
    nozzle_diameters: tuple[float, ...]
    filament_count: int
    filament_materials: tuple[str, ...]
    filaments: tuple[ProjectFilament, ...]
    filament_nozzles: tuple[int, ...]
    bed_type: str


@contextmanager
def checked_project_snapshot(path: str, is_allowed_path, cancelled=lambda: False):
    """Snapshot an explicitly allowed local file without following path symlinks.

    The original is opened relative to no-follow directory handles. The
    resulting private copy is the sole input to both inspection and transfer.
    """
    if (
        not isinstance(path, str)
        or not path
        or not os.path.isabs(path)
        or "\x00" in path
    ):
        raise ProjectInspectionError("file_path must be an absolute local path")
    if (
        not hasattr(os, "O_NOFOLLOW")
        or not hasattr(os, "O_DIRECTORY")
        or os.open not in os.supports_dir_fd
    ):
        raise ProjectInspectionError("secure local file access is unavailable")
    resolved = os.path.realpath(path)
    if not is_allowed_path(resolved):
        raise ProjectInspectionError("file_path is not allowed by Home Assistant")
    components = Path(resolved).parts
    if len(components) < 2:
        raise ProjectInspectionError("file_path is not a regular file")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    directory_flags = flags | getattr(os, "O_DIRECTORY", 0)
    handles = []
    try:
        directory = os.open(components[0], directory_flags)
        handles.append(directory)
        for component in components[1:-1]:
            directory = os.open(component, directory_flags, dir_fd=directory)
            handles.append(directory)
        source = os.open(
            components[-1], flags | getattr(os, "O_NONBLOCK", 0), dir_fd=directory
        )
        handles.append(source)
        before = os.fstat(source)
        if (
            not stat.S_ISREG(before.st_mode)
            or not 0 < before.st_size <= MAX_ARCHIVE_BYTES
        ):
            raise ProjectInspectionError("file_path is not a bounded regular file")
        with tempfile.TemporaryDirectory(prefix="bambu-project-") as tmp:
            snapshot = Path(tmp) / "project.gcode.3mf"
            output = os.open(snapshot, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            size = 0
            with (
                os.fdopen(output, "wb") as destination,
                os.fdopen(os.dup(source), "rb") as original,
            ):
                while True:
                    if cancelled():
                        raise ProjectInspectionError("request was cancelled")
                    data = original.read(min(1024 * 1024, MAX_ARCHIVE_BYTES + 1 - size))
                    if not data:
                        break
                    size += len(data)
                    if size > MAX_ARCHIVE_BYTES:
                        raise ProjectInspectionError("project file exceeds size limit")
                    destination.write(data)
            after = os.fstat(source)
            if (
                size != before.st_size
                or before.st_dev != after.st_dev
                or before.st_ino != after.st_ino
                or before.st_size != after.st_size
                or before.st_mtime_ns != after.st_mtime_ns
                or before.st_ctime_ns != after.st_ctime_ns
            ):
                raise ProjectInspectionError("project changed while being copied")
            yield snapshot
    except ProjectInspectionError:
        raise
    except OSError as error:
        raise ProjectInspectionError(
            "project file could not be opened safely"
        ) from error
    finally:
        for handle in reversed(handles):
            os.close(handle)


def _model_key(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ProjectInspectionError("printer model is missing")
    normalized = re.sub(r"[^A-Z0-9]", "", value.upper())
    if normalized.startswith("BAMBULAB"):
        normalized = normalized[len("BAMBULAB") :]
    aliases = {"X1CARBON": "X1C", "H2DPRO": "H2DPRO"}
    return aliases.get(normalized, normalized)


def _strict_json(data: bytes, label: str) -> dict:
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ProjectInspectionError(f"{label} has duplicate keys")
            result[key] = value
        return result

    try:
        result = json.loads(
            data.decode("utf-8"),
            object_pairs_hook=unique,
            parse_constant=lambda _: (_ for _ in ()).throw(ValueError()),
        )
    except (ValueError, UnicodeError, RecursionError) as error:
        raise ProjectInspectionError(f"invalid {label}") from error
    if not isinstance(result, dict):
        raise ProjectInspectionError(f"invalid {label}")
    return result


def _strict_xml(data: bytes, label: str) -> ET.Element:
    if b"<!DOCTYPE" in data.upper() or b"<!ENTITY" in data.upper():
        raise ProjectInspectionError(f"unsafe {label}")
    try:
        return ET.fromstring(data)
    except (ET.ParseError, ValueError) as error:
        raise ProjectInspectionError(f"invalid {label}") from error


def _metadata(element: ET.Element) -> dict[str, str]:
    result = {}
    for child in element.findall("metadata"):
        key = child.get("key")
        value = child.get("value")
        if not key or value is None or key in result:
            raise ProjectInspectionError("invalid plate metadata")
        result[key] = value
    return result


def _plate(root: ET.Element, key: str, value: int) -> ET.Element:
    matches = [
        node for node in root.findall("plate") if _metadata(node).get(key) == str(value)
    ]
    if len(matches) != 1:
        raise ProjectInspectionError("selected plate is absent or ambiguous")
    return matches[0]


def _integer(value: object, label: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not re.fullmatch(r"[0-9]+", str(value)):
        raise ProjectInspectionError(f"invalid {label}")
    result = int(value)
    if not minimum <= result <= maximum:
        raise ProjectInspectionError(f"invalid {label}")
    return result


def _diameters(values: object) -> tuple[float, ...]:
    if not isinstance(values, list) or not 1 <= len(values) <= 2:
        raise ProjectInspectionError("nozzle diameters are missing or ambiguous")
    result = []
    for raw in values:
        if isinstance(raw, bool):
            raise ProjectInspectionError("invalid nozzle diameter")
        try:
            number = float(raw)
        except (TypeError, ValueError) as error:
            raise ProjectInspectionError("invalid nozzle diameter") from error
        if not math.isfinite(number) or not 0.1 <= number <= 2:
            raise ProjectInspectionError("invalid nozzle diameter")
        result.append(number)
    return tuple(result)


def inspect_project(
    snapshot_path: str | Path,
    plate: int,
    printer_model: str,
    *,
    validate_gcode: bool = False,
) -> ProjectPlan:
    """Parse one checked 3MF snapshot, refusing incomplete or conflicting mapping.

    ``plate`` is one-based as in Home Assistant and the archive names. Reported
    ``filaments`` use zero-based project positions and physical nozzle indices.
    """
    if type(plate) is not int or not 1 <= plate <= 100:
        raise ProjectInspectionError("invalid plate number")
    path = Path(snapshot_path)
    try:
        before = path.stat()
        if (
            not stat.S_ISREG(before.st_mode)
            or not 0 < before.st_size <= MAX_ARCHIVE_BYTES
        ):
            raise ProjectInspectionError("project file size is invalid")
        with path.open("rb") as snapshot:
            sha256 = hashlib.file_digest(snapshot, "sha256").hexdigest()
        with zipfile.ZipFile(path) as archive:
            infos = archive.infolist()
            if not 0 < len(infos) <= MAX_ENTRIES:
                raise ProjectInspectionError("archive entry count is invalid")
            entries = {}
            folded = {}
            uncompressed = 0
            for info in infos:
                name = info.filename
                canonical = name[:-1] if name.endswith("/") else name
                parts = canonical.split("/")
                if (
                    not name
                    or not canonical
                    or name in entries
                    or canonical.casefold() in folded
                    or "\\" in name
                    or name.startswith("/")
                    or any(part in ("", ".", "..") for part in parts)
                    or re.match(r"^[A-Za-z]:", name)
                    or stat.S_ISLNK(info.external_attr >> 16)
                    or info.flag_bits & 1
                ):
                    raise ProjectInspectionError(
                        "archive has invalid or duplicate paths"
                    )
                entries[name] = info
                folded[canonical.casefold()] = info
                uncompressed += info.file_size
                if uncompressed > MAX_UNCOMPRESSED_BYTES:
                    raise ProjectInspectionError("archive expands beyond limit")
            for name in folded:
                parts = name.split("/")
                for index in range(1, len(parts)):
                    parent = folded.get("/".join(parts[:index]))
                    if parent is not None and not parent.is_dir():
                        raise ProjectInspectionError("archive file shadows a directory")

            def read(name: str, limit: int) -> bytes:
                info = entries.get(name)
                if (
                    info is None
                    or info.is_dir()
                    or info.file_size <= 0
                    or info.file_size > limit
                ):
                    raise ProjectInspectionError(f"project is missing a bounded {name}")
                with archive.open(info) as stream:
                    value = stream.read(limit + 1)
                if len(value) != info.file_size or len(value) > limit:
                    raise ProjectInspectionError(f"invalid archive member {name}")
                return value

            project = _strict_json(
                read("Metadata/project_settings.config", MAX_METADATA_BYTES),
                "project settings",
            )
            plate_json = _strict_json(
                read(f"Metadata/plate_{plate}.json", MAX_METADATA_BYTES),
                "plate settings",
            )
            model_xml = _strict_xml(
                read("Metadata/model_settings.config", MAX_METADATA_BYTES),
                "model settings",
            )
            slice_xml = _strict_xml(
                read("Metadata/slice_info.config", MAX_METADATA_BYTES),
                "slice information",
            )
            gcode = read(f"Metadata/plate_{plate}.gcode", MAX_UNCOMPRESSED_BYTES)
            if b"\x00" in gcode:
                raise ProjectInspectionError("selected G-code is invalid")
        with path.open("rb") as snapshot:
            final_sha256 = hashlib.file_digest(snapshot, "sha256").hexdigest()
        after = path.stat()
        if (
            sha256 != final_sha256
            or before.st_dev != after.st_dev
            or before.st_ino != after.st_ino
            or before.st_size != after.st_size
            or before.st_mtime_ns != after.st_mtime_ns
            or before.st_ctime_ns != after.st_ctime_ns
        ):
            raise ProjectInspectionError("project snapshot changed during inspection")
    except ProjectInspectionError:
        raise
    except (
        OSError,
        EOFError,
        zipfile.BadZipFile,
        RuntimeError,
        NotImplementedError,
    ) as error:
        raise ProjectInspectionError("invalid or unreadable 3MF project") from error

    model = _model_key(project.get("printer_model"))
    if model != _model_key(printer_model):
        raise ProjectInspectionError("project printer model does not match target")
    nozzle_diameters = _diameters(project.get("nozzle_diameter"))
    model_plate = _plate(model_xml, "plater_id", plate)
    model_metadata = _metadata(model_plate)
    if model_metadata.get("gcode_file") != f"Metadata/plate_{plate}.gcode":
        raise ProjectInspectionError("selected plate G-code path does not match")
    selected = _plate(slice_xml, "index", plate)
    slice_metadata = _metadata(selected)
    if slice_metadata.get("outside", "false").lower() != "false":
        raise ProjectInspectionError("selected plate is outside the build area")
    bed_type = plate_json.get("bed_type")
    if not isinstance(bed_type, str) or not bed_type.strip():
        raise ProjectInspectionError("plate type is missing")

    types = project.get("filament_type")
    if not isinstance(types, list) or not 1 <= len(types) <= MAX_FILAMENTS:
        raise ProjectInspectionError("project filament types are missing")
    if any(not isinstance(value, str) or not value.strip() for value in types):
        raise ProjectInspectionError("project filament type is invalid")
    project_map = project.get("filament_map")
    if not isinstance(project_map, list) or len(project_map) != len(types):
        raise ProjectInspectionError("project filament map is missing")
    logical_map = tuple(
        _integer(value, "filament map", 1, len(nozzle_diameters))
        for value in project_map
    )
    physical = project.get("physical_extruder_map")
    if len(nozzle_diameters) == 1 and physical is None:
        physical = [0]
    if not isinstance(physical, list) or len(physical) != len(nozzle_diameters):
        raise ProjectInspectionError("physical nozzle map is missing")
    physical_map = tuple(
        _integer(value, "physical nozzle map", 0, len(nozzle_diameters) - 1)
        for value in physical
    )
    if len(set(physical_map)) != len(physical_map):
        raise ProjectInspectionError("physical nozzle map is ambiguous")
    plate_map = model_metadata.get("filament_maps")
    if not isinstance(plate_map, str):
        raise ProjectInspectionError("selected plate filament map is missing")
    raw_plate_map = [x for x in re.split(r"[\s,;]+", plate_map.strip()) if x]
    if (
        len(raw_plate_map) != len(types)
        or tuple(
            _integer(x, "plate filament map", 1, len(nozzle_diameters))
            for x in raw_plate_map
        )
        != logical_map
    ):
        raise ProjectInspectionError(
            "selected plate filament map disagrees with project"
        )
    raw_ids = plate_json.get("filament_ids")
    if not isinstance(raw_ids, list) or not raw_ids:
        raise ProjectInspectionError("selected plate filament positions are missing")
    used = tuple(
        _integer(value, "plate filament position", 0, len(types) - 1)
        for value in raw_ids
    )
    if len(used) != len(set(used)):
        raise ProjectInspectionError("selected plate filament positions are ambiguous")
    selected_filaments = {}
    for element in selected.findall("filament"):
        index = _integer(element.get("id"), "slice filament id", 1, len(types)) - 1
        if index in selected_filaments:
            raise ProjectInspectionError("slice filament positions are ambiguous")
        material = element.get("type")
        filament_id = element.get("tray_info_idx")
        if not material or not filament_id or material.upper() != types[index].upper():
            raise ProjectInspectionError("slice material conflicts with project")
        physical_nozzle = physical_map[logical_map[index] - 1]
        if element.get("nozzle_diameter") is not None:
            try:
                sliced_nozzle = float(element.get("nozzle_diameter"))
            except (TypeError, ValueError) as error:
                raise ProjectInspectionError(
                    "slice nozzle diameter is invalid"
                ) from error
            if (
                not math.isfinite(sliced_nozzle)
                or abs(sliced_nozzle - nozzle_diameters[physical_nozzle]) > 0.001
            ):
                raise ProjectInspectionError(
                    "slice nozzle diameter conflicts with project"
                )
        selected_filaments[index] = ProjectFilament(
            index=index,
            material=material.upper(),
            filament_id=filament_id,
            nozzle=physical_nozzle,
        )
    if set(selected_filaments) != set(used):
        raise ProjectInspectionError("slice and plate filament positions disagree")
    plan = ProjectPlan(
        model=model,
        plate=plate,
        sha256=sha256,
        size=before.st_size,
        nozzle_diameters=nozzle_diameters,
        filament_count=len(types),
        filament_materials=tuple(value.upper() for value in types),
        filaments=tuple(selected_filaments[index] for index in used),
        filament_nozzles=tuple(physical_map[logical - 1] for logical in logical_map),
        bed_type=bed_type,
    )
    if validate_gcode:
        from .project_gcode import ProjectGcodeError, validate_project_gcode

        try:
            validate_project_gcode(
                gcode,
                model=plan.model,
                materials=plan.filament_materials,
                filament_nozzles=plan.filament_nozzles,
                nozzle_diameters=plan.nozzle_diameters,
            )
        except ProjectGcodeError as error:
            raise ProjectInspectionError(
                "selected plate G-code is unsafe or unsupported"
            ) from error
    return plan


def normalize_mapping(
    plan: ProjectPlan, use_ams: bool, mapping: object
) -> tuple[int, ...]:
    """Return explicit project-position mappings; never infer an AMS tray."""
    if type(use_ams) is not bool:
        raise ProjectInspectionError("use_ams must be true or false")
    selected = {item.index: item for item in plan.filaments}
    dual = len(plan.nozzle_diameters) == 2
    if not use_ams:
        if mapping not in (None, "", []):
            raise ProjectInspectionError("ams_mapping is not used for external spools")
        return tuple(
            (
                -1
                if index not in selected
                else (255 if dual and selected[index].nozzle == 0 else 254)
            )
            for index in range(plan.filament_count)
        )
    if isinstance(mapping, str):
        raw = mapping.split(",")
    elif isinstance(mapping, (list, tuple)):
        raw = list(mapping)
    else:
        raise ProjectInspectionError("AMS printing requires an explicit mapping")
    if len(raw) != plan.filament_count:
        raise ProjectInspectionError(
            "AMS mapping must cover all project filament positions"
        )
    result = []
    for index, value in enumerate(raw):
        if isinstance(value, bool) or not re.fullmatch(r"-?[0-9]+", str(value).strip()):
            raise ProjectInspectionError("invalid AMS mapping")
        tray = int(value)
        if index not in selected:
            if tray != -1:
                raise ProjectInspectionError("unused filament positions must map to -1")
        elif not (0 <= tray <= 15 or 128 <= tray <= 253):
            raise ProjectInspectionError("selected AMS tray is invalid")
        result.append(tray)
    return tuple(result)


def validate_idle_preflight(raw: Mapping) -> None:
    """Require fresh idle, error-free, unqueued printer and transfer state."""
    if not isinstance(raw, Mapping):
        raise ProjectInspectionError("fresh printer report is missing")
    state = raw.get("gcode_state")
    if not isinstance(state, str) or state.upper() not in ("IDLE", "FINISH"):
        raise ProjectInspectionError("printer is not idle")
    if type(raw.get("print_error")) is not int or raw["print_error"] != 0:
        raise ProjectInspectionError("printer reports an error or unknown error state")
    if "fail_reason" in raw:
        reason = raw["fail_reason"]
        if not (
            (type(reason) is int and reason == 0)
            or (type(reason) is str and reason == "0")
        ):
            raise ProjectInspectionError("printer reports a previous failure")
    hms = raw.get("hms")
    if not isinstance(hms, (list, tuple)) or hms:
        raise ProjectInspectionError("printer reports alerts or unknown alert state")
    for key in ("queue", "queue_number", "queue_total", "queue_sts"):
        if key in raw and (type(raw[key]) is not int or raw[key] != 0):
            raise ProjectInspectionError("printer queue is not empty")
    if not any(key in raw for key in ("queue", "queue_number", "queue_total")):
        raise ProjectInspectionError("printer queue state is missing")
    upload = raw.get("upload")
    upload_state = upload.get("status") if isinstance(upload, Mapping) else None
    if not isinstance(upload_state, str) or upload_state.lower() != "idle":
        raise ProjectInspectionError("printer transfer state is not idle")


def validate_preflight(
    raw: Mapping, plan: ProjectPlan, mapping: tuple[int, ...] | None = None
) -> None:
    """Check one fresh, complete printer report against the inspected project."""
    validate_idle_preflight(raw)
    device = raw.get("device")
    nozzle = device.get("nozzle") if isinstance(device, Mapping) else None
    info = nozzle.get("info") if isinstance(nozzle, Mapping) else None
    observed = {}
    if isinstance(info, (list, tuple)):
        for item in info:
            if not isinstance(item, Mapping):
                continue
            key = item.get("id")
            if type(key) is int and key in (0, 1) and key not in observed:
                observed[key] = item.get("diameter")
    if not observed and len(plan.nozzle_diameters) == 1:
        observed[0] = raw.get("nozzle_diameter")
    for index, expected in enumerate(plan.nozzle_diameters):
        try:
            actual = float(observed[index])
        except (TypeError, ValueError, KeyError) as error:
            raise ProjectInspectionError("fresh nozzle diameter is missing") from error
        if not math.isfinite(actual) or abs(actual - expected) > 0.001:
            raise ProjectInspectionError("printer nozzle does not match sliced project")
    if mapping is None:
        return
    if len(mapping) != plan.filament_count:
        raise ProjectInspectionError("filament mapping is incomplete")
    ams = raw.get("ams")
    units = ams.get("ams") if isinstance(ams, Mapping) else None
    external = raw.get("vir_slot")
    for filament in plan.filaments:
        tray_id = mapping[filament.index]
        tray = None
        if tray_id in (254, 255):
            if isinstance(external, (list, tuple)):
                matches = [
                    item
                    for item in external
                    if isinstance(item, Mapping) and str(item.get("id")) == str(tray_id)
                ]
                if len(matches) == 1:
                    tray = matches[0]
            elif len(plan.nozzle_diameters) == 1 and tray_id == 254:
                legacy = raw.get("vt_tray")
                if isinstance(legacy, Mapping) and str(legacy.get("id")) == "254":
                    tray = legacy
        elif isinstance(units, (list, tuple)):
            unit_id, slot_id = (tray_id, 0) if tray_id >= 128 else divmod(tray_id, 4)
            matches = [
                unit
                for unit in units
                if isinstance(unit, Mapping) and str(unit.get("id")) == str(unit_id)
            ]
            if len(matches) == 1 and isinstance(matches[0].get("tray"), (list, tuple)):
                trays = [
                    item
                    for item in matches[0]["tray"]
                    if isinstance(item, Mapping) and str(item.get("id")) == str(slot_id)
                ]
                if len(trays) == 1:
                    tray = trays[0]
        if not isinstance(tray, Mapping):
            raise ProjectInspectionError("mapped filament tray was not reported")
        material = tray.get("tray_type")
        identified = tray.get("tray_info_idx")
        if (
            not isinstance(material, str)
            or material.upper() != filament.material
            or not isinstance(identified, str)
            or identified != filament.filament_id
        ):
            raise ProjectInspectionError("mapped filament does not match the project")
        if tray_id not in (254, 255) and (
            type(tray.get("state")) is not int or tray["state"] == 0
        ):
            raise ProjectInspectionError("mapped filament tray is empty or unknown")
