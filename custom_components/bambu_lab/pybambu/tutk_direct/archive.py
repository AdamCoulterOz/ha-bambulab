# SPDX-License-Identifier: MIT
"""Bounded archive inspection of an already checksum-verified download."""

import io
import re
import stat
import zipfile

MAX_ARCHIVE = 16 * 1024 * 1024
MAX_EXPANDED = 32 * 1024 * 1024
MAX_MEMBER = 8 * 1024 * 1024
MAX_ENTRIES = 2048


def inspect_remote_archive(data, member=None):
    if not isinstance(data, bytes) or len(data) > MAX_ARCHIVE:
        raise ValueError("Invalid or oversized remote archive")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            infos = archive.infolist()
            if len(infos) > MAX_ENTRIES:
                raise ValueError("Too many entries")
            names = set()
            total = 0
            entries = []
            for info in infos:
                name = info.filename
                parts = name.rstrip("/").split("/")
                mode = info.external_attr >> 16
                if (
                    not name
                    or name != info.orig_filename
                    or "\\" in name
                    or re.search(r"[\x00-\x1f\x7f]", name)
                    or re.match(r"^[A-Za-z]:", name)
                    or any(p in ("", ".", "..") for p in parts)
                    or name.casefold() in names
                    or stat.S_ISLNK(mode)
                    or info.flag_bits & 1
                    or info.file_size > MAX_MEMBER
                ):
                    raise ValueError("Unsafe archive member")
                names.add(name.casefold())
                total += info.file_size
                if total > MAX_EXPANDED:
                    raise ValueError("Archive expands too far")
                if not info.is_dir():
                    entries.append(name)
            if member is None:
                return {"entries": entries}
            if not isinstance(member, str) or member not in entries:
                raise ValueError("Unknown archive member")
            with archive.open(member) as stream:
                content = stream.read(MAX_MEMBER + 1)
            if len(content) > MAX_MEMBER:
                raise ValueError("Archive member expands too far")
            return {"entries": entries, "bytes": content}
    except (zipfile.BadZipFile, EOFError, RuntimeError, OSError) as exc:
        raise ValueError("Invalid remote archive") from exc
