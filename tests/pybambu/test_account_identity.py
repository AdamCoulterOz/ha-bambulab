"""Authenticated account continuity must agree with JWT and server UID."""

import base64
import json
from unittest.mock import Mock

from pybambu.account_identity import access_deadline, verify_account_identity
from pybambu.account_refresh import AccountCredentials


def jwt(claims):
    b = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return "x." + b + ".x"


class Response:
    status_code = 200

    def iter_content(self, _):
        yield b'{"uid":123}'

    def close(self):
        pass


def test_requires_same_subject_username_and_authenticated_server_uid():
    old = jwt({"username": "u_123", "sub": "account"})
    new = AccountCredentials(jwt({"username": "u_123", "sub": "account"}), "refresh")
    get = Mock(return_value=Response())
    assert verify_account_identity("Other", "u_123", old, new, get=get)
    bad = AccountCredentials(jwt({"username": "u_123", "sub": "other"}), "refresh")
    assert (
        not verify_account_identity("Other", "u_123", old, bad, get=get)
        and get.call_count == 1
    )
    assert (
        not verify_account_identity("Other", "u_124", old, new, get=get)
        and get.call_count == 1
    )


def test_deadline_uses_first_valid_jwt_or_response_expiry():
    assert (
        access_deadline(
            AccountCredentials(
                jwt({"exp": 150}), expires_in=80, login_issued_ns=100_000_000_000
            ),
            now=100,
        )
        == 150
    )
    assert (
        access_deadline(
            AccountCredentials(
                "opaque", expires_in=80, login_issued_ns=100_000_000_000
            ),
            now=100,
        )
        == 180
    )
    assert access_deadline(AccountCredentials("opaque"), now=100) is None


def test_opaque_credentials_require_matching_authenticated_uid():
    credentials = AccountCredentials("opaque-access", "refresh")
    get = Mock(return_value=Response())
    assert verify_account_identity("Other", "u_123", "opaque-old", credentials, get=get)
    assert get.call_count == 1

    class Wrong(Response):
        def iter_content(self, _):
            yield b'{"uid":124}'

    class Missing(Response):
        def iter_content(self, _):
            yield b"{}"

    assert not verify_account_identity(
        "Other", "u_123", "opaque-old", credentials, get=Mock(return_value=Wrong())
    )
    assert not verify_account_identity(
        "Other", "u_123", "opaque-old", credentials, get=Mock(return_value=Missing())
    )
    assert not verify_account_identity(
        "Other", "u_123", "opaque-old", credentials, get=Mock(side_effect=OSError())
    )


def test_parseable_jwt_conflicts_are_not_treated_as_opaque():
    get = Mock(return_value=Response())
    old = jwt({"username": "u_123", "sub": "correct"})
    for claims in (
        {"username": "u_124", "sub": "correct"},
        {"username": "u_123", "sub": "wrong"},
        {"sub": "correct"},
    ):
        assert not verify_account_identity(
            "Other", "u_123", old, AccountCredentials(jwt(claims), "refresh"), get=get
        )
    assert get.call_count == 0
