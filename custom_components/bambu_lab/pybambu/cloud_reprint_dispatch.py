# SPDX-License-Identifier: MIT
"""Guarded, one-shot provider completed-job reference dispatch.

The provider reference is not an inspected file or G-code safety proof.
Handy 4.4.1: sgn.java, yq9.java and CreatePrintRequestBody.
"""

import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import requests

from .cloud_print import API_HOSTS, _short_id, handy_headers, http_proof
from .cloud_reprint import (
    CurrentMappingRequired,
    OriginalFileRequired,
    resolve_completed_job_reference,
    revalidate_completed_job_reference,
)
from .project_inspection import validate_idle_preflight


class ReferenceDispatchError(ValueError):
    """Sanitized reference or dispatch failure."""


@dataclass(frozen=True)
class ReferencePlan:
    model: str
    nozzles: tuple
    materials: tuple
    mapping: tuple


def reference_plan(reference):
    """Use explicit physical-nozzle and tray assignments from reviewed reference."""
    try:
        declared = reference["declared"]
        payload = reference["payload"]
        nozzles = tuple(declared["nozzleDiameters"])
        source_materials = tuple(declared["materials"])
        physical = declared["physicalNozzleIndices"]
        if not isinstance(physical, list) or len(physical) != len(source_materials):
            raise ValueError
        if any(
            "nozzle" in material and material["nozzle"] != nozzle
            for material, nozzle in zip(source_materials, physical, strict=True)
        ):
            raise ValueError
        materials = tuple(
            {**material, "nozzle": nozzle}
            for material, nozzle in zip(source_materials, physical, strict=True)
        )
        if not nozzles or not materials:
            raise ValueError
        # The reference helper provides the physical nozzle for each material;
        # no defaults or title-based inference.
        if any(
            type(m.get("nozzle")) is not int or not 0 <= m["nozzle"] < len(nozzles)
            for m in materials
        ):
            raise ValueError
        ams = payload.get("amsMapping")
        dual = len(nozzles) == 2
        if payload["useAms"]:
            if not isinstance(ams, list):
                raise ValueError
            mapping = tuple(ams)
            if any(
                m["id"] > len(mapping)
                or not (
                    0 <= mapping[m["id"] - 1] <= 15
                    or 128 <= mapping[m["id"] - 1] <= 255
                )
                for m in materials
            ):
                raise ValueError
            structured = payload.get("amsMapping2")
            if not isinstance(structured, list) or len(structured) != len(mapping):
                raise ValueError
            for m in materials:
                index = m["id"] - 1
                tray = mapping[index]
                unit, slot = (tray, 0) if tray >= 128 else divmod(tray, 4)
                if structured[index] != {"amsId": unit, "slotId": slot}:
                    raise ValueError
                if tray in (254, 255) and tray != (
                    255 if dual and m["nozzle"] == 0 else 254
                ):
                    raise ValueError
        else:
            # Validate the exact mapping to be sent. A caller-selected AMS
            # slot cannot be silently replaced by an inferred external tray.
            structured = payload.get("amsMapping2")
            if (
                not isinstance(ams, list)
                or not isinstance(structured, list)
                or len(ams) != len(structured)
            ):
                raise ValueError
            mapping = tuple(ams)
            for m in materials:
                index = m["id"] - 1
                expected = 255 if dual and m["nozzle"] == 0 else 254
                if (
                    index >= len(mapping)
                    or mapping[index] != expected
                    or structured[index] != {"amsId": expected, "slotId": 0}
                ):
                    raise ValueError
        if len({mapping[m["id"] - 1] for m in materials}) != len(materials):
            raise ValueError
        return ReferencePlan(declared["deviceModel"], nozzles, materials, mapping)
    except KeyError, TypeError, ValueError, IndexError:
        raise OriginalFileRequired("requires_original_file") from None


def validate_reference_preflight(snapshot, plan, serial):
    """Require observed target, idle status, nozzles and actual mapped media."""
    from .bambu_client import _normalize_project_model

    model = _normalize_project_model(plan.model)
    if snapshot.serial != serial or model is None or snapshot.model != model:
        raise OriginalFileRequired("requires_original_file")
    raw = snapshot.raw
    validate_idle_preflight(raw)
    device = raw.get("device")
    nozzle = device.get("nozzle") if isinstance(device, Mapping) else None
    info = nozzle.get("info") if isinstance(nozzle, Mapping) else None
    observed = {}
    if isinstance(info, (list, tuple)):
        for item in info:
            if (
                isinstance(item, Mapping)
                and type(item.get("id")) is int
                and item["id"] in (0, 1)
            ):
                if item["id"] in observed:
                    raise OriginalFileRequired("requires_original_file")
                observed[item["id"]] = item.get("diameter")
    if not observed and len(plan.nozzles) == 1:
        observed[0] = raw.get("nozzle_diameter")
    for i, expected in enumerate(plan.nozzles):
        try:
            value = float(observed[i])
        except KeyError, TypeError, ValueError:
            raise OriginalFileRequired("requires_original_file") from None
        if not math.isfinite(value) or abs(value - expected) > 0.001:
            raise OriginalFileRequired("requires_original_file")
    ams = raw.get("ams")
    units = ams.get("ams") if isinstance(ams, Mapping) else None
    external = raw.get("vir_slot")
    for item in plan.materials:
        tray_id = plan.mapping[item["id"] - 1]
        tray = None
        if tray_id in (254, 255):
            if isinstance(external, (list, tuple)):
                matches = [
                    x
                    for x in external
                    if isinstance(x, Mapping) and str(x.get("id")) == str(tray_id)
                ]
                if len(matches) == 1:
                    tray = matches[0]
            elif len(plan.nozzles) == 1 and tray_id == 254:
                value = raw.get("vt_tray")
                if isinstance(value, Mapping) and str(value.get("id")) == "254":
                    tray = value
        elif isinstance(units, (list, tuple)):
            unit_id, slot_id = (tray_id, 0) if tray_id >= 128 else divmod(tray_id, 4)
            found = [
                u
                for u in units
                if isinstance(u, Mapping) and str(u.get("id")) == str(unit_id)
            ]
            if len(found) == 1 and isinstance(found[0].get("tray"), (list, tuple)):
                matches = [
                    v
                    for v in found[0]["tray"]
                    if isinstance(v, Mapping) and str(v.get("id")) == str(slot_id)
                ]
                if len(matches) == 1:
                    tray = matches[0]
        if (
            not isinstance(tray, Mapping)
            or not isinstance(tray.get("tray_type"), str)
            or tray["tray_type"].upper() != item["type"].upper()
            or (
                tray_id not in (254, 255)
                and (type(tray.get("state")) is not int or tray["state"] == 0)
            )
        ):
            raise OriginalFileRequired("requires_original_file")
        original_id = item.get("filament_id")
        reported_id = tray.get("tray_info_idx")
        if original_id and reported_id and original_id != reported_id:
            raise OriginalFileRequired("requires_original_file")


def execute_reference(
    client,
    cloud,
    task_id,
    os_version,
    authority,
    tracker,
    current,
    current_mapping=None,
    *,
    session_factory=requests.Session,
):
    """Resolve, recheck and dispatch exactly one cloud task, with no replay."""
    stage = "validation"
    holder = []
    started = False
    reference = None
    task_result = None
    try:
        authority.check()
        if (
            tracker.blocked()
            or not current()
            or not client.signed_controls_enabled
            or not client.cloud_account_authorized
            or not client.command_signer.configured
        ):
            raise ReferenceDispatchError("reference_unavailable")
        config = dict(client._config)
        token = config.get("auth_token")
        generation = client._account_token_generation
        region = config.get("region")
        username = config.get("username")
        serial = client._serial
        if (
            region not in API_HOSTS
            or not isinstance(token, str)
            or not token
            or not isinstance(username, str)
            or not re.fullmatch(r"u_\d{1,20}", username)
            or cloud._username != username
        ):
            raise ReferenceDispatchError("reference_unavailable")
        directory = Path(config["signing_path"])
        base = API_HOSTS[region]
        headers = handy_headers(directory, os_version)
        headers.update(
            {
                "Authorization": "Bearer " + token,
                "Accept": "application/json",
                "Content-Type": "application/json",
            }
        )

        def check():
            authority.check()
            if not current() or cloud._auth_token != token:
                raise ReferenceDispatchError("account_changed")

        with session_factory() as session:
            session.trust_env = False
            session.auth = None
            session.cookies.clear()

            def request(method, path, body=None, extra=None):
                check()
                response = None
                try:
                    response = session.request(
                        method,
                        base + path,
                        json=body,
                        headers={**headers, **(extra or {})},
                        timeout=(5, min(15, max(0.1, authority.remaining()))),
                        allow_redirects=False,
                        stream=True,
                    )
                    if not 200 <= response.status_code < 300:
                        raise ReferenceDispatchError("cloud_request_failed")
                    raw = bytearray()
                    for chunk in response.iter_content(16384):
                        check()
                        raw.extend(chunk)
                        if len(raw) > 2 * 1024 * 1024:
                            raise ReferenceDispatchError("cloud_response_invalid")
                    result = json.loads(raw)
                    if not isinstance(result, dict):
                        raise ReferenceDispatchError("cloud_response_invalid")
                    return result
                except requests.RequestException, ValueError, OSError:
                    raise ReferenceDispatchError("cloud_request_failed") from None
                finally:
                    if response is not None:
                        response.close()

            def task_read(identifier):
                return request(
                    "GET", "/v1/user-service/my/task/" + quote(identifier, safe="")
                )

            def profile_read(model, profile):
                return request(
                    "GET",
                    "/v1/user-service/my/model/profile?profileId="
                    + str(profile)
                    + "&modelId="
                    + quote(model, safe=""),
                )

            reference = resolve_completed_job_reference(
                task_id,
                serial,
                task_read,
                profile_read,
                current_mapping=current_mapping,
            )
            plan = reference_plan(reference)
            stage = "initial_preflight"
            initial = client.collect_project_preflight(
                timeout=min(15, authority.remaining()),
                cancel_event=authority.cancel_event,
            )
            validate_reference_preflight(initial, plan, serial)
            client.assert_project_preflight_current(initial)
            stage = "reference_revalidation"
            reference = revalidate_completed_job_reference(
                reference, task_read, profile_read, current_mapping=current_mapping
            )
            plan = reference_plan(reference)
            stage = "final_preflight"
            final = client.collect_project_preflight(
                timeout=min(15, authority.remaining()),
                cancel_event=authority.cancel_event,
            )
            validate_reference_preflight(final, plan, serial)
            client.assert_project_preflight_current(final)
            check()
            if config.get("account_store_id"):
                from .account_store import AccountStore

                store = AccountStore(
                    directory.parent.parent,
                    "china" if region == "China" else "global",
                    username,
                )
                record = store.read()
                if (
                    store.identity != config["account_store_id"]
                    or not record
                    or record["refresh_pending"]
                    or record["generation"] != generation
                    or record["access_token"] != token
                ):
                    raise ReferenceDispatchError("account_changed")
            stage = "dispatch"
            with client._signing_lock:
                check()
                if (
                    client._signing_shutdown
                    or not client.signed_controls_enabled
                    or not client.cloud_account_authorized
                    or not client.command_signer.configured
                    or client._account_token_generation != generation
                    or client._config.get("auth_token") != token
                ):
                    raise ReferenceDispatchError("account_changed")
                proof = http_proof(directory)
                check()
                with authority.publication_guard(
                    client,
                    final,
                    tracker,
                    "reference:" + reference["fingerprint"],
                    holder,
                    True,
                ):
                    check()
                    client._publication_started()
                    started = True
            try:
                result = request(
                    "POST", "/v1/user-service/my/task", reference["payload"], proof
                )
                if result.get("code", 0) not in (0, "0", None) or result.get(
                    "error"
                ) not in (None, "", False):
                    raise ReferenceDispatchError("cloud_request_failed")
                authority.check()
                task_result = _short_id(result.get("id"))
                tracker.bind_reference_task(holder[0], task_result)
            finally:
                if started:
                    client._publication_finished()
            return {
                "status": "dispatched",
                "dispatch": "unconfirmed",
                "verification": "provider_completed_job_reference",
                "source_task_id": reference["sourceTaskId"],
                "task_id": task_result,
                "fingerprint": reference["fingerprint"],
                "mapping_source": reference["declared"]["mappingSource"],
            }
    except Exception as error:
        if holder:
            tracker.uncertain(holder[0])
        evidence = (
            {
                "verification": "provider_completed_job_reference",
                "source_task_id": reference["sourceTaskId"],
                "fingerprint": reference["fingerprint"],
            }
            if isinstance(reference, dict)
            and isinstance(reference.get("sourceTaskId"), str)
            and isinstance(reference.get("fingerprint"), str)
            else {}
        )
        if task_result is not None:
            evidence["task_id"] = task_result
        return {
            "status": "failed",
            "print_outcome": "unknown" if holder else "not_sent",
            "reason": (
                "requires_original_file"
                if isinstance(error, OriginalFileRequired)
                else "requires_current_mapping"
                if isinstance(error, CurrentMappingRequired)
                else "reference_dispatch_failed"
            ),
            "stage": stage,
            **evidence,
            **({"reload_required": True} if holder else {}),
        }
