"""Private account credential rotation and failure semantics."""

import json
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest
from pybambu.account_refresh import (
    AccountCredentials,
    AccountRefreshError,
    AccountTokenManager,
    credentials_from_response,
)


class Response:
    status_code = 200
    closed = False

    def iter_content(self, _):
        yield json.dumps(
            {
                "accessToken": "new-access",
                "refreshToken": "new-refresh",
                "expiresIn": 3600,
            }
        ).encode()

    def close(self):
        self.closed = True


def test_rotating_tokens_persist_once_for_simultaneous_callers():
    saved = []
    response = Response()
    post = Mock(return_value=response)
    manager = AccountTokenManager(
        "Other",
        AccountCredentials("old-access", "old-refresh"),
        7,
        lambda credentials, generation: saved.append((credentials, generation)),
        lambda _: True,
        lambda _: None,
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: manager.refresh(7, post=post), range(2)))
    assert post.call_count == 1 and response.closed
    assert sorted(x["changed"] for x in results) == [False, True]
    assert saved[0][0].refresh_token == "new-refresh" and saved[0][1] == 8
    assert (
        post.call_args.args[0]
        == "https://api.bambulab.com/v1/user-service/user/refreshtoken"
    )
    assert post.call_args.kwargs["json"] == {"refreshToken": "old-refresh"}
    assert "new-access" not in repr(saved[0][0]) and "new-refresh" not in repr(
        saved[0][0]
    )


def test_legacy_and_uncertain_persistence_never_retry():
    legacy = AccountTokenManager(
        "Other",
        AccountCredentials("existing"),
        0,
        lambda *_: None,
        lambda _: True,
        lambda _: None,
    )
    assert legacy.status()["reauth_required"]
    with pytest.raises(AccountRefreshError, match="reauthentication"):
        legacy.refresh(0)
    post = Mock(return_value=Response())

    def fail(*_):
        raise OSError("private information")

    manager = AccountTokenManager(
        "China",
        AccountCredentials("access", "refresh"),
        0,
        fail,
        lambda _: True,
        lambda _: None,
    )
    with pytest.raises(AccountRefreshError) as e:
        manager.refresh(0, post=post)
    assert "private information" not in str(e.value) and manager.status()["uncertain"]
    with pytest.raises(AccountRefreshError, match="uncertain"):
        manager.refresh(0, post=post)
    assert post.call_count == 1
    assert post.call_args.args[0].startswith("https://api.bambulab.cn/")


def test_account_mismatch_never_persists_or_retries():
    persist = Mock()
    post = Mock(return_value=Response())
    manager = AccountTokenManager(
        "Other",
        AccountCredentials("access", "refresh"),
        1,
        persist,
        lambda _: False,
        lambda _: None,
    )
    with pytest.raises(AccountRefreshError):
        manager.refresh(1, post=post)
    assert not persist.called and manager.status()["uncertain"]


def test_handy_successful_omitted_refresh_retains_stored_token():
    class NoReplacement(Response):
        def iter_content(self, _):
            yield b'{"accessToken":"new-access","refreshToken":null}'

    saved = []
    manager = AccountTokenManager(
        "Other",
        AccountCredentials("old", "possibly-consumed"),
        0,
        lambda c, g: saved.append(c),
        lambda _: True,
        lambda _: None,
    )
    manager.refresh(0, post=Mock(return_value=NoReplacement()))
    assert (
        saved[0].refresh_token == "possibly-consumed"
        and not manager.status()["reauth_required"]
    )


def test_login_response_accepts_absent_refresh_and_validates():
    assert credentials_from_response({"accessToken": "a"}).refresh_token is None
    with pytest.raises(AccountRefreshError):
        credentials_from_response({"accessToken": "a", "refreshToken": ""})


def test_password_login_capture_is_private_and_consumed_once(monkeypatch):
    from pybambu.bambu_cloud import BambuCloud

    client = BambuCloud("Other", "user", "", "")
    client._password = "fixture"
    monkeypatch.setattr(
        client,
        "_post",
        lambda *_args, **_kwargs: type(
            "Reply",
            (),
            {
                "status_code": 200,
                "json": lambda self: {
                    "accessToken": "access",
                    "refreshToken": "secret_fixture_token",
                    "expiresIn": 300,
                },
            },
        )(),
    )
    assert client._get_authentication_token() == "access"
    material = client.take_login_credentials()
    assert (
        material.refresh_token == "secret_fixture_token" and material.expires_in == 300
    )
    assert (
        "secret_fixture_token" not in repr(material)
        and client.take_login_credentials() is None
    )
