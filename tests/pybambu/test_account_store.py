"""Private durable account rotation journal tests."""

import os
import stat

import pytest
from pybambu.account_refresh import AccountCredentials
from pybambu.account_store import AccountStore, AccountStoreError


def test_crash_pending_blocks_replay_and_new_login_recovers(tmp_path):
    store = AccountStore(tmp_path, "global", "u_123")
    old = AccountCredentials("old", "refresh")
    assert store.establish(old, 100, 200) == 0
    store.begin(0)
    reopened = AccountStore(tmp_path, "global", "u_123")
    assert reopened.read()["refresh_pending"] is True
    with pytest.raises(AccountStoreError):
        reopened.begin(0)
    assert reopened.establish(AccountCredentials("fresh", "new"), 300, 400) == 1
    reopened.begin(1)
    reopened.commit(AccountCredentials("rotated", "newer"), 2, 500, 600)
    state = reopened.read()
    assert state["generation"] == 2 and not state["refresh_pending"]
    assert stat.S_IMODE(os.stat(reopened.root).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(reopened.path).st_mode) == 0o600
    with pytest.raises(AccountStoreError):
        reopened.commit(old, 2, 0, 0)


def test_delayed_old_login_cannot_replace_newer_generation(tmp_path):
    store = AccountStore(tmp_path, "global", "u_123")
    older = AccountCredentials("older", "old-refresh", login_issued_ns=100)
    newer = AccountCredentials("newer", "new-refresh", login_issued_ns=200)
    store.establish(newer, 300, 400)
    with pytest.raises(AccountStoreError, match="newer"):
        store.establish(older, 300, 400)
    assert store.read()["access_token"] == "newer"


def test_expiry_uses_login_response_time_not_later_selection(tmp_path, monkeypatch):
    from pybambu import account_store

    monkeypatch.setattr(account_store, "verify_account_identity", lambda *_: True)
    monkeypatch.setattr(account_store.time, "time", lambda: 900)
    credentials = AccountCredentials(
        "access", "refresh", 300, 600, login_issued_ns=100_000_000_000
    )
    account_store.establish_login(tmp_path, "Other", "u_123", credentials)
    record = AccountStore(tmp_path, "global", "u_123").read()
    assert record["expires_at"] == 400 and record["refresh_expires_at"] == 700
