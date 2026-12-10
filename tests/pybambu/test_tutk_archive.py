import io
import stat
import zipfile

import pytest

from custom_components.bambu_lab.pybambu.tutk_direct.archive import (
    inspect_remote_archive,
)


def make_zip(name, data=b"preview", *, symlink=False):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        info = zipfile.ZipInfo(name)
        if symlink:
            info.create_system = 3
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
        archive.writestr(info, data)
    return out.getvalue()


def test_lists_and_extracts_exact_member():
    data = make_zip("Metadata/plate_1.png")
    assert inspect_remote_archive(data)["entries"] == ["Metadata/plate_1.png"]
    assert inspect_remote_archive(data, "Metadata/plate_1.png")["bytes"] == b"preview"
    with pytest.raises(ValueError):
        inspect_remote_archive(data, "Metadata/other.png")


@pytest.mark.parametrize(
    "name,symlink",
    [
        ("../outside", False),
        ("/absolute", False),
        ("C:/outside", False),
        ("bad\x7fname", False),
        ("x\\y", False),
        ("link", True),
    ],
)
def test_rejects_unsafe_members(name, symlink):
    with pytest.raises(ValueError):
        inspect_remote_archive(make_zip(name, symlink=symlink))


def test_rejects_oversized_uncompressed_member():
    with pytest.raises(ValueError):
        inspect_remote_archive(make_zip("huge", b"x" * (8 * 1024 * 1024 + 1)))
