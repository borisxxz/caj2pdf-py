"""Stage 6 acceptance tests: real CAJ corpus inspection, conversion, and recovery.

All 17 real CAJ samples are located strictly by SHA-256 via `conformance.py`.
Matches `caj2pdf-rust` v0.8.1 (`5d5b3e4`):
- 16 of 17 CAJ samples convert cleanly in strict mode (including v0.7.0 recovery
  cases `issue-20`, `issue-25`, `issue-85`, and `issue-90`, exceeding the older
  v0.4.0 12/5 baseline cited in `HANDOVER.md`).
- `issue-39` (`5e1ea482a56a...`) fails strict mode at exact byte 898312 writing
  zero output and leaving no temp file, and succeeds under `--allow-damaged`
  with exit status 3, 80 pages, 72 bookmarks, and 4 blank pages (1-based:
  24, 25, 27, 31).
- The 75-page, 58-bookmark sample (`issue-77`, `5d988d74a6e6...`) has every
  bookmark verified item-by-item (depth, title, destination page) against its
  emitted PDF `/Outlines` tree.
- All 56 matrix samples are inspected: all 49 supported samples (17 CAJ +
  27 HN/C8 + 3 KDH + 2 PDF) report exact `page_count`.
"""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import pypdf
import pypdfium2 as pdfium
import pytest
from conformance import MatrixSample, load_matrix, locate

from caj2pdf_py.cli import EXIT_FAILURE, EXIT_PARTIAL, EXIT_SUCCESS, parse, run
from caj2pdf_py.core.convert import ConvertOptions, convert
from caj2pdf_py.core.detect import InputFormat
from caj2pdf_py.core.error import MalformedError
from caj2pdf_py.core.inspect import (
    InspectOptions,
    conversion_supported,
    inspect,
    read_outline,
    unsupported_reason,
    write_json,
    write_text,
)
from caj2pdf_py.core.iosrc import NEVER_CANCEL, BytesSource, FileSource
from caj2pdf_py.core.limits import Limits
from caj2pdf_py.core.pdf import PdfIndex, PdfRange

Corpus = tuple[list[MatrixSample], dict[str, Path]]

_ISSUE_20_PREFIX = "5a4432ed4878"
_ISSUE_25_PREFIX = "eacbcd00c35a"
_ISSUE_39_PREFIX = "5e1ea482a56a"
_ISSUE_77_PREFIX = "5d988d74a6e6"


@pytest.fixture(scope="module")
def corpus() -> Corpus:
    samples = load_matrix()
    if samples is None:
        pytest.skip("caj2pdf-rust clone is unavailable")
    paths = locate(samples)
    caj_rows = [s for s in samples if s.detected_type == "CAJ"]
    missing = [s.id for s in caj_rows if s.sha256 not in paths]
    if missing:
        pytest.skip(f"missing CAJ corpus samples: {missing}")
    return samples, paths


def _flatten_pypdf_outline(
    reader: pypdf.PdfReader,
    items: list[Any],
    depth: int = 0,
) -> list[tuple[int, str, int]]:
    flat: list[tuple[int, str, int]] = []
    for item in items:
        if isinstance(item, list):
            flat.extend(_flatten_pypdf_outline(reader, item, depth + 1))
        else:
            page_idx = reader.get_destination_page_number(item)
            assert page_idx is not None, f"unresolved outline destination: {item!r}"
            flat.append((depth, str(item.title), page_idx))
    return flat


def _verify_emitted_pdf(
    pdf_bytes: bytes,
    expected_pages: int,
    expected_outlines: int,
    label: str,
) -> pypdf.PdfReader:
    reader = pypdf.PdfReader(io.BytesIO(pdf_bytes))
    assert len(reader.pages) == expected_pages, f"pypdf page count mismatch for {label}"
    flat = _flatten_pypdf_outline(reader, reader.outline) if reader.outline else []
    assert len(flat) == expected_outlines, f"pypdf outline count mismatch for {label}"

    doc = pdfium.PdfDocument(pdf_bytes)
    try:
        assert len(doc) == expected_pages, f"pdfium page count mismatch for {label}"
        for page_idx in {0, len(doc) - 1}:
            w, h = doc[page_idx].get_size()
            assert w > 0 and h > 0, (label, page_idx)
    finally:
        doc.close()

    reindexed = PdfIndex.open(
        BytesSource(pdf_bytes), PdfRange(0, len(pdf_bytes)), Limits(), NEVER_CANCEL
    )
    assert len(reindexed.pages) == expected_pages, label
    assert reindexed.repair_objects == [], label
    assert reindexed.stream_separator_patches == [], label
    assert reindexed.gap_patches == [], label
    return reader


def test_all_56_matrix_samples_inspect_and_49_supported_report_exact_pages(
    corpus: Corpus,
) -> None:
    samples, paths = corpus
    if len(paths) < len(samples):
        pytest.skip("full 56-sample corpus is not present")
    assert len(samples) == 56
    supported_count = 0
    unsupported_count = 0
    for sample in samples:
        path = paths[sample.sha256]
        with FileSource(path) as src:
            info = inspect(src, Limits(), NEVER_CANCEL, InspectOptions(bookmarks=True))
        assert info.format.name == sample.detected_type, sample.id
        if conversion_supported(info.format):
            supported_count += 1
            assert unsupported_reason(info.format) is None, sample.id
            if sample.page_count is not None:
                assert info.page_count == sample.page_count, sample.id
            if info.format is InputFormat.CAJ and sample.outline_count is not None:
                assert info.bookmark_count == sample.outline_count, sample.id
                assert info.has_outline == (sample.outline_count > 0), sample.id
        else:
            unsupported_count += 1
            assert unsupported_reason(info.format) == "not-implemented", sample.id
    assert supported_count == 49
    assert unsupported_count == 7


def test_sixteen_strict_caj_samples_convert_cleanly_and_check_special_repairs(
    corpus: Corpus,
) -> None:
    samples, paths = corpus
    caj_rows = [s for s in samples if s.detected_type == "CAJ"]
    assert len(caj_rows) == 17
    strict_rows = [s for s in caj_rows if not s.sha256.startswith(_ISSUE_39_PREFIX)]
    assert len(strict_rows) == 16

    for sample in strict_rows:
        path = paths[sample.sha256]
        assert sample.page_count is not None
        assert sample.outline_count is not None
        buf = io.BytesIO()
        with FileSource(path) as src:
            rep = convert(src, buf, Limits(), NEVER_CANCEL, ConvertOptions(include_bookmarks=True))
        assert rep.format is InputFormat.CAJ, sample.id
        assert rep.pages_converted == sample.page_count, sample.id
        assert rep.bookmarks_written == sample.outline_count, sample.id
        assert rep.omitted_pages == [], sample.id

        pdf_bytes = buf.getvalue()
        reader = _verify_emitted_pdf(pdf_bytes, sample.page_count, sample.outline_count, sample.id)

        if sample.sha256.startswith(_ISSUE_77_PREFIX):
            # Item-by-item outline check on the 75-page, 58-bookmark sample.
            assert sample.page_count == 75
            assert sample.outline_count == 58
            with FileSource(path) as src:
                expected_outline = read_outline(src, Limits(), NEVER_CANCEL)
                info = inspect(src, Limits(), NEVER_CANCEL, InspectOptions(bookmarks=True))
            assert len(expected_outline) == 58
            assert info.bookmarks == expected_outline
            emitted = _flatten_pypdf_outline(reader, reader.outline)
            expected_tuples = [(b.depth, b.title, b.page_index) for b in expected_outline]
            assert emitted == expected_tuples
            # Also verify text and JSON inspect output formatting for CAJ.
            txt_buf = io.BytesIO()
            write_text(txt_buf, info, list_bookmarks=True)
            txt = txt_buf.getvalue().decode("utf-8")
            expected_head = (
                "Format: CAJ\nConversion: supported\nPages: 75\nOutline: yes\nBookmarks: 58\n"
            )
            assert expected_head in txt
            js_buf = io.BytesIO()
            write_json(js_buf, info, list_bookmarks=True)
            payload = json.loads(js_buf.getvalue().decode("utf-8"))
            assert payload["format"] == "CAJ"
            assert payload["conversion_supported"] is True
            assert payload["page_count"] == 75
            assert payload["bookmark_count"] == 58
            assert "unsupported_reason" not in payload

        if sample.sha256.startswith(_ISSUE_25_PREFIX):
            # Catalog recovery retains /PageLabels tree.
            assert "/PageLabels" in reader.trailer["/Root"]

        if sample.sha256.startswith(_ISSUE_20_PREFIX):
            # Stream substitution restores valid Flate streams (decompress all 63 pages).
            for page in reader.pages:
                _ = page.extract_text()


def test_issue_39_fails_strict_and_recovers_four_blanks_with_allow_damaged(
    corpus: Corpus,
    tmp_path: Path,
) -> None:
    samples, paths = corpus
    issue_39 = next(s for s in samples if s.sha256.startswith(_ISSUE_39_PREFIX))
    src_path = paths[issue_39.sha256]

    # Strict API failure writes zero bytes and locates exact byte 898312.
    sink = io.BytesIO()
    with FileSource(src_path) as src:
        with pytest.raises(MalformedError) as exc_info:
            convert(src, sink, Limits(), NEVER_CANCEL)
    assert exc_info.value.offset == 898_312
    assert sink.getvalue() == b""

    # Strict CLI leaves no output or temp file.
    strict_out = tmp_path / "strict.pdf"
    strict_err = io.BytesIO()
    code = run(
        parse(["convert", str(src_path), "-o", str(strict_out)]),
        None,
        io.BytesIO(),
        strict_err,
        NEVER_CANCEL,
    )
    assert code == EXIT_FAILURE
    assert not strict_out.exists()
    assert list(tmp_path.glob("*.caj2pdf.tmp")) == []
    assert b"898312" in strict_err.getvalue()

    # --allow-damaged CLI exits 3 with exact 4 warning lines and valid 80p/72bm PDF.
    damaged_out = tmp_path / "damaged.pdf"
    damaged_err = io.BytesIO()
    code_d = run(
        parse(["convert", str(src_path), "-o", str(damaged_out), "--allow-damaged"]),
        None,
        io.BytesIO(),
        damaged_err,
        NEVER_CANCEL,
    )
    assert code_d == EXIT_PARTIAL
    assert damaged_out.is_file()
    warn_lines = damaged_err.getvalue().decode("utf-8").splitlines()
    assert len(warn_lines) == 4
    for expected_page, line in zip((24, 25, 27, 31), warn_lines, strict=True):
        assert line.startswith(
            f"caj2pdf: warning: page {expected_page} replaced with a blank page "
            "(damaged input at byte "
        ), line
    _verify_emitted_pdf(damaged_out.read_bytes(), 80, 72, issue_39.id)

    # Valid CAJ under --allow-damaged still exits 0 with no warnings.
    issue_77 = next(s for s in samples if s.sha256.startswith(_ISSUE_77_PREFIX))
    ok_out = tmp_path / "ok77.pdf"
    ok_err = io.BytesIO()
    code_ok = run(
        parse(["convert", str(paths[issue_77.sha256]), "-o", str(ok_out), "--allow-damaged"]),
        None,
        io.BytesIO(),
        ok_err,
        NEVER_CANCEL,
    )
    assert code_ok == EXIT_SUCCESS
    assert ok_err.getvalue() == b""
