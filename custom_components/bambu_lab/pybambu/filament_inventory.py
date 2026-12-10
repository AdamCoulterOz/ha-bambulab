"""Bounded parsing of account filament inventory snapshots."""

from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass

PAGE_SIZE = 20
MAX_RECORDS = 2000
_UUID = re.compile(r"^[0-9a-fA-F]{32}$")


def canonical_rfid(value):
    if not isinstance(value, str) or not _UUID.fullmatch(value) or not int(value, 16):
        return None
    return value.lower()


def weight(value):
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except ValueError, TypeError, OverflowError:
        return None
    if not math.isfinite(result) or result < 0:
        return None
    return result


@dataclass(frozen=True)
class Reel:
    id: str
    rfid: str | None
    filament_id: str | None
    vendor: str | None
    material_type: str | None
    name: str | None
    color: object
    colors: object
    remaining_g: float | None
    total_g: float | None
    updated_at: int | None
    created_at: int | None
    reported_account_location: dict


def parse_reel(record):
    if not isinstance(record, dict):
        raise ValueError("invalid inventory record")
    reel_id = record.get("id")
    if isinstance(reel_id, bool) or not isinstance(reel_id, (int, str)):
        raise ValueError("invalid inventory id")
    if isinstance(reel_id, str) and (
        not reel_id.isascii() or not reel_id.isdecimal() or len(reel_id) > 19
    ):
        raise ValueError("invalid inventory id")
    if not 0 <= int(reel_id) <= 2**63 - 1:
        raise ValueError("invalid inventory id")

    def string(key):
        value = record.get(key)
        if value is not None and (not isinstance(value, str) or len(value) > 512):
            raise ValueError("invalid inventory descriptor")
        return value

    def timestamp(key):
        value = record.get(key)
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or not 0 <= value <= 253402300799
        ):
            return None
        return value

    def location_value(key):
        value = record.get(key)
        if key == "inPrinter":
            return value if isinstance(value, bool) else None
        if isinstance(value, str):
            return value if len(value) <= 512 else None
        if (
            isinstance(value, int)
            and not isinstance(value, bool)
            and -(2**63) <= value < 2**63
        ):
            return value
        return None

    location = {
        "in_printer": location_value("inPrinter"),
        "device_id": location_value("devId"),
        "ams_serial": location_value("amsSn"),
        "ams_id": location_value("amsId"),
        "ams_type": location_value("amsType"),
        "slot_id": location_value("slotId"),
        "device_name": location_value("deviceName"),
        "source": "account_report",
        "freshness": "not_guaranteed",
    }
    color = string("color")
    colors = record.get("colors")
    if colors is not None and (
        not isinstance(colors, list)
        or len(colors) > 32
        or any(not isinstance(item, str) or len(item) > 512 for item in colors)
    ):
        raise ValueError("invalid inventory colors")
    return Reel(
        str(reel_id),
        canonical_rfid(record.get("RFID")),
        string("filamentId"),
        string("filamentVendor"),
        string("filamentType"),
        string("filamentName"),
        color,
        colors,
        weight(record.get("netWeight")),
        weight(record.get("totalNetWeight")),
        timestamp("updatedAt"),
        timestamp("createdAt"),
        location,
    )


class InventorySnapshot(dict):
    """Validated response with explicit retrieval provenance."""

    def __init__(self, records, retrieval_mode, reported_total):
        super().__init__(records)
        self.retrieval_mode = retrieval_mode
        self.reported_total = reported_total


def fetch_snapshot(cloud):
    """Accept only a bounded, internally consistent complete page sequence."""
    deadline = time.monotonic() + 30
    reels = {}
    expected = None
    offset = 0
    for _ in range(100):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError("inventory deadline exceeded")
        response = cloud.get_filament_inventory_page(
            offset, PAGE_SIZE, timeout=min(10, remaining)
        )
        if not isinstance(response, dict):
            raise ValueError("invalid inventory response")
        if "hits" not in response and isinstance(response.get("data"), dict):
            response = response["data"]
        hits = response.get("hits")
        total = response.get("total")
        if not isinstance(hits, list):
            raise ValueError("invalid inventory page")
        if total is None and expected is None and offset == 0:
            if len(hits) > MAX_RECORDS:
                raise ValueError("inventory record limit exceeded")
            for row in hits:
                reel = parse_reel(row)
                if reel.id in reels:
                    raise ValueError("duplicate inventory id")
                reels[reel.id] = reel
            return InventorySnapshot(reels, "single_catalogue_response", None)
        if len(hits) > PAGE_SIZE:
            raise ValueError("invalid inventory page")
        if total is not None:
            if (
                isinstance(total, bool)
                or not isinstance(total, int)
                or not 0 <= total <= MAX_RECORDS
            ):
                raise ValueError("invalid inventory total")
            if expected is not None and expected != total:
                raise ValueError("inconsistent inventory total")
            expected = total
        if len(reels) + len(hits) > MAX_RECORDS or (
            expected is not None and len(reels) + len(hits) > expected
        ):
            raise ValueError("inconsistent inventory page")
        for row in hits:
            reel = parse_reel(row)
            if reel.id in reels:
                raise ValueError("duplicate inventory id")
            reels[reel.id] = reel
        if expected is not None and len(reels) == expected:
            return InventorySnapshot(reels, "offset_pages", expected)
        if not hits:
            if expected is not None:
                raise ValueError("incomplete inventory page")
            return InventorySnapshot(reels, "offset_pages", expected)
        offset += len(hits)
    raise ValueError("inventory page limit exceeded")
