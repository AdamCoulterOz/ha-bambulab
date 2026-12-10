# SPDX-License-Identifier: MIT
"""Private account credential rotation journal, independent of printer state."""

import fcntl
import hashlib
import json
import os
import re
import stat
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from .account_identity import access_deadline, verify_account_identity


class AccountStoreError(ValueError):
    """Sanitized account store error."""


def account_identifier(region, username):
    if (
        region not in ("global", "china")
        or not isinstance(username, str)
        or not re.fullmatch(r"u_[0-9]{1,32}", username)
    ):
        raise AccountStoreError("account identity unavailable")
    return hashlib.sha256((region + "\0" + username).encode()).hexdigest()


class AccountStore:
    def __init__(self, storage, region, username):
        self.identity = account_identifier(region, username)
        self.root = Path(storage) / "bambu_lab_accounts"
        self.path = self.root / (self.identity + ".json")
        self.region = region
        self.username = username

    @contextmanager
    def _locked(self):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        s = self.root.lstat()
        if not stat.S_ISDIR(s.st_mode) or s.st_uid != os.geteuid() or s.st_mode & 0o077:
            raise AccountStoreError("private account storage unavailable")
        fd = os.open(
            self.root / (self.identity + ".lock"),
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
            0o600,
        )
        try:
            s = os.fstat(fd)
            if (
                not stat.S_ISREG(s.st_mode)
                or s.st_uid != os.geteuid()
                or s.st_mode & 0o077
            ):
                raise AccountStoreError("private account storage unavailable")
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def _read(self):
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return None
        try:
            s = os.fstat(fd)
            if (
                not stat.S_ISREG(s.st_mode)
                or s.st_uid != os.geteuid()
                or s.st_mode & 0o077
                or s.st_size > 65536
            ):
                raise AccountStoreError("private account storage invalid")
            with os.fdopen(os.dup(fd), "rb") as f:
                data = json.load(f)
        finally:
            os.close(fd)
        if (
            not isinstance(data, dict)
            or data.get("region") != self.region
            or data.get("username") != self.username
            or type(data.get("generation")) is not int
            or data["generation"] < 0
            or type(data.get("refresh_pending")) is not bool
            or not isinstance(data.get("access_token"), str)
            or not data["access_token"]
            or (
                data.get("refresh_token") is not None
                and (
                    not isinstance(data["refresh_token"], str)
                    or not data["refresh_token"]
                )
            )
        ):
            raise AccountStoreError("private account storage invalid")
        return data

    def _write(self, data):
        fd, name = tempfile.mkstemp(prefix=".account-", dir=self.root)
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(data, f, separators=(",", ":"))
                f.flush()
                os.fsync(f.fileno())
            os.replace(name, self.path)
            directory = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            if os.path.exists(name):
                os.unlink(name)

    def read(self):
        with self._locked():
            return self._read()

    def establish(self, credentials, expires_at, refresh_expires_at):
        """Commit a freshly authenticated identity, replacing any uncertain run."""
        with self._locked():
            old = self._read()
            generation = old["generation"] + 1 if old else 0
            if old and credentials.login_issued_ns <= old.get("login_issued_ns", 0):
                raise AccountStoreError("a newer account login already exists")
            record = {
                "region": self.region,
                "username": self.username,
                "generation": generation,
                "refresh_pending": False,
                "access_token": credentials.access_token,
                "refresh_token": credentials.refresh_token,
                "expires_at": expires_at,
                "refresh_expires_at": refresh_expires_at,
                "login_issued_ns": credentials.login_issued_ns,
            }
            self._write(record)
            return generation

    def begin(self, generation):
        """Fsync an exchange intent before the one-time refresh is handed off."""
        with self._locked():
            record = self._read()
            if (
                record is None
                or record["generation"] != generation
                or record["refresh_pending"]
            ):
                raise AccountStoreError("account generation changed or uncertain")
            record["refresh_pending"] = True
            self._write(record)

    def commit(self, credentials, generation, expires_at, refresh_expires_at):
        with self._locked():
            record = self._read()
            if (
                record is None
                or not record["refresh_pending"]
                or record["generation"] + 1 != generation
            ):
                raise AccountStoreError("account generation changed or uncertain")
            record.update(
                generation=generation,
                refresh_pending=False,
                access_token=credentials.access_token,
                refresh_token=credentials.refresh_token,
                expires_at=expires_at,
                refresh_expires_at=refresh_expires_at,
            )
            self._write(record)

    def remove_if_unreferenced(self, referenced_ids):
        """Remove only this local record when no remaining entry refers to it."""
        if self.identity in referenced_ids:
            return False
        with self._locked():
            record = self._read()
            if record is None:
                return False
            if record["refresh_pending"]:
                raise AccountStoreError("account rotation unsettled")
            os.unlink(self.path)
            fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
            return True


def establish_login(storage, region, username, credentials):
    """Verify newly logged-in account and persist its first refresh generation."""
    if credentials is None or not credentials.refresh_token:
        return None
    if not verify_account_identity(
        region, username, credentials.access_token, credentials
    ):
        raise AccountStoreError("account identity verification failed")
    key_region = "china" if region == "China" else "global"
    store = AccountStore(storage, key_region, username)
    now = time.time()
    store.establish(
        credentials,
        access_deadline(credentials, now),
        credentials.login_issued_ns / 1e9 + credentials.refresh_expires_in
        if credentials.refresh_expires_in is not None
        else None,
    )
    return store.identity
