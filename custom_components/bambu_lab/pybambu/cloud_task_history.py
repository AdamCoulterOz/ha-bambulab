"""Account-scoped single-flight access for on-demand Bambu task history."""

from __future__ import annotations

import hashlib
import json
import math
import threading
import time
from collections import OrderedDict
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import requests

from .const import BambuUrl
from .utils import get_Url

_INTERVAL = 60.0
_MAX_ACCOUNTS = 100
_MAX_HITS = 200
_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_registry_lock = threading.Lock()
_accounts = {}
_FIELDS = {
    "deviceId": (str,),
    "id": (int, str),
    "title": (str,),
    "status": (int,),
    "startTime": (str,),
    "endTime": (str,),
    "weight": (int, float),
    "length": (int, float),
    "costTime": (int, float),
    "designId": (int, str),
    "modelId": (int, str),
    "profileId": (int, str),
    "plateIndex": (int,),
    "mode": (str,),
    "bedType": (str,),
}


def _retry_after(value):
    try:
        if not isinstance(value, str) or len(value) > 128:
            raise ValueError
        if value.isdecimal():
            return max(1, min(int(value), 86400))
        when = parsedate_to_datetime(value)
        if when.tzinfo is None:
            raise ValueError
        return max(1, min(int((when - datetime.now(UTC)).total_seconds()), 86400))
    except ValueError, TypeError, OverflowError:
        return 60


def _project_row(source):
    """Discard unneeded and malformed values before storing the page."""
    result = {}
    for key, allowed in _FIELDS.items():
        value = source.get(key)
        if isinstance(value, bool) or not isinstance(value, allowed):
            continue
        if isinstance(value, str):
            if "://" in value or len(value) > 512:
                continue
        elif isinstance(value, float) and not math.isfinite(value):
            continue
        result[key] = value
    return result


@dataclass
class _AccountState:
    lock: threading.Lock
    attempted: float = float("-inf")
    retrieved_at: str | None = None
    payload: dict | None = None
    error: str | None = None
    page_key: tuple | None = None
    pages: OrderedDict | None = None
    blocked_until: float = 0.0


def _account_state(cloud):
    identity = cloud._username or cloud._email
    if not cloud._auth_token or not identity:
        raise ValueError("Bambu account login is required")
    region = "china" if cloud._region == "China" else "global"
    account_id = hashlib.sha256(f"{region}\0{identity}".encode()).digest()
    with _registry_lock:
        state = _accounts.get(account_id)
        if state is None:
            if len(_accounts) >= _MAX_ACCOUNTS:
                raise ValueError("Cloud history account limit reached")
            state = _accounts[account_id] = _AccountState(threading.Lock())
        return state


def get_task_page(cloud, offset=None, limit=None):
    """Fetch one upstream page at most once per minute per account.

    Concurrent action callers share the request. Failures count against the same
    budget. Existing print-job monitoring retains its own lifecycle and cadence.
    """
    if (offset is None) != (limit is None):
        raise ValueError("Offset and limit must be supplied together")
    if offset is not None and (
        type(offset) is not int
        or not 0 <= offset <= 1000000
        or type(limit) is not int
        or not 1 <= limit <= 100
    ):
        raise ValueError("Invalid page bounds")
    key = (hashlib.sha256(cloud._auth_token.encode()).digest(), offset, limit)
    state = _account_state(cloud)
    with state.lock:
        if state.pages is None:
            state.pages = OrderedDict()
        now = time.monotonic()
        if now < state.blocked_until:
            return None, None, "RateLimited", True
        cached = state.pages.get(key)
        if cached is not None and now - cached[0] < _INTERVAL:
            state.pages.move_to_end(key)
            return deepcopy(cached[1]), cached[2], cached[3], True
        state.attempted = now
        state.page_key = key
        state.payload = None
        state.retrieved_at = None
        state.error = None
        try:
            headers = cloud._get_headers()
            headers["Authorization"] = f"Bearer {cloud._auth_token}"
            kwargs = (
                {} if offset is None else {"params": {"offset": offset, "limit": limit}}
            )
            response = requests.get(
                get_Url(BambuUrl.TASKS, cloud._region),
                headers=headers,
                timeout=(5, 10),
                stream=True,
                allow_redirects=False,
                **kwargs,
            )
            try:
                if response.status_code == 429:
                    state.blocked_until = now + _retry_after(
                        response.headers.get("Retry-After", "")
                    )
                    raise RuntimeError("RateLimited")
                if not 200 <= response.status_code < 300:
                    raise ValueError("Cloud task request rejected")
                size = 0
                chunks = []
                for chunk in response.iter_content(8192):
                    size += len(chunk)
                    if size > _MAX_RESPONSE_BYTES:
                        raise ValueError("Cloud task page is too large")
                    chunks.append(chunk)
                page = json.loads(b"".join(chunks))
            finally:
                response.close()
            if (
                not isinstance(page, dict)
                or not isinstance(page.get("hits"), list)
                or len(page["hits"]) > _MAX_HITS
            ):
                raise ValueError("Invalid cloud task page")
            if limit is not None and len(page["hits"]) > limit:
                raise ValueError("Invalid cloud task page")
            if any(not isinstance(row, dict) for row in page["hits"]):
                raise ValueError("Invalid cloud task row")
            if offset is not None and any(
                not isinstance(row.get("deviceId"), str)
                or not row["deviceId"]
                or len(row["deviceId"]) > 128
                for row in page["hits"]
            ):
                raise ValueError("Invalid cloud task ownership")
            total = page.get("total")
            if isinstance(total, bool) or not isinstance(total, int) or total < 0:
                total = None
            if (
                total is not None
                and page["hits"]
                and total < (offset or 0) + len(page["hits"])
            ):
                raise ValueError("Invalid cloud task total")
            if total is not None and not page["hits"] and (offset or 0) < total:
                raise ValueError("Incomplete cloud task page")
            state.payload = {
                "total": total,
                "hits": [_project_row(row) for row in page["hits"]],
            }
            state.retrieved_at = datetime.now(UTC).isoformat()
        except Exception as exc:
            state.error = (
                "RateLimited"
                if isinstance(exc, RuntimeError) and str(exc) == "RateLimited"
                else type(exc).__name__
            )
        state.pages[key] = (
            now,
            deepcopy(state.payload),
            state.retrieved_at,
            state.error,
        )
        state.pages.move_to_end(key)
        while len(state.pages) > 16:
            state.pages.popitem(last=False)
        return deepcopy(state.payload), state.retrieved_at, state.error, False
