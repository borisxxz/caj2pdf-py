"""Verify a portable build and optionally its downloaded mirrors, without executing it."""

from __future__ import annotations

import argparse
import hashlib
import re
import stat
import tomllib
import zipfile
from email.parser import BytesHeaderParser
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
FORBIDDEN = {".ttf", ".otf", ".ttc", ".pdf", ".caj", ".kdh", ".nh", ".teb", ".caa", ".hn", ".c8"}


def checksum(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify_archive(path: Path, version: str) -> None:
    """Inspect the shipped ZIP, not just the pre-packaging directory."""
    metadata_path = f"_internal/caj2pdf_py-{version}.dist-info/METADATA"
    required = {
        "caj2pdf-py.exe",
        "caj2pdf-gui.exe",
        "portable.flag",
        "LICENSE",
        "README.md",
        "USER_GUIDE.md",
        metadata_path,
    }
    seen: set[str] = set()
    runtime = False
    with zipfile.ZipFile(path) as archive:
        for info in archive.infolist():
            name = info.filename
            root, _, relative = name.partition("/")
            if (
                root != path.stem
                or not relative
                or "\\" in name
                or ":" in name
                or any(part in ("", ".", "..") for part in relative.rstrip("/").split("/"))
                or stat.S_ISLNK(info.external_attr >> 16)
            ):
                raise ValueError(f"invalid archive path: {name}")
            key = relative.rstrip("/").casefold()
            if key in seen:
                raise ValueError(f"duplicate archive entry: {name}")
            seen.add(key)
            if info.is_dir():
                continue
            item = PurePosixPath(key)
            if item.suffix in FORBIDDEN or item.name == "caj2pdf-fonts-v1.bin":
                raise ValueError(f"unexpected font or document: {name}")
            if item.name in {"direct_url.json", "uv_build.json", "uv_cache.json"}:
                raise ValueError(f"local build metadata in ZIP: {name}")
            if re.fullmatch(
                r"_internal/(?:caj2pdf[_-]py|bey5zsd[_-]nj)-[^/]+\.dist-info/metadata", key
            ):
                if relative != metadata_path:
                    raise ValueError(f"unexpected application metadata: {name}")
                # The directory name alone cannot establish the runtime version.
                fields = BytesHeaderParser().parsebytes(archive.read(info))
                names = fields.get_all("Name", [])
                if (
                    len(names) != 1
                    or str(names[0]).lower().replace("_", "-") != "caj2pdf-py"
                    or fields.get_all("Version") != [version]
                ):
                    raise ValueError(f"expected application metadata for caj2pdf-py {version}")
            if info.file_size:
                required.discard(relative)
                if re.fullmatch(r"_internal/python3[0-9]+\.dll", key):
                    runtime = True
        if required:
            raise ValueError(f"missing or empty portable files: {sorted(required)}")
        if not runtime:
            raise ValueError("missing Python runtime")
        bad = archive.testzip()
        if bad:
            raise ValueError(f"corrupt archive entry: {bad}")


def verify(directory: Path, version: str, mirrors: list[Path]) -> str:
    name = f"caj2pdf-py-{version}-win64-portable.zip"
    manifest = (directory / "SHA256SUMS.txt").read_bytes()
    if b"\r" in manifest or not manifest.endswith(b"\n"):
        raise ValueError("SHA256SUMS.txt must use LF line endings")
    entries = [s.split("  ", 1) for s in manifest.decode("ascii").splitlines()]
    hashes = [line[0] for line in entries if len(line) == 2 and line[1] == name]
    if len(hashes) != 1 or not re.fullmatch("[0-9a-f]{64}", hashes[0]):
        raise ValueError(f"expected exactly one SHA-256 for {name}")
    path = directory / name
    if checksum(path) != hashes[0]:
        raise ValueError(f"checksum mismatch: {path}")
    verify_archive(path, version)
    for mirror in mirrors:
        if mirror.name != name or mirror.samefile(path):
            raise ValueError(f"expected an independent copy named {name}: {mirror}")
        if checksum(mirror) != hashes[0]:
            raise ValueError(f"mirror mismatch: {mirror}")
    return f"{hashes[0]}  {name}"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist", type=Path, default=ROOT / "dist")
    parser.add_argument("--tag", help="require this Git tag to match pyproject.toml")
    parser.add_argument("--mirror", type=Path, action="append", default=[])
    args = parser.parse_args()
    version = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))["project"]["version"]
    if args.tag is not None and args.tag != f"v{version}":
        parser.error(f"release tag must be v{version}")
    try:
        print(verify(args.dist, version, args.mirror))
    except (OSError, ValueError, zipfile.BadZipFile, RuntimeError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
