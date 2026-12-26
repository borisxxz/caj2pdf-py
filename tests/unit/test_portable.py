"""Portable ZIP and two-host release checks with small, non-executable fixtures."""

from __future__ import annotations

import hashlib
import runpy
import shutil
from pathlib import Path
from zipfile import ZipFile

import pytest

VERIFY = runpy.run_path(str(Path(__file__).resolve().parents[2] / "packaging/verify_portable.py"))
VERSION = "1.2.3"


def _bundle(directory: Path, *, extra: str = "", omit: str = "") -> Path:
    path = directory / f"caj2pdf-py-{VERSION}-win64-portable.zip"
    with ZipFile(path, "w") as archive:
        for name in (
            "caj2pdf-py.exe",
            "caj2pdf-gui.exe",
            "portable.flag",
            "README.md",
            "USER_GUIDE.md",
            "LICENSE",
            "_internal/python311.dll",
            f"_internal/caj2pdf_py-{VERSION}.dist-info/METADATA",
            extra,
        ):
            if name and name != omit:
                archive.writestr(f"{path.stem}/{name}", b"fixture")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    (directory / "SHA256SUMS.txt").write_bytes(f"{digest}  {path.name}\n".encode())
    return path


def test_portable_two_hosts(tmp_path: Path) -> None:
    source = _bundle(tmp_path)
    copies = []
    for host in ["github", "cnb"]:
        (tmp_path / host).mkdir()
        copies.append(shutil.copyfile(source, tmp_path / host / source.name))
    assert VERIFY["verify"](tmp_path, VERSION, copies).endswith(source.name)
    copies[1].write_bytes(b"another build")
    with pytest.raises(ValueError, match="mirror mismatch"):
        VERIFY["verify"](tmp_path, VERSION, copies)
    with pytest.raises(ValueError, match="independent copy"):
        VERIFY["verify"](tmp_path, VERSION, [source])
    source.write_bytes(b"truncated")
    with pytest.raises(ValueError, match="checksum mismatch"):
        VERIFY["verify"](tmp_path, VERSION, [])


def test_portable_bad_manifest(tmp_path: Path) -> None:
    _bundle(tmp_path)
    manifest = tmp_path / "SHA256SUMS.txt"
    original = manifest.read_bytes()
    with pytest.raises(ValueError, match="exactly one"):
        VERIFY["verify"](tmp_path, "9.9.9", [])
    manifest.write_bytes(original * 2)
    with pytest.raises(ValueError, match="exactly one"):
        VERIFY["verify"](tmp_path, VERSION, [])
    manifest.write_bytes(original.replace(b"\n", b"\r\n"))
    with pytest.raises(ValueError, match="LF"):
        VERIFY["verify"](tmp_path, VERSION, [])


@pytest.mark.parametrize(
    ("extra", "omit", "error"),
    [
        ("../escape", "", "invalid archive path"),
        ("_internal/example.TtF", "", "font or document"),
        ("_internal/sample.HN", "", "font or document"),
        ("_internal/dist-info/direct_url.json", "", "local build metadata"),
        ("PORTABLE.FLAG", "", "duplicate archive entry"),
        ("", "portable.flag", "missing or empty"),
        ("", "caj2pdf-gui.exe", "missing or empty"),
        ("", "_internal/python311.dll", "missing Python runtime"),
    ],
)
def test_portable_inspects_zip_even_if_hash_matches(
    tmp_path: Path, extra: str, omit: str, error: str
) -> None:
    _bundle(tmp_path, extra=extra, omit=omit)
    with pytest.raises(ValueError, match=error):
        VERIFY["verify"](tmp_path, VERSION, [])
