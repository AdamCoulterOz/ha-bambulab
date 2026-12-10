# SPDX-License-Identifier: MIT
"""Completed provider-job references; no byte-inspection or dispatch claim.

Handy 4.4.1 source: sgn.java:141,198-224; bx9.java:860-883;
nv9.java:3307-3464,8936-9727,13700-13746; tx7.java:41-94; yq9.java.
"""

from __future__ import annotations

import hashlib
import json
import math
import re


class OriginalFileRequired(ValueError):
    """Provider data cannot establish a bounded completed-job reference."""


class CurrentMappingRequired(ValueError):
    """Historical structured assignments conflict and need a fresh mapping."""


def _refuse():
    raise OriginalFileRequired("requires_original_file")


def _canonical_slot(flat, unit, slot):
    return (
        0 <= flat <= 15
        and unit == flat // 4
        and slot == flat % 4
        or 128 <= flat <= 255
        and unit == flat
        and slot == 0
    )


def _text(value, pattern):
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        _refuse()
    return value


def _id(value):
    if type(value) is int:
        if not 1 <= value <= 2**53 - 1:
            _refuse()
        return str(value)
    return _text(value, r"[1-9]\d{0,19}")


def _number(value):
    result = int(_id(value))
    if result > 2**53 - 1:
        _refuse()
    return result


def _integers(value, low, high, required=False):
    if value is None:
        if required:
            _refuse()
        return None
    if (
        not isinstance(value, list)
        or len(value) > 64
        or (required and not value)
        or any(type(n) is not int or not low <= n <= high for n in value)
    ):
        _refuse()
    return list(value)


def _mapping2(value):
    if value is None:
        return None
    if not isinstance(value, list) or len(value) > 64:
        _refuse()
    out = []
    for row in value:
        if (
            not isinstance(row, dict)
            or type(row.get("amsId")) is not int
            or type(row.get("slotId")) is not int
            or not 0 <= row["amsId"] <= 255
            or not 0 <= row["slotId"] <= 255
        ):
            _refuse()
        out.append({"amsId": row["amsId"], "slotId": row["slotId"]})
    return out


def _details(value):
    if not isinstance(value, list) or not 1 <= len(value) <= 64:
        _refuse()
    result = []
    for row in value:
        if not isinstance(row, dict):
            _refuse()
        if (
            type(row.get("ams")) is not int
            or not 0 <= row["ams"] <= 255
            or type(row.get("nozzleId")) is not int
            or not 0 <= row["nozzleId"] <= 1
        ):
            _refuse()
        out = {"ams": row["ams"], "nozzleId": row["nozzleId"]}
        if (row.get("amsId") is None) != (row.get("slotId") is None):
            _refuse()
        if row.get("amsId") is not None:
            for key in ("amsId", "slotId"):
                if type(row[key]) is not int or not 0 <= row[key] <= 255:
                    _refuse()
                out[key] = row[key]
        for key in ("sourceColor", "targetColor", "filamentType", "targetFilamentType"):
            if row.get(key) is not None:
                out[key] = _text(
                    row[key],
                    r"(?:[0-9A-Fa-f]{8})?"
                    if key.endswith("Color")
                    else r"[A-Za-z0-9+_. -]{0,80}",
                )
        if row.get("weight") is not None:
            value = row["weight"]
            if (
                type(value) not in (int, float)
                or not math.isfinite(value)
                or not 0 <= value <= 100000
            ):
                _refuse()
            out["weight"] = value
        result.append(out)
    return result


def _project(task, profile, requested, serial, current_mapping=None):
    if (
        not isinstance(task, dict)
        or not isinstance(profile, dict)
        or _id(task.get("id")) != requested
        or task.get("deviceId") != serial
        or type(task.get("status")) is not int
        or task["status"] != 2
        or task.get("isPrintable") is not True
        or task.get("isDelete") is True
        or task.get("mode") not in ("cloud_file", "lan_file", "auto_repeat")
    ):
        _refuse()
    model = _text(task.get("modelId"), r"[A-Za-z0-9_-]{1,128}")
    profile_id = _number(task.get("profileId"))
    instance = _number(task.get("instanceId"))
    if _number(profile.get("profileId")) != profile_id or (
        "modelId" in profile and profile["modelId"] != model
    ):
        _refuse()
    plate_index = task.get("plateIndex")
    if type(plate_index) is not int or not 1 <= plate_index <= 999:
        _refuse()
    device_model = _text(task.get("deviceModel"), r"[A-Za-z0-9 ._-]{1,80}")
    bed = _text(task.get("bedType"), r"[A-Za-z0-9 _-]{1,80}")
    if (
        type(task.get("useAms")) is not bool
        or type(task.get("isPublicProfile")) is not bool
    ):
        _refuse()
    extension = profile.get("extention")
    if (
        not isinstance(extension, dict)
        or not isinstance(extension.get("modelInfo"), dict)
        or not isinstance(extension["modelInfo"].get("plates"), list)
    ):
        _refuse()
    plates = [
        p
        for p in extension["modelInfo"]["plates"]
        if isinstance(p, dict)
        and type(p.get("index")) is int
        and p["index"] == plate_index
    ]
    if len(plates) != 1:
        _refuse()
    plate = plates[0]
    filaments = plate.get("filaments")

    def parse_nozzles(value):
        if value is None:
            return None
        if isinstance(value, str):
            text = value.strip()
            if not re.fullmatch(r"\d+(?:\.\d+)?(?: +\d+(?:\.\d+)?)*", text):
                _refuse()
            values = [float(part) for part in text.split()]
        elif isinstance(value, list):
            values = [
                float(item)
                if isinstance(item, str) and re.fullmatch(r"\d+(?:\.\d+)?", item)
                else item
                for item in value
            ]
        else:
            _refuse()
        if not 1 <= len(values) <= 2 or any(
            type(n) not in (int, float) or not math.isfinite(n) or not 0.1 <= n <= 2
            for n in values
        ):
            _refuse()
        return values

    a = parse_nozzles(plate.get("nozzleDiameters"))
    b = parse_nozzles(plate.get("nozzle_diameters"))
    if a is not None and b is not None and a != b:
        _refuse()
    profile_nozzles = a if a is not None else b
    reported = task.get("nozzleInfos")
    task_nozzles = None
    if reported is not None:
        if not isinstance(reported, list) or len(reported) > 2:
            _refuse()
        if reported:
            if any(
                not isinstance(n, dict)
                or type(n.get("id")) is not int
                or not 0 <= n["id"] <= 1
                or type(n.get("diameter")) not in (int, float)
                or not math.isfinite(n["diameter"])
                or not 0.1 <= n["diameter"] <= 2
                for n in reported
            ):
                _refuse()
            ordered = sorted(reported, key=lambda n: n["id"])
            if [n["id"] for n in ordered] != list(range(len(ordered))):
                _refuse()
            task_nozzles = [n["diameter"] for n in ordered]
    if profile_nozzles is None and task_nozzles is None:
        _refuse()
    if (
        profile_nozzles is not None
        and task_nozzles is not None
        and profile_nozzles != task_nozzles
    ):
        _refuse()
    nozzles = task_nozzles if task_nozzles is not None else profile_nozzles
    nozzle_source = (
        ("task_and_profile" if profile_nozzles is not None else "task")
        if task_nozzles is not None
        else "profile"
    )
    if not isinstance(filaments, list) or not 1 <= len(filaments) <= 64:
        _refuse()
    materials = []
    for item in filaments:
        if not isinstance(item, dict):
            _refuse()
        position = _number(item.get("id"))
        if position > 64:
            _refuse()
        materials.append(
            {"id": position, "type": _text(item.get("type"), r"[A-Za-z0-9+_. -]{1,80}")}
        )
    if len({m["id"] for m in materials}) != len(materials):
        _refuse()
    ams = _integers(task.get("amsMapping"), -1, 255, task["useAms"])
    ams2 = _mapping2(task.get("amsMapping2"))
    nozzle_map = _integers(task.get("nozzleMapping"), 0, 1)
    if ams is not None and ams2 is not None and len(ams) != len(ams2):
        _refuse()
    if ams is not None and any(m["id"] > len(ams) for m in materials):
        _refuse()
    if nozzle_map is not None and any(m["id"] > len(nozzle_map) for m in materials):
        _refuse()
    detail = _details(task.get("amsDetailMapping"))
    if ams is None or ams2 is None:
        _refuse()
    if current_mapping is None:
        used = [m["id"] - 1 for m in materials]
        if any(
            i >= len(ams2)
            or not _canonical_slot(ams[i], ams2[i]["amsId"], ams2[i]["slotId"])
            for i in used
        ) or len({ams[i] for i in used}) != len(used):
            raise CurrentMappingRequired("requires_current_mapping")
    physical = []
    for material in materials:
        index = material["id"] - 1
        if index >= len(ams2) or ams[index] < 0:
            _refuse()
        slot = ams2[index]
        matches = [d for d in detail if d["ams"] == ams[index]]
        if len(matches) != 1:
            _refuse()
        match = matches[0]
        nozzle = match["nozzleId"]
        if nozzle >= len(nozzles) or (
            nozzle_map is not None and nozzle_map[index] != nozzle
        ):
            _refuse()
        if (
            current_mapping is None
            and "amsId" in match
            and (match["amsId"] != slot["amsId"] or match["slotId"] != slot["slotId"])
        ):
            raise CurrentMappingRequired("requires_current_mapping")
        if (
            current_mapping is None
            and "amsId" in match
            and sum(
                d.get("amsId") == slot["amsId"] and d.get("slotId") == slot["slotId"]
                for d in detail
            )
            != 1
        ):
            _refuse()
        physical.append(nozzle)
    if current_mapping is not None:
        if not isinstance(current_mapping, list) or len(current_mapping) != len(
            materials
        ):
            _refuse()
        chosen = {}
        for row in current_mapping:
            if (
                not isinstance(row, dict)
                or set(row) != {"filamentId", "ams", "amsId", "slotId"}
                or any(type(row[k]) is not int for k in row)
            ):
                _refuse()
            flat, unit, slot = row["ams"], row["amsId"], row["slotId"]
            if not _canonical_slot(flat, unit, slot) or row["filamentId"] in chosen:
                _refuse()
            chosen[row["filamentId"]] = row
        if set(chosen) != {m["id"] for m in materials} or len(
            {r["ams"] for r in chosen.values()}
        ) != len(materials):
            _refuse()
        length = max(m["id"] for m in materials)
        ams = [-1] * length
        ams2 = [{"amsId": 255, "slotId": 255} for _ in range(length)]
        detail = [{"ams": -1} for _ in range(length)]
        nozzle_map = None
        for i, material in enumerate(materials):
            row = chosen[material["id"]]
            index = material["id"] - 1
            ams[index] = row["ams"]
            ams2[index] = {"amsId": row["amsId"], "slotId": row["slotId"]}
            detail[index] = {
                "ams": row["ams"],
                "amsId": row["amsId"],
                "slotId": row["slotId"],
                "nozzleId": physical[i],
            }
    payload = {
        "mode": "auto_repeat",
        "deviceId": serial,
        "modelId": model,
        "profileId": profile_id,
        "instanceId": instance,
        "plateIndex": plate_index,
        "bedType": bed,
        "useAms": task["useAms"],
        "isPublicProfile": task["isPublicProfile"],
    }
    if ams is not None:
        payload["amsMapping"] = ams
    if ams2 is not None:
        payload["amsMapping2"] = ams2
    if nozzle_map is not None:
        payload["nozzleMapping"] = nozzle_map
    payload["amsDetailMapping"] = detail
    return {
        "verification": "provider_completed_job_reference",
        "sourceTaskId": requested,
        "sourceMode": task["mode"],
        "payload": payload,
        "declared": {
            "deviceModel": device_model,
            "nozzleDiameters": list(nozzles),
            "nozzleSource": nozzle_source,
            "materials": [dict(m, nozzle=physical[i]) for i, m in enumerate(materials)],
            "physicalNozzleIndices": physical,
            "mappingSource": "explicit_current_selection"
            if current_mapping is not None
            else "historical",
        },
    }


def _fingerprint(value):
    return hashlib.sha256(
        json.dumps(
            value, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        ).encode("utf-8")
    ).hexdigest()


def resolve_completed_job_reference(
    task_id, serial, fetch_task, fetch_profile, current_mapping=None
):
    """Readers must query fresh owned-account detail; no cache or printing."""
    requested = _id(task_id)
    _text(serial, r"[A-Za-z0-9_-]{4,128}")
    task = fetch_task(requested)
    if (
        not isinstance(task, dict)
        or _id(task.get("id")) != requested
        or task.get("deviceId") != serial
        or type(task.get("status")) is not int
        or task["status"] != 2
        or task.get("isPrintable") is not True
    ):
        _refuse()
    model = _text(task.get("modelId"), r"[A-Za-z0-9_-]{1,128}")
    profile = _number(task.get("profileId"))
    result = _project(
        task, fetch_profile(model, profile), requested, serial, current_mapping
    )
    result["fingerprint"] = _fingerprint(result)
    return result


def revalidate_completed_job_reference(
    reference, fetch_task, fetch_profile, current_mapping=None
):
    """Re-fetch before final live printer preflight; caller owns that gate."""
    if not isinstance(reference, dict) or not isinstance(
        reference.get("payload"), dict
    ):
        _refuse()
    try:
        prior = {key: value for key, value in reference.items() if key != "fingerprint"}
        if _fingerprint(prior) != reference.get("fingerprint"):
            _refuse()
    except TypeError, ValueError:
        _refuse()
    fresh = resolve_completed_job_reference(
        reference.get("sourceTaskId"),
        reference["payload"].get("deviceId"),
        fetch_task,
        fetch_profile,
        current_mapping,
    )
    if fresh["fingerprint"] != reference.get("fingerprint"):
        _refuse()
    return fresh
