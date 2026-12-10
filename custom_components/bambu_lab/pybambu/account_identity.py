# SPDX-License-Identifier: MIT
"""Verify a refreshed token belongs to the previously selected cloud account."""

import base64
import json
import re
import time

import requests

from .const import BambuUrl
from .utils import get_Url


def _claims(token):
    try:
        pieces = token.split(".")
        if len(pieces) != 3 or len(pieces[1]) > 16384:
            return None
        value = json.loads(
            base64.urlsafe_b64decode(pieces[1] + "=" * ((-len(pieces[1])) % 4))
        )
        return value if isinstance(value, dict) else None
    except ValueError, TypeError, UnicodeError:
        return None


def access_deadline(credentials, now=None):
    """Use the earlier valid server duration or JWT expiry, when supplied."""
    now = time.time() if now is None else now
    values = []
    if credentials.expires_in is not None:
        values.append(credentials.login_issued_ns / 1e9 + credentials.expires_in)
    claims = _claims(credentials.access_token)
    exp = claims.get("exp") if claims else None
    if type(exp) in (int, float) and 0 < exp < now + 315360000:
        values.append(exp)
    return min(values) if values else None


def verify_account_identity(region, username, previous_token, credentials, *, get=None):
    """Bind JWT username (and stable subject if present) to server preference UID.

    JWT claims alone are not trusted as identity: server UID is authenticated
    over a fixed HTTPS endpoint using the newly issued access token.
    """
    if not isinstance(username, str) or not re.fullmatch(r"u_[0-9]{1,32}", username):
        return False
    new = _claims(credentials.access_token)
    old = _claims(previous_token)
    if new is not None and new.get("username") != username:
        return False
    if old and old.get("username") not in (None, username):
        return False
    if (
        old
        and old.get("sub") is not None
        and new is not None
        and new.get("sub") != old["sub"]
    ):
        return False
    response = None
    session = None
    try:
        if get is None:
            session = requests.Session()
            session.trust_env = False
            get = session.get
        response = get(
            get_Url(BambuUrl.PREFERENCE, region),
            headers={"Authorization": "Bearer " + credentials.access_token},
            timeout=(5, 10),
            allow_redirects=False,
            stream=True,
        )
        if response.status_code != 200:
            return False
        raw = bytearray()
        for part in response.iter_content(8192):
            raw.extend(part)
            if len(raw) > 65536:
                return False
        data = json.loads(raw)
        uid = data.get("uid") if isinstance(data, dict) else None
        return (
            not isinstance(uid, bool)
            and isinstance(uid, (str, int))
            and str(uid) == username[2:]
        )
    except Exception:
        return False
    finally:
        if response is not None:
            response.close()
        if session is not None:
            session.close()
