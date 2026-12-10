# SPDX-License-Identifier: MIT
"""Source-derived selected-plate config 3MF candidate, not a cover receipt.

BambuStudio 8e524a39d4c4cd0541801c1c46d2f77debb0bf1d:
GUI/Plater.cpp export_config_3mf and Format/bbs_3mf.cpp exporter.
Call with the exact immutable bytes and SHA-256 already inspected for print.
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import stat
import struct
import xml.etree.ElementTree as ET
import zipfile
import zlib

MAX_ARCHIVE = 256 * 1024 * 1024
MAX_ENTRY = 256 * 1024 * 1024
MAX_TOTAL = 512 * 1024 * 1024
MAX_XML = 2 * 1024 * 1024
MAX_PNG = 2 * 1024 * 1024
MAX_OUTPUT = 8 * 1024 * 1024


class CloudProjectMediaError(ValueError):
    """Missing, ambiguous, unsafe or mismatched selected-plate material."""


def _invalid():
    raise CloudProjectMediaError(
        "Cloud project configuration requires a bounded, unambiguous selected-plate preview and metadata."
    )


def _xml(data):
    if (
        not data
        or len(data) > MAX_XML
        or b"\0" in data
        or re.search(rb"<!\s*(?:DOCTYPE|ENTITY)", data, re.I)
    ):
        _invalid()
    try:
        data.decode("utf-8", errors="strict")
        return ET.fromstring(data)
    except ET.ParseError, UnicodeError:
        _invalid()


def _png(data):
    if len(data) < 57 or len(data) > MAX_PNG or data[:8] != b"\x89PNG\r\n\x1a\n":
        _invalid()
    p, width, height, bpp, header, end, chunks = 8, 0, 0, 0, False, False, []
    while p + 12 <= len(data):
        length = struct.unpack_from(">I", data, p)[0]
        if length > MAX_PNG or p + 12 + length > len(data):
            _invalid()
        kind, chunk = data[p + 4 : p + 8], data[p + 8 : p + 8 + length]
        if (
            zlib.crc32(kind + chunk)
            != struct.unpack_from(">I", data, p + 8 + length)[0]
        ):
            _invalid()
        if kind == b"IHDR":
            if header or p != 8 or length != 13:
                _invalid()
            header = True
            width, height, depth, color, compression, filtering, interlace = (
                struct.unpack(">IIBBBBB", chunk)
            )
            bpp = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(color, 0)
            if (
                not width
                or not height
                or width > 4096
                or height > 4096
                or depth != 8
                or not bpp
                or compression
                or filtering
                or interlace
            ):
                _invalid()
        if kind == b"IDAT":
            if not header or end:
                _invalid()
            chunks.append(chunk)
        if kind == b"IEND":
            if length or not chunks:
                _invalid()
            p += 12 + length
            end = True
            break
        p += 12 + length
    if not end or p != len(data):
        _invalid()
    row = width * bpp + 1
    expected = row * height
    if expected > 64 * 1024 * 1024:
        _invalid()
    try:
        decoder = zlib.decompressobj()
        raw = decoder.decompress(b"".join(chunks), expected + 1)
        if (
            len(raw) != expected
            or not decoder.eof
            or decoder.unused_data
            or decoder.unconsumed_tail
        ):
            _invalid()
    except zlib.error:
        _invalid()
    if any(raw[y * row] > 4 for y in range(height)):
        _invalid()


def _selected(root, key, plate):
    found = [
        p
        for p in root.findall("plate")
        if any(
            m.get("key") == key and m.get("value") == str(plate)
            for m in p.findall("metadata")
        )
    ]
    if (
        len(found) != 1
        or sum(m.get("key") == key for m in found[0].findall("metadata")) != 1
    ):
        _invalid()
    return found[0]


def build_cloud_project_media(snapshot: bytes, plate: int, expected_sha256: str):
    """Return config bytes/hash for selected 1-based plate; no cloud I/O."""
    if (
        not isinstance(snapshot, bytes)
        or not 0 < len(snapshot) <= MAX_ARCHIVE
        or type(plate) is not int
        or not 1 <= plate <= 999
        or not isinstance(expected_sha256, str)
        or not re.fullmatch(r"[a-f0-9]{64}", expected_sha256)
        or hashlib.sha256(snapshot).hexdigest() != expected_sha256
    ):
        _invalid()
    try:
        with zipfile.ZipFile(io.BytesIO(snapshot)) as source:
            infos = source.infolist()
            if not 0 < len(infos) <= 4096:
                _invalid()
            names, total = {}, 0
            for info in infos:
                name = info.filename
                canonical = name.rstrip("/")
                parts = canonical.split("/")
                if (
                    not canonical
                    or "\\" in name
                    or name.startswith("/")
                    or any(part in ("", ".", "..") for part in parts)
                    or re.match(r"^[A-Za-z]:", name)
                    or canonical.casefold() in names
                    or info.flag_bits & 1
                    or stat.S_ISLNK(info.external_attr >> 16)
                    or info.file_size > MAX_ENTRY
                ):
                    _invalid()
                # Reject Unicode path overrides and ZIP64 rather than accepting path aliases.
                extra = info.extra
                at = 0
                while at < len(extra):
                    if at + 4 > len(extra):
                        _invalid()
                    kind, length = struct.unpack_from("<HH", extra, at)
                    at += 4
                    if at + length > len(extra) or kind in (0x7075, 0x0001):
                        _invalid()
                    at += length
                total += info.file_size
                if total > MAX_TOTAL:
                    _invalid()
                names[canonical.casefold()] = info
            for name in names:
                parts = name.split("/")
                for i in range(1, len(parts)):
                    parent = names.get("/".join(parts[:i]))
                    if parent is not None and not parent.is_dir():
                        _invalid()

            def read(name, limit):
                entry = names.get(name.casefold())
                if (
                    entry is None
                    or entry.filename != name
                    or entry.is_dir()
                    or not 0 < entry.file_size <= limit
                ):
                    _invalid()
                with source.open(entry) as stream:
                    value = stream.read(limit + 1)
                if len(value) != entry.file_size or len(value) > limit:
                    _invalid()
                return value

            images = {}
            for name in (
                f"Metadata/plate_{plate}.png",
                f"Metadata/plate_{plate}_small.png",
            ):
                images[name] = read(name, MAX_PNG)
                _png(images[name])
            for name in (
                f"Metadata/plate_no_light_{plate}.png",
                f"Metadata/top_{plate}.png",
                f"Metadata/pick_{plate}.png",
            ):
                if name.casefold() in names:
                    images[name] = read(name, MAX_PNG)
                    _png(images[name])
            types = read("[Content_Types].xml", MAX_XML)
            if (
                _xml(types).tag
                != "{http://schemas.openxmlformats.org/package/2006/content-types}Types"
            ):
                _invalid()
            bbox_name = f"Metadata/plate_{plate}.json"
            bbox = None
            if bbox_name.casefold() in names:
                bbox = read(bbox_name, MAX_XML)
                if not isinstance(json.loads(bbox), dict):
                    _invalid()
            settings = read("Metadata/project_settings.config", MAX_XML)
            if not isinstance(json.loads(settings), dict):
                _invalid()
            model = _xml(read("3D/3dmodel.model", MAX_XML))
            ns = "{http://schemas.microsoft.com/3dmanufacturing/core/2015/02}"
            resources = model.findall(ns + "resources")
            builds = model.findall(ns + "build")
            if len(resources) != 1 or len(builds) != 1:
                _invalid()
            resources[0].clear()
            builds[0].clear()
            required = model.get("requiredextensions", "").split()
            if any(value != "p" for value in required):
                _invalid()
            if "p" in required:
                model.set(
                    "xmlns:p",
                    "http://schemas.microsoft.com/3dmanufacturing/production/2015/06",
                )
            model.set("xmlns:BambuStudio", "http://schemas.bambulab.com/package/2021")
            config = _xml(read("Metadata/model_settings.config", MAX_XML))
            chosen = _selected(config, "plater_id", plate)
            refs = {
                "thumbnail_file": f"Metadata/plate_{plate}.png",
                "thumbnail_no_light_file": f"Metadata/plate_no_light_{plate}.png",
                "top_file": f"Metadata/top_{plate}.png",
                "pick_file": f"Metadata/pick_{plate}.png",
            }
            for key, name in refs.items():
                matches = [m for m in chosen.findall("metadata") if m.get("key") == key]
                if (
                    len(matches) > 1
                    or (key == "thumbnail_file" and len(matches) != 1)
                    or (
                        matches
                        and (matches[0].get("value") != name or name not in images)
                    )
                ):
                    _invalid()
            for child in list(config):
                if child is not chosen:
                    config.remove(child)
            for child in list(chosen):
                if child.tag == "model_instance" or (
                    child.tag == "metadata" and child.get("key") == "gcode_file"
                ):
                    chosen.remove(child)
            slice_info = _xml(read("Metadata/slice_info.config", MAX_XML))
            selected = _selected(slice_info, "index", plate)
            for child in list(slice_info):
                if child.tag == "plate" and child is not selected:
                    slice_info.remove(child)
            image = f"/Metadata/plate_{plate}.png"
            small = f"/Metadata/plate_{plate}_small.png"
            rels = f'''<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Target="/3D/3dmodel.model" Id="rel-1" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/><Relationship Target="{image}" Id="rel-2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/thumbnail"/><Relationship Target="{image}" Id="rel-4" Type="http://schemas.bambulab.com/package/2021/cover-thumbnail-middle"/><Relationship Target="{small}" Id="rel-5" Type="http://schemas.bambulab.com/package/2021/cover-thumbnail-small"/></Relationships>'''
            output = io.BytesIO()
            with zipfile.ZipFile(
                output, "w", compression=zipfile.ZIP_DEFLATED
            ) as result:
                result.writestr("[Content_Types].xml", types)
                if bbox is not None:
                    result.writestr(bbox_name, bbox)
                result.writestr(
                    "3D/3dmodel.model",
                    ET.tostring(model, encoding="utf-8", xml_declaration=True),
                )
                result.writestr("Metadata/project_settings.config", settings)
                result.writestr(
                    "Metadata/model_settings.config",
                    ET.tostring(config, encoding="utf-8", xml_declaration=True),
                )
                result.writestr(
                    "Metadata/slice_info.config",
                    ET.tostring(slice_info, encoding="utf-8", xml_declaration=True),
                )
                result.writestr("_rels/.rels", rels)
                for name, value in images.items():
                    result.writestr(name, value)
            data = output.getvalue()
            if len(data) > MAX_OUTPUT:
                _invalid()
            return {
                "config3mf": data,
                "sha256": hashlib.sha256(data).hexdigest(),
                "plate": plate,
            }
    except CloudProjectMediaError:
        raise
    except (
        ValueError,
        TypeError,
        OSError,
        OverflowError,
        zipfile.BadZipFile,
        RuntimeError,
        NotImplementedError,
        zlib.error,
        struct.error,
    ):
        _invalid()
