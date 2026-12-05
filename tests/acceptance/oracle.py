"""Access to the sample files and the oracle catalogue of the reference project.

Nothing here is bundled: the tests read the catalogue from a local checkout of
caj2pdf-rust and the sample documents from a local copy of the public sample
collection.  Set `CAJ2PDF_RUST_REPO` and `CAJ2PDF_SAMPLES_DIR`, or put the same
two keys in `local_paths.json` next to `pyproject.toml`.
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[2]


def _configured(key: str) -> pathlib.Path | None:
    value = os.environ.get(
        "CAJ2PDF_" + {"samples_dir": "SAMPLES_DIR", "rust_repo": "RUST_REPO"}[key]
    )
    if value:
        return pathlib.Path(value)
    local = PROJECT_ROOT / "local_paths.json"
    if local.is_file():
        try:
            entry = json.loads(local.read_text(encoding="utf-8")).get(key)
        except ValueError:
            return None
        if entry:
            return pathlib.Path(entry)
    return None


def configured(key: str) -> pathlib.Path | None:
    """The locally configured path of `samples_dir` or `rust_repo`, or `None`."""
    return _configured(key)


def oracle_path() -> pathlib.Path | None:
    repo = _configured("rust_repo")
    if repo is None:
        return None
    path = repo / "tests" / "conformance" / "jbig1_oracle.json"
    return path if path.is_file() else None


def load_oracle() -> dict | None:
    path = oracle_path()
    return json.loads(path.read_text(encoding="utf-8")) if path else None


_LOCATED: dict[tuple[str, int], dict[str, pathlib.Path]] = {}


def locate_samples(samples: list[dict]) -> dict[str, pathlib.Path]:
    """Map each catalogue sample's SHA-256 to a local file."""
    root = _configured("samples_dir")
    if root is None or not root.is_dir():
        return {}
    key = (str(root), len(samples))
    if key in _LOCATED:
        return _LOCATED[key]
    wanted = {sample["source_sha256"] for sample in samples}
    found: dict[str, pathlib.Path] = {}
    candidates: list[pathlib.Path] = []
    for path in root.rglob("*"):
        if not path.is_file() or ".git" in path.parts or path.is_symlink():
            continue
        candidates.append(path)
    # Hash every file once and keep the ones the catalogue knows.
    for path in candidates:
        if len(found) == len(wanted):
            break
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
        hexdigest = digest.hexdigest()
        if hexdigest in wanted and hexdigest not in found:
            found[hexdigest] = path
    _LOCATED[key] = found
    return found


def all_images() -> list[tuple[pathlib.Path, dict, str]]:
    """Every catalogued image with its source file and a readable label, in catalogue order."""
    oracle = load_oracle()
    if oracle is None:
        return []
    found = locate_samples(oracle["samples"])
    images: list[tuple[pathlib.Path, dict, str]] = []
    for sample in oracle["samples"]:
        path = found.get(sample["source_sha256"])
        if path is None:
            continue
        for image in sample["images"]:
            label = f"{sample['id']} page {image['page']} image {image['image']}"
            images.append((path, image, label))
    return images


def payload(path: pathlib.Path, image: dict) -> bytes:
    """The image's DIB wrapper and coded span, read from the document."""
    with path.open("rb") as handle:
        handle.seek(image["offset"])
        data = handle.read(image["length"])
    if len(data) != image["length"]:
        raise OSError(f"short read of {path}")
    return data
