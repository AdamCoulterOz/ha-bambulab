# SPDX-License-Identifier: MIT
"""Checked non-overwriting publication for response-only file actions."""

import hashlib
import os
import uuid
from pathlib import Path

from homeassistant.exceptions import HomeAssistantError


def destination(path, is_allowed_path):
    if (
        not isinstance(path, str)
        or not os.path.isabs(path)
        or "\x00" in path
        or len(path) > 4096
    ):
        raise HomeAssistantError(
            "An allowed absolute destination file path is required"
        )
    target = Path(path)
    if (
        target.name in ("", ".", "..")
        or "/" in target.name
        or target.name != os.path.basename(path)
    ):
        raise HomeAssistantError("Invalid destination file")
    try:
        parent = target.parent.resolve(strict=True)
        if not parent.is_dir() or not is_allowed_path(str(parent / target.name)):
            raise ValueError
        if os.path.lexists(parent / target.name):
            raise HomeAssistantError("Destination already exists")
    except ValueError, OSError:
        raise HomeAssistantError("Destination is not an allowed directory") from None
    return parent, target.name


def publish(parent, name, data, cancelled, current, is_allowed_path):
    """Publish exact verified bytes once without replacing an existing file."""

    def open_parent():
        parts = parent.parts
        current_fd = os.open(parts[0], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for part in parts[1:]:
                next_fd = os.open(
                    part,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                    dir_fd=current_fd,
                )
                os.close(current_fd)
                current_fd = next_fd
            return current_fd
        except BaseException:
            os.close(current_fd)
            raise

    fd = open_parent()
    temp_name = None
    try:
        opened = os.fstat(fd)
        temp_name = ".bambu-remote-" + uuid.uuid4().hex
        temp_fd = os.open(
            temp_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=fd,
        )
        try:
            with os.fdopen(temp_fd, "wb") as out:
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
            verify_fd = open_parent()
            try:
                latest = os.fstat(verify_fd)
                if (
                    cancelled.is_set()
                    or not current()
                    or not is_allowed_path(str(parent / name))
                    or (opened.st_dev, opened.st_ino) != (latest.st_dev, latest.st_ino)
                ):
                    raise HomeAssistantError(
                        "Remote operation cancelled or destination changed"
                    )
            finally:
                os.close(verify_fd)
            os.link(
                temp_name, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False
            )
            try:
                verify_fd = open_parent()
                try:
                    latest = os.fstat(verify_fd)
                    if (
                        cancelled.is_set()
                        or not current()
                        or not is_allowed_path(str(parent / name))
                        or (opened.st_dev, opened.st_ino)
                        != (latest.st_dev, latest.st_ino)
                    ):
                        raise HomeAssistantError(
                            "Remote operation cancelled or destination changed"
                        )
                finally:
                    os.close(verify_fd)
            except BaseException:
                os.unlink(name, dir_fd=fd)
                raise
            os.fsync(fd)
        finally:
            if temp_name:
                os.unlink(temp_name, dir_fd=fd)
        return {
            "file_path": str(parent / name),
            "size_bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        }
    finally:
        os.close(fd)
