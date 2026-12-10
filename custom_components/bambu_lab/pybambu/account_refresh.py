# SPDX-License-Identifier: MIT
"""Request-scoped account token rotation; caller owns private persistence.

Protocol reference: Handy 4.4.1 com.bbl.mobile.auth.network.a#a.
The owning account coordinator must share one manager across its entries.
"""

import json
import threading
import time
from dataclasses import dataclass, field

import requests

from .const import BambuUrl
from .utils import get_Url


class AccountRefreshError(ValueError):
    """Sanitized refresh failure; never contains credentials or response data."""


@dataclass(frozen=True)
class AccountCredentials:
    access_token: str = field(repr=False)
    refresh_token: str | None = field(default=None, repr=False)
    expires_in: int | None = None
    refresh_expires_in: int | None = None
    login_issued_ns: int = field(default_factory=time.time_ns, repr=False)


def credentials_from_response(data):
    if not isinstance(data, dict):
        raise AccountRefreshError("invalid account response")
    access = data.get("accessToken")
    refresh = data.get("refreshToken")
    if (
        not isinstance(access, str)
        or not 1 <= len(access) <= 16384
        or (
            refresh is not None
            and (not isinstance(refresh, str) or not 1 <= len(refresh) <= 16384)
        )
    ):
        raise AccountRefreshError("invalid account response")
    durations = []
    for key in ("expiresIn", "refreshExpiresIn"):
        value = data.get(key)
        if value is not None and (
            type(value) is not int or not 0 <= value <= 315360000
        ):
            raise AccountRefreshError("invalid account response")
        durations.append(value)
    return AccountCredentials(access, refresh, *durations)


class AccountTokenManager:
    """Serialize one account's rotations; never replay a potentially spent token.

    `verify_identity(credentials)` must establish the same account as the
    persisted session, including server account identity, and return True.
    `persist(credentials, generation)` must atomically commit private state or
    raise. The caller must reconnect MQTT after a changed generation; no write
    that encountered an expired token is automatically repeated.
    """

    def __init__(
        self,
        region,
        credentials,
        generation,
        persist,
        verify_identity,
        begin,
        *,
        pending=False,
    ):
        if (
            not isinstance(credentials, AccountCredentials)
            or type(generation) is not int
            or generation < 0
            or type(pending) is not bool
            or not callable(persist)
            or not callable(verify_identity)
            or not callable(begin)
        ):
            raise ValueError("invalid account session")
        self._region = region
        self._credentials = credentials
        self._generation = generation
        self._persist = persist
        self._verify_identity = verify_identity
        self._begin = begin
        self._lock = threading.Lock()
        self._uncertain = pending

    def status(self):
        with self._lock:
            return {
                "generation": self._generation,
                "refresh_available": bool(self._credentials.refresh_token),
                "reauth_required": not self._credentials.refresh_token
                or self._uncertain,
                "uncertain": self._uncertain,
            }

    def refresh(self, expected_generation, *, post=None):
        with self._lock:
            if self._uncertain:
                raise AccountRefreshError("account refresh outcome uncertain")
            if expected_generation != self._generation:
                return {
                    "generation": self._generation,
                    "changed": False,
                    "reconnect_required": False,
                }
            old = self._credentials
            if not old.refresh_token:
                raise AccountRefreshError("account reauthentication required")
            url = (
                get_Url(BambuUrl.LOGIN, self._region).removesuffix("/login")
                + "/refreshtoken"
            )
            response = None
            session = None
            try:
                self._begin(self._generation)
                if post is None:
                    session = requests.Session()
                    session.trust_env = False
                    post = session.post
                response = post(
                    url,
                    json={"refreshToken": old.refresh_token},
                    timeout=(5, 10),
                    allow_redirects=False,
                    stream=True,
                )
                if not 200 <= response.status_code < 300:
                    raise AccountRefreshError("account refresh rejected")
                raw = bytearray()
                for chunk in response.iter_content(8192):
                    raw.extend(chunk)
                    if len(raw) > 65536:
                        raise AccountRefreshError("invalid account response")
                data = json.loads(raw)
                replacement = credentials_from_response(data)
                # Handy auth/network/a.java retains the stored refresh token
                # when the successful response omits or nulls that field.
                if replacement.refresh_token is None:
                    replacement = AccountCredentials(
                        replacement.access_token,
                        old.refresh_token,
                        replacement.expires_in,
                        replacement.refresh_expires_in,
                    )
                if self._verify_identity(replacement) is not True:
                    raise AccountRefreshError("account identity changed")
                self._persist(replacement, self._generation + 1)
            except Exception:
                self._uncertain = True
                raise AccountRefreshError(
                    "account refresh failed or outcome uncertain"
                ) from None
            finally:
                if response is not None:
                    response.close()
                if session is not None:
                    session.close()
            self._credentials = replacement
            self._generation += 1
            return {
                "generation": self._generation,
                "changed": True,
                "reconnect_required": True,
            }
