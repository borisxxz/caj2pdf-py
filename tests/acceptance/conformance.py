"""Conformance data of the reference project: the sample matrix, the type-0 image
oracle and the type-2 JPEG inventory.

Nothing here is bundled.  The three data files are read from a local clone of
caj2pdf-rust and the sample documents from a local copy of the public sample
collection, both located through `oracle.configured`.  The working-tree copies
of the data files have CRLF line endings; the reference pins the SHA-256 of
the LF form, which is also what its `corpus_matrix_sha256` records, so every
hash below is taken after restoring LF.

Samples are located by their SHA-256, never by file name: names contain
non-ASCII characters and several directories hold more than one copy.  The
document bytes stay outside the project: the helpers return paths, and the
tests read from them only what a check needs.

The matrix values (`detected_type`, `page_count`, `outline_count`) are
measurements of the original Python reference, not of the Rust implementation
(`docs/conformance.md`, "Reference behavior").  The tests compare this port
against them where the reference defines the value.
"""

from __future__ import annotations

import hashlib
import json
import pathlib
from dataclasses import dataclass, field

import oracle

MATRIX_SHA256 = "af42132133911f3597eed9318f613494c4047353cb7e15fc4d1008cf59ef44a9"
"""SHA-256 of the LF form of `matrix.json`, pinned by the reference tests."""

ORACLE_SHA256 = "e88401f0d9cbd08608004c2a9e58577ab85c916b9a9891a4dd5466e346e9203a"
"""SHA-256 of the LF form of `jbig1_oracle.json`, pinned by the reference tests."""

INVENTORY_SHA256 = "f582ffeb068eb32f7c6bcb0619a3bbd567008739a7f6b719b7c6e9eee97db0ac"
"""SHA-256 of the LF form of `hnc8_type2_jpeg_inventory.tsv`, pinned by the reference tests."""

MATRIX_SAMPLES = 56
HN_C8_SAMPLES = 27
TYPE0_IMAGES = 1400
TYPE2_IMAGES = 1085

HN_B_IDS = ("issue-100/", "issue-63/", "issue-65/")
"""The three HN-B documents of the matrix, by the ASCII directory of their ids.

The reference names them in `docs/cli.md` ("The six pinned C8/HN-B documents
(issues 63, 65, 66, 90 `4-[21]` and `4-[24]`, 100)") and `docs/conformance.md`
("HN-B image-less-row refusal" for issue-100; "#220 (issue-63/65 and issue-90
C8 rows)"); the other three of those six are the C8 documents issue-66 and
issue-90 `4-[21]`, `4-[24]`.
"""


def lf_bytes(path: pathlib.Path) -> bytes:
    """The file's bytes with CRLF line endings restored to LF."""
    return path.read_bytes().replace(b"\r\n", b"\n")


def _pinned(path: pathlib.Path | None, expected: str) -> bytes | None:
    """The LF form of `path` when its hash matches the pinned `expected`; `None` when
    the file does not exist."""
    if path is None or not path.is_file():
        return None
    data = lf_bytes(path)
    if hashlib.sha256(data).hexdigest() != expected:
        raise AssertionError(f"{path.name} differs from the data the reference pins")
    return data


@dataclass(frozen=True)
class MatrixSample:
    """One row of `matrix.json`: a document's identity and the reference's measurements."""

    id: str
    sha256: str
    detected_type: str
    page_count: int | None
    outline_count: int | None


@dataclass(frozen=True)
class OracleImage:
    """One type-0 image the oracle catalogued: its full payload span, DIB header included."""

    page: int
    image: int
    offset: int
    length: int


@dataclass(frozen=True)
class OracleSample:
    id: str
    sha256: str
    images: list[OracleImage]


@dataclass(frozen=True)
class DiscoveryFailure:
    """A page where the oracle's own discovery could not read a row or descriptor."""

    sample_id: str
    page: int
    image: int | None
    kind: str
    detail: str


@dataclass(frozen=True)
class Oracle:
    samples: list[OracleSample]
    discovery_failures: list[DiscoveryFailure]


@dataclass(frozen=True)
class JpegRow:
    """One `I` row of the type-2 JPEG inventory."""

    source_index: int
    page: int
    image: int
    descriptor_offset: int
    payload_offset: int
    payload_length: int
    sha256: str
    width: int
    height: int
    precision: int
    components: int
    jfif: bool
    app14_count: int
    scans: int


@dataclass(frozen=True)
class InventorySample:
    """One `S` row of the type-2 JPEG inventory with its `I` rows, in file order.

    `index` is the sample's position in the type-0 oracle's sample order.
    """

    index: int
    size_bytes: int
    sha256: str
    images: list[JpegRow] = field(default_factory=list)


def load_matrix() -> list[MatrixSample] | None:
    """The 56 matrix rows, or `None` when the reference clone is unavailable."""
    repo = oracle.configured("rust_repo")
    data = _pinned(
        None if repo is None else repo / "tests" / "conformance" / "matrix.json", MATRIX_SHA256
    )
    if data is None:
        return None
    document = json.loads(data.decode("utf-8"))
    samples = [
        MatrixSample(
            id=sample["id"],
            sha256=sample["sha256"],
            detected_type=sample["detected_type"],
            page_count=sample["page_count"],
            outline_count=sample["outline_count"],
        )
        for sample in document["samples"]
    ]
    assert len(samples) == MATRIX_SAMPLES
    return samples


def load_oracle() -> Oracle | None:
    """The type-0 oracle (27 samples, 1,400 images) and its discovery failures, or `None`."""
    repo = oracle.configured("rust_repo")
    data = _pinned(
        None if repo is None else repo / "tests" / "conformance" / "jbig1_oracle.json",
        ORACLE_SHA256,
    )
    if data is None:
        return None
    document = json.loads(data.decode("utf-8"))
    samples = [
        OracleSample(
            id=sample["id"],
            sha256=sample["source_sha256"],
            images=[
                OracleImage(
                    page=image["page"],
                    image=image["image"],
                    offset=image["offset"],
                    length=image["length"],
                )
                for image in sample["images"]
            ],
        )
        for sample in document["samples"]
    ]
    failures = [
        DiscoveryFailure(
            sample_id=entry["sample_id"],
            page=entry["page"],
            image=entry.get("image"),
            kind=entry["kind"],
            detail=entry["detail"],
        )
        for entry in document["discovery_failures"]
    ]
    return Oracle(samples, failures)


def load_inventory() -> list[InventorySample] | None:
    """The type-2 JPEG inventory (27 samples, 1,085 images), or `None` when the
    reference clone is unavailable.

    Comment lines start with `#`.  An `S` row gives a sample's index in the
    order of the type-0 oracle (`jbig1_oracle.json`), its size and SHA-256; the
    `I` rows that follow it give its JPEG images.  Every `S` identity must
    equal the oracle sample of the same index, and every `I` row must name the
    `S` row that precedes it, as the reference's catalogue checks.
    """
    repo = oracle.configured("rust_repo")
    data = _pinned(
        None if repo is None else repo / "tests" / "conformance" / "hnc8_type2_jpeg_inventory.tsv",
        INVENTORY_SHA256,
    )
    if data is None:
        return None
    oracle_samples = load_oracle()
    samples: list[InventorySample] = []
    for line in data.decode("utf-8").splitlines():
        if line.startswith("#"):
            continue
        cells = line.split("\t")
        if cells[0] == "S":
            index = int(cells[1])
            assert index == len(samples)
            sample = InventorySample(index, int(cells[2]), cells[3])
            if oracle_samples is not None:
                assert sample.sha256 == oracle_samples.samples[index].sha256
            samples.append(sample)
            continue
        assert cells[0] == "I" and samples, "inventory image row outside any source group"
        source_index = int(cells[1])
        # As the reference's catalogue checks: an image row belongs to the source
        # row that precedes it, and to no other.
        assert source_index == samples[-1].index, "inventory image is outside its source group"
        samples[-1].images.append(
            JpegRow(
                source_index=source_index,
                page=int(cells[2]),
                image=int(cells[3]),
                descriptor_offset=int(cells[4]),
                payload_offset=int(cells[5]),
                payload_length=int(cells[6]),
                sha256=cells[7],
                width=int(cells[8]),
                height=int(cells[9]),
                precision=int(cells[10]),
                components=int(cells[11]),
                jfif=cells[12] == "1",
                app14_count=int(cells[13]),
                scans=int(cells[14]),
            )
        )
    assert len(samples) == HN_C8_SAMPLES
    return samples


def locate(samples: list[MatrixSample]) -> dict[str, pathlib.Path]:
    """Map each sample's SHA-256 to its local file; samples not found are absent."""
    return oracle.locate_samples([{"source_sha256": sample.sha256} for sample in samples])
