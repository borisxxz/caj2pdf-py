"""Acceptance: `inspect` and the HN/C8 container reader against the conformance
data of the reference project.

The data files and the sample documents are local, external resources (see
`conformance.py`); every test is skipped with a reason when either is
unavailable.  They read metadata only: headers, page rows, image descriptors
and JPEG marker structure, never a decoded image, so they belong to the quick
suite.  Samples are located by SHA-256 and nothing of them is copied into the
project.

The matrix counts are measurements of the original Python reference.  The
type-0 oracle and the type-2 inventory were produced by the reference project
and are compared with what this port's reader finds, record by record.
"""

from __future__ import annotations

import collections
import hashlib
import pathlib
from collections.abc import Iterator
from dataclasses import dataclass, field

import conformance
import oracle
import pytest
from conformance import (
    HN_B_IDS,
    HN_C8_SAMPLES,
    TYPE0_IMAGES,
    TYPE2_IMAGES,
    MatrixSample,
    load_inventory,
    load_matrix,
    load_oracle,
    locate,
)

from caj2pdf_py.core.error import Caj2pdfError
from caj2pdf_py.core.hnc8 import Hnc8Reader, ImageRecord, Variant, read_type2_jpeg_info
from caj2pdf_py.core.inspect import DocumentInfo, InspectOptions, inspect
from caj2pdf_py.core.iosrc import FileSource, read_payload
from caj2pdf_py.core.limits import Limits

Corpus = tuple[list[MatrixSample], dict[str, pathlib.Path]]

RECORD_TYPES = {0: TYPE0_IMAGES, 1: 6, 2: TYPE2_IMAGES, 3: 546}
"""Image records by type across the 27 HN/C8 samples: the totals the reference's
inventory test counts (`OTHER_TYPES` and `TYPE2_IMAGES` of
hnc8_type2_jpeg_external.rs)."""


@pytest.fixture(scope="session")
def corpus() -> Corpus:
    """The matrix rows and the local file of every sample, or a skip with the reason."""
    samples = load_matrix()
    if samples is None:
        pytest.skip(
            "the caj2pdf-rust clone is unavailable: set CAJ2PDF_RUST_REPO or rust_repo "
            "in local_paths.json"
        )
    paths = locate(samples)
    missing = [sample.id for sample in samples if sample.sha256 not in paths]
    if missing:
        pytest.skip(
            f"{len(missing)} of {len(samples)} matrix samples are unavailable under the "
            f"samples directory (CAJ2PDF_SAMPLES_DIR), for example {missing[:3]}"
        )
    return samples, paths


@dataclass
class Enumerated:
    """One HN/C8 sample as this port reads it: the inspection and every image record."""

    sample: MatrixSample
    info: DocumentInfo
    records: list[ImageRecord] = field(default_factory=list)
    errors: list[tuple[int, int | None, Caj2pdfError]] = field(default_factory=list)


@pytest.fixture(scope="session")
def enumerated(corpus: Corpus) -> list[Enumerated]:
    """The 27 HN/C8 samples, inspected and enumerated page by page with a fresh cursor,
    as `inspect_pages` does.  A page or descriptor error is kept, not raised, so a
    test can state which pages failed."""
    samples, paths = corpus
    results: list[Enumerated] = []
    for sample in samples:
        if sample.detected_type not in ("HN", "C8"):
            continue
        with FileSource(paths[sample.sha256]) as source:
            info = inspect(source, Limits(), options=InspectOptions(bookmarks=True))
        assert info.variant is not None and info.page_count is not None, sample.id
        result = Enumerated(sample, info)
        with FileSource(paths[sample.sha256]) as source:
            root = Hnc8Reader.open(source, Limits())
            for page in range(1, info.page_count + 1):
                reader = Hnc8Reader.probe_at_page(root.source, Limits(), start_page=page)
                try:
                    row = reader.next_page()
                except Caj2pdfError as error:
                    result.errors.append((page, None, error))
                    continue
                assert row is not None
                while True:
                    try:
                        record = reader.next_image()
                    except Caj2pdfError as error:
                        result.errors.append((page, None, error))
                        break
                    if record is None:
                        break
                    result.records.append(record)
        results.append(result)
    return results


def _hn_c8(corpus: Corpus) -> Iterator[tuple[MatrixSample, pathlib.Path]]:
    samples, paths = corpus
    for sample in samples:
        if sample.detected_type in ("HN", "C8"):
            yield sample, paths[sample.sha256]


def test_every_matrix_sample_is_detected_with_its_recorded_type(corpus: Corpus) -> None:
    samples, paths = corpus
    assert len(samples) == 56
    for sample in samples:
        with FileSource(paths[sample.sha256]) as source:
            info = inspect(source, Limits())
        assert info.format.name == sample.detected_type, sample.id


def test_hn_c8_samples_report_the_recorded_page_count(enumerated: list[Enumerated]) -> None:
    assert len(enumerated) == HN_C8_SAMPLES
    for result in enumerated:
        assert result.info.variant is not None, result.sample.id
        assert result.info.page_count == result.sample.page_count, result.sample.id


def test_variants_split_as_the_reference_documents_record(
    enumerated: list[Enumerated],
) -> None:
    """HN-A 19, HN-B 3, C8 5.  The HN-B documents are issue-100, issue-63 and
    issue-65: `docs/cli.md` of the reference lists "the six pinned C8/HN-B
    documents (issues 63, 65, 66, 90 4-[21] and 4-[24], 100)" and
    `docs/conformance.md` names issue-100 as the HN-B image-less-row case and
    issues 63/65 as the HN-B rows of #220; the other three of the six are the C8
    documents.  The split is measured here from the container bytes: the marker
    at offset 4 (`90 01 00 00` is HN-A, `c8 00 00 00` is HN-B) and the
    signature at offset 0 (`c8 00 00 00` is C8).
    """
    counts = collections.Counter(
        result.info.variant.as_str() for result in enumerated if result.info.variant
    )
    assert counts == {"HN-A": 19, "HN-B": 3, "C8": 5}
    directories = sorted(
        result.sample.id.split("/", 1)[0] + "/"
        for result in enumerated
        if result.info.variant is Variant.HN_B
    )
    assert directories == sorted(HN_B_IDS)


def test_hn_a_outline_counts_equal_the_matrix(enumerated: list[Enumerated]) -> None:
    for result in enumerated:
        variant = result.info.variant
        assert variant is not None
        if variant is Variant.HN_A:
            # The matrix records the Python reference's outline count; every
            # HN-A entry of the corpus validates, so written, listed and
            # recorded counts agree.
            assert result.sample.outline_count is not None, result.sample.id
            assert result.info.bookmark_count == result.sample.outline_count, result.sample.id
            assert result.info.bookmarks is not None, result.sample.id
            assert len(result.info.bookmarks) == result.sample.outline_count, result.sample.id
            assert result.info.has_outline == (result.sample.outline_count != 0)
        else:
            # C8 and HN-B outlines are unknown to the reference, never absent.
            assert result.info.bookmark_count is None, result.sample.id
            assert result.info.has_outline is None, result.sample.id
            assert result.info.bookmarks is None, result.sample.id


def test_type0_image_records_equal_the_oracle(corpus: Corpus, enumerated: list[Enumerated]) -> None:
    """Every type-0 record (page, image, offset, length) equals the oracle, 1,400 in all.

    The oracle's `discovery_failures` name issue-100 pages 2, 3 and 4, which its
    own reader could not inspect; the details it records (an image outside the
    file, a negative image count, text outside the file) match a 20-byte page-row
    reading.  This port, like the reference, honours the compact 12-byte layout
    the word at 0x88 selects, reads those pages without error and finds them
    image-less, so the oracle lists no image for that sample and none is found.
    """
    oracle = load_oracle()
    assert oracle is not None
    catalogued = {sample.sha256: sample for sample in oracle.samples}
    assert len(catalogued) == HN_C8_SAMPLES
    total = 0
    types: collections.Counter[int] = collections.Counter()
    for result in enumerated:
        assert not result.errors, (result.sample.id, [str(error) for _, _, error in result.errors])
        found = [
            (record.page_number, record.image_number, record.payload.offset, record.payload.length)
            for record in result.records
            if record.record_type == 0
        ]
        expected = [
            (image.page, image.image, image.offset, image.length)
            for image in catalogued[result.sample.sha256].images
        ]
        assert found == expected, result.sample.id
        total += len(found)
        types.update(record.record_type for record in result.records)
    assert total == TYPE0_IMAGES == sum(len(sample.images) for sample in oracle.samples)
    assert dict(types) == RECORD_TYPES
    by_id = {result.sample.id: result for result in enumerated}
    for failure in oracle.discovery_failures:
        result = by_id[failure.sample_id]
        assert result.sample.id.startswith("issue-100/")
        assert result.info.variant is Variant.HN_B
        assert failure.page in (2, 3, 4) and failure.kind in ("image_record", "page_index")
        assert not [record for record in result.records if record.page_number == failure.page], (
            failure
        )
    assert sorted(failure.page for failure in oracle.discovery_failures) == [2, 3, 4]


def test_type2_jpeg_records_equal_the_inventory(
    corpus: Corpus, enumerated: list[Enumerated]
) -> None:
    """Every type-2 record equals the inventory: descriptor and payload spans,
    payload SHA-256, and the header fields the reader checks (width, height,
    precision, components, JFIF presence, scans; the reader refuses APP14, which
    the inventory records as a zero count).  1,085 images in all."""
    inventory = load_inventory()
    assert inventory is not None
    assert sum(len(sample.images) for sample in inventory) == TYPE2_IMAGES
    catalogued = {sample.sha256: sample for sample in inventory}
    _, paths = corpus
    total = 0
    for result in enumerated:
        rows = iter(catalogued[result.sample.sha256].images)
        with FileSource(paths[result.sample.sha256]) as source:
            for record in result.records:
                if record.record_type != 2:
                    continue
                row = next(rows, None)
                assert row is not None, (result.sample.id, record)
                assert (
                    record.page_number,
                    record.image_number,
                    record.descriptor_offset,
                    record.payload.offset,
                    record.payload.length,
                ) == (
                    row.page,
                    row.image,
                    row.descriptor_offset,
                    row.payload_offset,
                    row.payload_length,
                ), (result.sample.id, row)
                assert row.descriptor_offset + 12 <= row.payload_offset
                assert row.app14_count == 0
                payload = read_payload(source, row.payload_offset, row.payload_length, Limits())
                assert hashlib.sha256(payload.data).hexdigest() == row.sha256, (
                    result.sample.id,
                    row,
                )
                info = read_type2_jpeg_info(source, record, Limits())
                assert info.payload == record.payload
                assert (
                    info.width,
                    info.height,
                    info.precision,
                    info.components,
                    info.app0_jfif,
                    info.scans,
                ) == (
                    row.width,
                    row.height,
                    row.precision,
                    row.components,
                    row.jfif,
                    row.scans,
                ), (result.sample.id, row)
                assert info.restart_interval is None, (result.sample.id, row)
                total += 1
        assert next(rows, None) is None, result.sample.id
    assert total == TYPE2_IMAGES


# --- The inventory loader's row checks, which need no sample document ---


def _pin_inventory(monkeypatch, tmp_path: pathlib.Path, text: str) -> None:
    """Make `load_inventory` read `text` as the inventory of a fake clone."""
    data = text.encode("utf-8")
    directory = tmp_path / "tests" / "conformance"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "hnc8_type2_jpeg_inventory.tsv").write_bytes(data)
    monkeypatch.setattr(oracle, "configured", lambda key: tmp_path if key == "rust_repo" else None)
    monkeypatch.setattr(conformance, "INVENTORY_SHA256", hashlib.sha256(data).hexdigest())


def _inventory(rows: list[str]) -> str:
    return "# synthetic inventory\n" + "".join(row + "\n" for row in rows)


def _image_row(source: int) -> str:
    return f"I\t{source}\t1\t1\t100\t112\t49\t{'a' * 64}\t8\t8\t8\t1\t1\t0\t1"


def test_the_inventory_loader_keeps_images_with_their_source_row(
    monkeypatch, tmp_path: pathlib.Path
) -> None:
    """An `I` row belongs to the `S` row that precedes it: the loader
    attaches it there and refuses any other source index, as the reference's
    catalogue does ("inventory image is outside its source group")."""
    rows = []
    for index in range(HN_C8_SAMPLES):
        rows.append(f"S\t{index}\t{100 + index}\t{index:064x}")
        if index in (0, HN_C8_SAMPLES - 1):
            rows.append(_image_row(index))
    _pin_inventory(monkeypatch, tmp_path, _inventory(rows))
    inventory = conformance.load_inventory()
    assert inventory is not None
    assert [sample.index for sample in inventory] == list(range(HN_C8_SAMPLES))
    assert [len(sample.images) for sample in inventory] == [1] + [0] * (HN_C8_SAMPLES - 2) + [1]
    assert inventory[0].images[0].source_index == 0
    assert inventory[-1].images[0].source_index == HN_C8_SAMPLES - 1
    misplaced = (
        [_image_row(0)] + rows,  # before any source row
        [rows[0], _image_row(1)] + rows[1:],  # naming a later source
        rows + [_image_row(HN_C8_SAMPLES - 2)],  # naming the previous source
    )
    for number, bad_rows in enumerate(misplaced):
        _pin_inventory(monkeypatch, tmp_path, _inventory(bad_rows))
        with pytest.raises(AssertionError, match="outside"):
            conformance.load_inventory(), number
