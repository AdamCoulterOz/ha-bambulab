"""Synthetic bounded projection tests; no network or printer operations."""

import hashlib
import io
import struct
import xml.etree.ElementTree as ET
import zipfile
import zlib

import pytest
from pybambu.cloud_project_media import (
    CloudProjectMediaError,
    build_cloud_project_media,
)


def png(pixel):
    def chunk(kind, data):
        return (
            struct.pack(">I", len(data))
            + kind
            + data
            + struct.pack(">I", zlib.crc32(kind + data))
        )

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(b"\0" + pixel))
        + chunk(b"IEND", b"")
    )


def project(change=None):
    parts = {
        "[Content_Types].xml": b'<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>',
        "3D/3dmodel.model": b'<model xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06" requiredextensions="p"><metadata name="Application">fixture</metadata><resources><object id="1"/></resources><build><item objectid="1"/></build></model>',
        "Metadata/project_settings.config": b'{"printer":"fixture"}',
        "Metadata/model_settings.config": b'<config><object id="1"/><plate><metadata key="plater_id" value="1"/><metadata key="thumbnail_file" value="Metadata/plate_1.png"/></plate><plate><metadata key="plater_id" value="2"/><metadata key="thumbnail_file" value="Metadata/plate_2.png"/><metadata key="gcode_file" value="Metadata/plate_2.gcode"/><model_instance/></plate></config>',
        "Metadata/slice_info.config": b'<config><header/><plate><metadata key="index" value="1"/></plate><plate><metadata key="index" value="2"/></plate></config>',
        "Metadata/plate_1.png": png(b"\xff\x00\x00\xff"),
        "Metadata/plate_1_small.png": png(b"\xff\x00\x00\xff"),
        "Metadata/plate_2.png": png(b"\x00\xff\x00\xff"),
        "Metadata/plate_2_small.png": png(b"\x00\xff\x00\xff"),
        "Metadata/plate_2.gcode": b"G1 X1",
    }
    if change:
        change(parts)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as z:
        for name, value in parts.items():
            z.writestr(name, value)
    return buffer.getvalue(), parts


def build(data):
    return build_cloud_project_media(data, 2, hashlib.sha256(data).hexdigest())


def test_selected_plate_projection_preserves_exact_images_and_drops_geometry():
    data, parts = project()
    result = build(data)
    assert result["sha256"] == hashlib.sha256(result["config3mf"]).hexdigest()
    with zipfile.ZipFile(io.BytesIO(result["config3mf"])) as z:
        assert z.read("Metadata/plate_2.png") == parts["Metadata/plate_2.png"]
        assert (
            z.read("Metadata/plate_2_small.png") == parts["Metadata/plate_2_small.png"]
        )
        assert (
            "Metadata/plate_1.png" not in z.namelist()
            and "Metadata/plate_2.gcode" not in z.namelist()
        )
        rels = z.read("_rels/.rels")
        assert (
            b"plate_2.png" in rels
            and b"plate_2_small.png" in rels
            and b"plate_1.png" not in rels
        )
        model = ET.fromstring(z.read("3D/3dmodel.model"))
        ns = {"m": "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"}
        assert (
            len(model.find("m:resources", ns)) == 0
            and len(model.find("m:build", ns)) == 0
        )
        config = ET.fromstring(z.read("Metadata/model_settings.config"))
        assert len(config.findall("plate")) == 1 and not config.findall(
            ".//model_instance"
        )
        assert not [
            m for m in config.findall(".//metadata") if m.get("key") == "gcode_file"
        ]
        sliced = ET.fromstring(z.read("Metadata/slice_info.config"))
        assert [
            m.get("value")
            for m in sliced.findall("plate/metadata")
            if m.get("key") == "index"
        ] == ["2"]


@pytest.mark.parametrize(
    "change",
    [
        lambda p: p.pop("Metadata/plate_2.png"),
        lambda p: p.update({"Metadata/plate_2.png": b"bad PNG"}),
        lambda p: p.update(
            {
                "Metadata/slice_info.config": b'<!DOCTYPE config [<!ENTITY x "bad">]><config/>'
            }
        ),
        lambda p: p.update({"metadata/PLATE_2.png": b"alias"}),
    ],
)
def test_invalid_inputs_fail_without_placeholder(change):
    data, _ = project(change)
    with pytest.raises(CloudProjectMediaError):
        build(data)


def test_wrong_snapshot_hash_fails():
    data, _ = project()
    with pytest.raises(CloudProjectMediaError):
        build_cloud_project_media(data, 2, "0" * 64)


def test_png_with_oversized_inflated_pixels_is_rejected():
    def chunk(kind, value):
        return (
            struct.pack(">I", len(value))
            + kind
            + value
            + struct.pack(">I", zlib.crc32(kind + value))
        )

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0)
    bomb = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(bytes(10_000)))
        + chunk(b"IEND", b"")
    )
    data, _ = project(lambda p: p.update({"Metadata/plate_2.png": bomb}))
    with pytest.raises(CloudProjectMediaError):
        build(data)
