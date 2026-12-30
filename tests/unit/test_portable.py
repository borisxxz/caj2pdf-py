"""Portable ZIP and two-host release checks with small, non-executable fixtures."""

from __future__ import annotations

import hashlib
import re
import runpy
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from zipfile import ZipFile

import pytest

ROOT = Path(__file__).resolve().parents[2]
VERIFY = runpy.run_path(str(ROOT / "packaging/verify_portable.py"))
VERSION = "1.2.3"
METADATA_PATH = f"_internal/caj2pdf_py-{VERSION}.dist-info/METADATA"
METADATA = f"Metadata-Version: 2.4\nName: caj2pdf-py\nVersion: {VERSION}\n\n".encode()


def _bundle(
    directory: Path, *, extra: str = "", omit: str = "", metadata: bytes = METADATA
) -> Path:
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
            METADATA_PATH,
            extra,
        ):
            if name and name != omit:
                content = metadata if name == METADATA_PATH else b"fixture"
                archive.writestr(f"{path.stem}/{name}", content)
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
        ("_internal/caj2pdf_py-0.1.0.dist-info/METADATA", "", "unexpected application metadata"),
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


@pytest.mark.parametrize(
    "metadata",
    [
        METADATA.replace(b"1.2.3", b"1.2.2"),
        METADATA.replace(b"caj2pdf-py", b"unrelated"),
        METADATA.replace(b"Name: caj2pdf-py\n", b""),
        METADATA.replace(b"Version: 1.2.3\n", b""),
        b"Version: 1.2.2\n" + METADATA,
        b"Name: unrelated\n" + METADATA,
    ],
)
def test_portable_rejects_wrong_or_ambiguous_internal_identity(
    tmp_path: Path, metadata: bytes
) -> None:
    _bundle(tmp_path, metadata=metadata)
    with pytest.raises(ValueError, match="application metadata"):
        VERIFY["verify"](tmp_path, VERSION, [])


def test_release_version_matches_lock_installer_and_downloads() -> None:
    def read(name: str) -> str:
        return (ROOT / name).read_text(encoding="utf-8")

    project = tomllib.loads(read("pyproject.toml"))["project"]
    name, version = project["name"], project["version"]
    packages = tomllib.loads(read("uv.lock"))["package"]
    assert [p["version"] for p in packages if p["name"] == name] == [version]
    installer = read("packaging/caj2pdf.iss")
    defaults = re.findall(r'^\s*#define MyAppVersion "([^"]+)"', installer, re.M)
    assert defaults == [version]
    for field in ("Version", "TextVersion", "ProductVersion", "ProductTextVersion"):
        assert re.findall(rf"^VersionInfo{field}=(.*)$", installer, re.M) == ["{#MyAppVersion}"]
    assert f"## [{version}] -" in read("CHANGELOG.md")
    assert f"/releases/tag/v{version}" in read("docs/RELEASE.md")
    workflow = read(".github/workflows/release.yml")
    body = workflow.split("          body: |", 1)[1].split("          files: |", 1)[0]
    assert f"## v{version} " in body
    portable = f"{name}-{version}-win64-portable.zip"
    for page in ("README.md", "docs/USER_GUIDE.md"):
        text = read(page)
        assert f"/releases/tag/v{version}" in text
        assert f"/releases/download/v{version}/{portable}" in text
        assert f"Get-FileHash .\\{portable} -Algorithm SHA256" in text


@pytest.mark.skipif(sys.platform != "win32", reason="Windows installer version resources")
def test_installer_checks_text_and_numeric_versions_without_executing_setup() -> None:
    # Inno pads the text fields with spaces. The published 0.1.4 installer
    # had a blank FileVersion and zero numeric fields despite correct product text.
    probe = r"""
    $ErrorActionPreference = 'Stop'
    $checker = '.\packaging\verify_installer_version.ps1'
    $info = [pscustomobject]@{
        FileVersion = '1.2.3   '; ProductVersion = '1.2.3   '
        FileMajorPart = 1; FileMinorPart = 2; FileBuildPart = 3; FilePrivatePart = 0
        ProductMajorPart = 1; ProductMinorPart = 2; ProductBuildPart = 3; ProductPrivatePart = 0
    }
    & $checker -VersionInfo $info -ExpectedVersion '1.2.3'
    foreach ($key in 'FileVersion', 'ProductVersion', 'FileBuildPart', 'ProductPrivatePart') {
        $bad = $info.psobject.Copy()
        $bad.$key = if ($key -eq 'FileVersion') { '   ' } else { '9' }
        try { & $checker -VersionInfo $bad -ExpectedVersion '1.2.3' }
        catch {
            if ($_.Exception.Message -notlike 'Installer * version mismatch:*') { throw }
            continue
        }
        throw "Accepted wrong $key"
    }
    exit 0
    """
    subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            probe,
        ],
        cwd=ROOT,
        timeout=30,
        check=True,
    )


def test_mismatched_release_tag_fails_before_reading_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["verify_portable.py", "--dist", str(tmp_path), "--tag", "v0"])
    with pytest.raises(SystemExit) as error:
        VERIFY["main"]()
    assert error.value.code == 2
    assert "release tag must be v" in capsys.readouterr().err


@pytest.mark.skipif(sys.platform != "linux", reason="Release publisher runs on Ubuntu")
def test_publish_gate_checks_exact_pair_and_manifest(tmp_path: Path) -> None:
    workflow = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    after = workflow.split("working-directory: dist\n        run: |\n")[1]
    gate = after.split("\n      - name:")[0]
    dist = tmp_path / "dist"
    dist.mkdir()
    portable = dist / f"caj2pdf-py-{VERSION}-win64-portable.zip"
    setup = dist / f"caj2pdf-py-{VERSION}-win64-setup.exe"
    manifest = dist / "SHA256SUMS.txt"
    portable.write_bytes(b"zip fixture")
    setup.write_bytes(b"installer fixture")
    lines = [f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.name}\n" for p in (setup, portable)]
    manifest.write_text("".join(lines), encoding="ascii")

    def accepts(tag: str = f"v{VERSION}") -> bool:
        return subprocess.run(
            ["bash", "-c", gate],
            env={"RUNNER_TEMP": str(tmp_path), "GITHUB_REF_NAME": tag},
            cwd=dist,
            timeout=10,
        ).returncode == 0

    assert accepts()
    assert not accepts("v1.2.4")
    assert not accepts("v1.2.3/extra")
    extra = dist / ".unexpected"
    extra.touch()
    assert not accepts()
    extra.unlink()
    setup.write_bytes(b"corrupt")
    assert not accepts()
    setup.write_bytes(b"installer fixture")
    portable.write_bytes(b"corrupt")
    assert not accepts()
    portable.write_bytes(b"zip fixture")
    manifest.write_text(lines[0] * 2, encoding="ascii")
    assert not accepts()
    setup.unlink()
    assert not accepts()
