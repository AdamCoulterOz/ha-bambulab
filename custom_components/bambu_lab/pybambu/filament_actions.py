"""Account filament catalogue actions using the signed-in user's cloud session.

The HTTP shapes follow Bambu Studio's published Filament Manager client and the
Open Bamboo Networking protocol notes. Responses are not proof of physical
spool presence and are returned without guessing missing data.
"""

from __future__ import annotations

import json
import re

import requests

from .const import BambuUrl
from .utils import get_Url

_RFID = re.compile(r"[0-9a-fA-F]{32}\Z")
_ATTRIBUTES = {
    "filamentId",
    "filamentName",
    "filamentType",
    "filamentVendor",
    "color",
    "colorType",
    "colors",
    "isSupport",
    "netWeight",
    "totalNetWeight",
    "note",
    "trayIdName",
    "RFID",
    "createType",
    "rolls",
    "status",
}
_RESULT_FIELDS = {
    "id",
    "spoolId",
    "targetSpoolId",
    "amsId",
    "amsSn",
    "amsType",
    "slotId",
    "RFID",
    "rfid",
    "code",
    "status",
    "filamentId",
    "filamentName",
    "filamentType",
    "filamentVendor",
    "isSupport",
    "netWeight",
    "totalNetWeight",
    "color",
    "colorType",
    "colors",
    "createType",
    "inPrinter",
    "category",
    "categories",
    "filamentSettings",
    "results",
    "createdRFIDs",
    "hits",
    "candidates",
    "filamentV2",
    "depleted",
    "trayIdName",
}


def _project(value, depth=0):
    """Limit cloud output to known fields and bounded scalar values."""
    if depth > 5:
        return None
    if isinstance(value, dict):
        return {
            key: _project(item, depth + 1)
            for key, item in value.items()
            if key in _RESULT_FIELDS
        }
    if isinstance(value, list):
        return [_project(item, depth + 1) for item in value[:2000]]
    if isinstance(value, str):
        if "://" in value:
            return None
        return value[:256]
    if value is None or isinstance(value, (int, float, bool)):
        return value
    return None


def _result_status(operation, body, result, expected_spools=None):
    """Classify documented success forms and preserve ambiguous results."""
    if operation in {"config", "pending"}:
        return "read"
    if "code" in result:
        code = result["code"]
        if isinstance(code, bool) or not (isinstance(code, int) or code == "0"):
            return "unknown"
        if code not in (0, "0"):
            return "rejected"
    if operation in {"create", "delete"} and not result:
        return "accepted"
    if operation == "update" and isinstance(result.get("filamentV2"), dict):
        if str(result["filamentV2"].get("id")) == str(body["id"]):
            return "accepted"
    if operation in {"bind", "unbind", "sync_mappings", "sync_ams"}:
        expected = body["items" if operation == "sync_ams" else "mappings"]
        rows = result.get("results")
        if not isinstance(rows, list) or len(rows) != len(expected):
            return "unknown"
        by_slot = {(item["amsSn"], item["slotId"]) for item in expected}
        if len(by_slot) != len(rows) or any(not isinstance(row, dict) for row in rows):
            return "unknown"
        returned = {(row.get("amsSn"), row.get("slotId")) for row in rows}
        if returned != by_slot:
            return "unknown"
        if operation == "sync_ams":
            if not all(
                isinstance(row.get("spoolId"), int)
                and not isinstance(row["spoolId"], bool)
                and row["spoolId"] > 0
                for row in rows
            ):
                return "unknown"
            for row in rows:
                expected_id = (expected_spools or {}).get((row["amsSn"], row["slotId"]))
                if expected_id is not None and expected_id != row["spoolId"]:
                    return "unknown"
            return "accepted"
        if all(
            row.get("code") == 0 and not isinstance(row.get("code"), bool)
            for row in rows
        ):
            return "accepted"
        if all(
            row.get("code") in (0, 2, 3) and not isinstance(row.get("code"), bool)
            for row in rows
        ):
            return "partial" if any(row["code"] == 0 for row in rows) else "rejected"
    return "unknown"


class FilamentCloudError(Exception):
    """Cloud rejected the request or its outcome is uncertain."""

    def __init__(self, message, *, status=None, uncertain=False):
        super().__init__(message)
        self.status = status
        self.uncertain = uncertain


def _text(value, field, limit=256):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(
            f"{field} must be a nonempty string of at most {limit} characters"
        )
    return value


def _id(value, field="spool_id"):
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError(f"{field} must be a positive decimal ID")
    value = str(value)
    if not value.isascii() or not value.isdecimal() or not 0 < int(value) < 2**63:
        raise ValueError(f"{field} must be a positive decimal ID")
    return int(value)


def _bounded_object(value):
    if not isinstance(value, dict):
        raise ValueError("payload must be an object")
    try:
        encoded = json.dumps(value, allow_nan=False).encode()
    except (TypeError, ValueError) as exc:
        raise ValueError("payload must contain JSON values") from exc
    if len(encoded) > 65536:
        raise ValueError("payload exceeds 64 KiB")
    return value


def _attributes(value):
    value = _bounded_object(value)
    if not value or set(value) - _ATTRIBUTES:
        raise ValueError("unknown or empty filament attributes")
    if "filamentName" not in value:
        raise ValueError("filamentName is required")
    _text(value["filamentName"], "filamentName")
    if "RFID" in value:
        _rfid(value["RFID"])
    for name in ("netWeight", "totalNetWeight", "colorType", "rolls", "status"):
        if name in value and (
            isinstance(value[name], bool) or not isinstance(value[name], int)
        ):
            raise ValueError(f"{name} must be an integer")
    if "isSupport" in value and not isinstance(value["isSupport"], bool):
        raise ValueError("isSupport must be a boolean")
    for name in (
        "filamentId",
        "filamentType",
        "filamentVendor",
        "color",
        "trayIdName",
        "createType",
    ):
        if name in value:
            _text(value[name], name)
    if "note" in value and (
        not isinstance(value["note"], str) or len(value["note"]) > 2048
    ):
        raise ValueError("note must be text of at most 2048 characters")
    if "colors" in value and (
        not isinstance(value["colors"], list)
        or len(value["colors"]) > 16
        or any(not isinstance(item, str) or len(item) > 32 for item in value["colors"])
    ):
        raise ValueError("colors must be a list of at most 16 color strings")
    return dict(value)


def _rfid(value):
    if not isinstance(value, str) or not _RFID.fullmatch(value) or int(value, 16) == 0:
        raise ValueError("RFID must be a nonzero 32-digit spool UUID")
    return value.upper()


def _slot(item, *, unbind=False):
    item = _bounded_object(item)
    allowed = {"amsId", "amsSn", "amsType", "slotId", "spoolId", "rfid"}
    if set(item) - allowed:
        raise ValueError("unknown slot mapping field")
    for key in ("amsId", "amsType"):
        if (
            isinstance(item.get(key), bool)
            or not isinstance(item.get(key), int)
            or not 0 <= item[key] <= 255
        ):
            raise ValueError(f"{key} must be an integer between 0 and 255")
    result = {key: item[key] for key in ("amsId", "amsType")}
    result["amsSn"] = _text(item.get("amsSn"), "amsSn", 128)
    result["slotId"] = _text(item.get("slotId"), "slotId", 32)
    if unbind:
        if item.get("spoolId") is not None or item.get("rfid") is not None:
            raise ValueError("unbind must not specify a spool or RFID")
        result.update(spoolId=None, rfid=None)
    else:
        result["spoolId"] = _id(item.get("spoolId"))
        result["rfid"] = _rfid(item["rfid"]) if item.get("rfid") is not None else None
    return result


def prepare_action(operation, payload):
    """Validate and build one explicitly requested cloud operation."""
    payload = _bounded_object(payload)
    if operation == "config":
        if payload:
            raise ValueError("config takes no payload")
        return "GET", "config", None, None
    if operation == "pending":
        if set(payload) - {"devId", "amsSn"}:
            raise ValueError("unknown pending query field")
        return (
            "GET",
            "/soft-match/pending",
            None,
            {k: _text(v, k) for k, v in payload.items()},
        )
    if operation == "create":
        return "POST", "", _attributes(payload), None
    if operation == "update":
        attrs = dict(payload)
        spool_id = _id(attrs.pop("id", None), "id")
        attrs = _attributes(attrs)
        attrs["id"] = spool_id
        return "PUT", "", attrs, None
    if operation == "delete":
        if (
            set(payload) != {"ids"}
            or not isinstance(payload["ids"], list)
            or not 1 <= len(payload["ids"]) <= 100
        ):
            raise ValueError("delete requires 1 to 100 explicit spool IDs")
        ids = [str(_id(value)) for value in payload["ids"]]
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate spool IDs")
        return "DELETE", "/batch", {"ids": ids}, None
    if operation in ("bind", "unbind"):
        if set(payload) != {"devId", "mapping"}:
            raise ValueError("binding requires devId and mapping")
        return (
            "POST",
            "/slot-mappings/sync",
            {
                "devId": _text(payload["devId"], "devId"),
                "mappings": [_slot(payload["mapping"], unbind=operation == "unbind")],
            },
            None,
        )
    if operation == "sync_mappings":
        if (
            set(payload) != {"devId", "mappings"}
            or not isinstance(payload["mappings"], list)
            or not 1 <= len(payload["mappings"]) <= 32
        ):
            raise ValueError(
                "sync_mappings requires devId and 1 to 32 explicit mappings"
            )
        mappings = []
        identities = set()
        for source in payload["mappings"]:
            item = dict(_bounded_object(source))
            action = item.pop("operation", None)
            if action not in {"bind", "unbind"}:
                raise ValueError("each mapping must explicitly say bind or unbind")
            mapping = _slot(item, unbind=action == "unbind")
            identity = (mapping["amsSn"], mapping["slotId"])
            if identity in identities:
                raise ValueError("duplicate AMS slot")
            identities.add(identity)
            mappings.append(mapping)
        return (
            "POST",
            "/slot-mappings/sync",
            {"devId": _text(payload["devId"], "devId"), "mappings": mappings},
            None,
        )
    if operation == "sync_ams":
        if (
            set(payload) != {"devId", "items"}
            or not isinstance(payload["items"], list)
            or not 1 <= len(payload["items"]) <= 32
        ):
            raise ValueError("sync requires devId and 1 to 32 explicit items")
        required = {
            "RFID",
            "amsId",
            "amsSn",
            "amsType",
            "slotId",
            "color",
            "colorType",
            "colors",
            "filamentId",
            "filamentName",
            "filamentType",
            "filamentVendor",
            "isSupport",
            "netWeight",
            "totalNetWeight",
            "note",
            "trayIdName",
        }
        allowed = required | {"createNew", "spoolId"}
        items = []
        identities = set()
        rfids = set()
        for source in payload["items"]:
            item = dict(_bounded_object(source))
            if (
                required - set(item)
                or set(item) - allowed
                or not isinstance(item.get("createNew", False), bool)
            ):
                raise ValueError(
                    "sync requires a complete item with an explicit creation flag"
                )
            create_new = item.pop("createNew", False)
            spool_id = item.pop("spoolId", None)
            if create_new and spool_id is not None:
                raise ValueError("a new spool must not include spoolId")
            if not create_new:
                _id(spool_id)
            _attributes(
                {key: value for key, value in item.items() if key in _ATTRIBUTES}
            )
            item["RFID"] = _rfid(item.get("RFID"))
            if item["RFID"] in rfids:
                raise ValueError("duplicate spool RFID")
            rfids.add(item["RFID"])
            mapping = _slot(
                {
                    **{k: item.get(k) for k in ("amsId", "amsSn", "amsType", "slotId")},
                    "spoolId": 1,
                    "rfid": item["RFID"],
                }
            )
            identity = (mapping["amsSn"], mapping["slotId"])
            if identity in identities:
                raise ValueError("duplicate AMS slot")
            identities.add(identity)
            item["createNew"] = create_new
            items.append(item)
        return (
            "POST",
            "/ams/sync",
            {"devId": _text(payload["devId"], "devId"), "items": items},
            None,
        )
    if operation == "resolve_pending":
        if set(payload) - {"action", "spoolId", "targetSpoolId"}:
            raise ValueError("unknown pending action field")
        action = payload.get("action")
        if action not in {"accept", "link_other", "create_new"}:
            raise ValueError("unknown pending match action")
        target = (
            _id(payload.get("targetSpoolId"), "targetSpoolId")
            if action == "link_other"
            else 0
        )
        if action != "link_other" and payload.get("targetSpoolId", 0) != 0:
            raise ValueError("targetSpoolId applies only to link_other")
        return (
            "POST",
            "/soft-match/pending",
            {
                "action": action,
                "spoolId": _id(payload.get("spoolId")),
                "targetSpoolId": target,
            },
            None,
        )
    raise ValueError("unknown filament action")


def perform_action(cloud, operation, payload):
    """Perform a single request with the account's own configured credentials."""
    method, suffix, body, params = prepare_action(operation, payload)
    if not cloud._auth_token:
        raise FilamentCloudError("Bambu account login is required", status=401)
    base = get_Url(BambuUrl.FILAMENTS, cloud._region)
    url = (
        base.rsplit("/my/filament/v2", 1)[0] + "/filament/config"
        if suffix == "config"
        else base + suffix
    )
    headers = cloud._get_headers()
    headers["Authorization"] = f"Bearer {cloud._auth_token}"
    try:
        response = requests.request(
            method,
            url,
            headers=headers,
            json=body,
            params=params,
            timeout=(5, 15),
            allow_redirects=False,
            stream=True,
        )
        try:
            if not 200 <= response.status_code < 300:
                raise FilamentCloudError(
                    "Bambu cloud rejected the filament action",
                    status=response.status_code,
                    uncertain=method != "GET" and response.status_code >= 500,
                )
            chunks = []
            size = 0
            for chunk in response.iter_content(8192):
                size += len(chunk)
                if size > 1024 * 1024:
                    raise FilamentCloudError(
                        "Bambu cloud response exceeds 1 MiB", uncertain=method != "GET"
                    )
                chunks.append(chunk)
            result = json.loads(b"".join(chunks))
            if not isinstance(result, dict):
                raise FilamentCloudError(
                    "Invalid Bambu cloud response", uncertain=method != "GET"
                )
            expected_spools = None
            if operation == "sync_ams":
                expected_spools = {
                    (item["amsSn"], item["slotId"]): _id(item["spoolId"])
                    if "spoolId" in item
                    else None
                    for item in payload["items"]
                }
            return {
                "status": _result_status(operation, body, result, expected_spools),
                "data": _project(result),
            }
        finally:
            response.close()
    except requests.RequestException as exc:
        raise FilamentCloudError(
            "Bambu cloud request failed", uncertain=method != "GET"
        ) from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise FilamentCloudError(
            "Invalid Bambu cloud response", uncertain=method != "GET"
        ) from exc
