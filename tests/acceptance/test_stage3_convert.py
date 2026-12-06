"""Image-page conversion acceptance tests (Stages 3 & 4): all 21 image HN-A/C8 samples.

Checks (`HANDOVER.md` section 9 Stages 3 & 4):
1. All 19 HN-A samples (including the 3 with Type-3 JBIG2: `issue-43`, 163-page
   `issue-76`, `pull-72`) and both image-mode C8 samples (`issue-33/test1.caj`
   and `issue-58`, with Type-3 JBIG2) convert cleanly to valid PDF 1.7 documents
   (parsed by `pypdf` and `pypdfium2`).
2. Every converted sample matches `matrix.json`'s `page_count`, every HN-A sample
   matches `matrix.json`'s `outline_count`, and every page's `/MediaBox` matches
   the declared source extents within 0.1 points.
3. The 6 native-text C8/HN-B samples fail cleanly before Stage 7 (`fonts=None`,
   matching `caj2pdf-rust` `compose/route.rs:105-119`): 5 raise
   `UnsupportedFormatError`, and `issue-66` (C8 with native unframed text header
   and an inline image) raises `MalformedError` with
   `"unsupported compressed text header"`.
"""

from __future__ import annotations

import io
from pathlib import Path

import pypdf
import pypdfium2 as pdfium
import pytest
from conformance import MatrixSample, load_matrix, locate

from caj2pdf_py.core.convert import ConvertOptions, convert
from caj2pdf_py.core.error import MalformedError, UnsupportedFormatError
from caj2pdf_py.core.hnc8 import (
    EMPIRICAL_COORDINATE_POINTS_PER_UNIT,
    FramedPageText,
    Hnc8Reader,
    read_page_text,
)
from caj2pdf_py.core.iosrc import NEVER_CANCEL, FileSource
from caj2pdf_py.core.limits import Limits

Corpus = tuple[list[MatrixSample], dict[str, Path]]

NATIVE_TEXT_PREFIXES = (
    "issue-100/",
    "issue-63/",
    "issue-65/",
    "issue-66/",
    "issue-90/4-[21].caj",
    "issue-90/4-[24].caj",
)


def _is_native_text_deferred(sample: MatrixSample) -> bool:
    return any(sample.id.startswith(p) for p in NATIVE_TEXT_PREFIXES)


def _expected_page_dimensions_pt(path: Path) -> list[tuple[float, float]]:
    """Compute expected `(width_pt, height_pt)` per page from container/8003 source units."""
    limits = Limits()
    dims: list[tuple[float, float]] = []
    with FileSource(path) as source:
        reader = Hnc8Reader.open(source, limits)
        header = reader.header
        while True:
            page = reader.next_page()
            if page is None:
                break
            while reader.next_image() is not None:
                pass
            outcome = read_page_text(source, header, page, limits, NEVER_CANCEL)
            assert isinstance(outcome, FramedPageText)
            raw_w, raw_h = outcome.text.page_size or header.page_size or (0, 0)
            dims.append(
                (
                    raw_w * EMPIRICAL_COORDINATE_POINTS_PER_UNIT,
                    raw_h * EMPIRICAL_COORDINATE_POINTS_PER_UNIT,
                )
            )
    return dims


@pytest.fixture(scope="module")
def corpus() -> Corpus:
    samples = load_matrix()
    if samples is None:
        pytest.skip("caj2pdf-rust clone is unavailable")
    paths = locate(samples)
    missing = [s.id for s in samples if s.sha256 not in paths]
    if missing:
        pytest.skip(f"missing {len(missing)} corpus samples")
    return samples, paths


def _assert_sample_converts(sample: MatrixSample, path: Path) -> None:
    expected_dims = _expected_page_dimensions_pt(path)
    pdf_buf = io.BytesIO()
    with FileSource(path) as source:
        report = convert(
            source,
            pdf_buf,
            Limits(),
            options=ConvertOptions(include_bookmarks=True),
        )

    pdf_bytes = pdf_buf.getvalue()
    assert report.pages_converted == sample.page_count, sample.id

    # Cross-validate structure & MediaBox dimensions via pypdf
    reader = pypdf.PdfReader(io.BytesIO(pdf_bytes))
    assert len(reader.pages) == sample.page_count, sample.id
    for page_idx, (exp_w, exp_h) in enumerate(expected_dims):
        mb = reader.pages[page_idx].mediabox
        assert abs(float(mb.width) - exp_w) <= 0.1, (sample.id, page_idx)
        assert abs(float(mb.height) - exp_h) <= 0.1, (sample.id, page_idx)

    # Cross-validate first & last page dimensions via PDFium (real PDF engine)
    pdfium_doc = pdfium.PdfDocument(pdf_bytes)
    try:
        assert len(pdfium_doc) == sample.page_count, sample.id
        for check_idx in {0, len(pdfium_doc) - 1}:
            p = pdfium_doc[check_idx]
            w_pt, h_pt = p.get_size()
            exp_w, exp_h = expected_dims[check_idx]
            assert abs(w_pt - exp_w) <= 0.1, (sample.id, check_idx)
            assert abs(h_pt - exp_h) <= 0.1, (sample.id, check_idx)
    finally:
        pdfium_doc.close()

    if sample.detected_type == "HN":
        assert report.bookmarks_written == sample.outline_count, sample.id
        assert report.outline.defects == 0, sample.id
    else:
        assert sample.id == "issue-33/test1.caj" or sample.id.startswith("issue-58/"), sample.id
        assert report.bookmarks_written == 0
        if sample.id == "issue-33/test1.caj":
            assert b"/CNKI_DOI" in pdf_bytes
        else:
            assert report.images.type3 == 4


def test_stage3_and_4_representative_samples_and_deferred_refusals(corpus: Corpus) -> None:
    """Fast smoke acceptance test across C8 (JBIG1+JPEG), C8 (JBIG2), HN-A (bookmarks), native."""
    samples, paths = corpus
    by_prefix = {
        "c8": [s for s in samples if s.id == "issue-33/test1.caj"],
        "c8_jbig2": [s for s in samples if s.id.startswith("issue-58/")],
        "hna": [s for s in samples if s.id.startswith("issue-47/")],
        "native": [s for s in samples if s.id.startswith("issue-100/")],
    }
    for key, matched in by_prefix.items():
        assert len(matched) == 1, f"expected 1 sample for {key}, got {[m.id for m in matched]}"

    for key in ("c8", "c8_jbig2", "hna"):
        sample = by_prefix[key][0]
        _assert_sample_converts(sample, paths[sample.sha256])

    native = by_prefix["native"][0]
    with FileSource(paths[native.sha256]) as source:
        with pytest.raises(UnsupportedFormatError):
            convert(source, io.BytesIO(), Limits())


@pytest.mark.full
def test_all_4_real_jbig2_samples_convert_with_exact_pages_sizes_and_bookmarks(
    corpus: Corpus,
) -> None:
    samples, paths = corpus
    jbig2_samples = [
        s
        for s in samples
        if s.id.startswith(("issue-43/", "issue-58/", "pull-72/"))
        or (s.id.startswith("issue-76/") and s.page_count == 163)
    ]
    assert len(jbig2_samples) == 4
    for sample in jbig2_samples:
        _assert_sample_converts(sample, paths[sample.sha256])


@pytest.mark.full
def test_stage3_all_21_image_hna_and_c8_samples_convert_with_exact_pages_sizes_and_bookmarks(
    corpus: Corpus,
) -> None:
    samples, paths = corpus
    hn_c8 = [s for s in samples if s.detected_type in ("HN", "C8")]
    assert len(hn_c8) == 27

    converted_hna = 0
    converted_c8 = 0
    deferred = 0

    for sample in hn_c8:
        path = paths[sample.sha256]
        if _is_native_text_deferred(sample):
            deferred += 1
            with FileSource(path) as source:
                if sample.id.startswith("issue-66/"):
                    with pytest.raises(MalformedError, match="unsupported compressed text header"):
                        convert(source, io.BytesIO(), Limits())
                else:
                    with pytest.raises(UnsupportedFormatError):
                        convert(source, io.BytesIO(), Limits())
            continue

        _assert_sample_converts(sample, path)
        if sample.detected_type == "HN":
            converted_hna += 1
        else:
            converted_c8 += 1

    assert (converted_hna, converted_c8, deferred) == (19, 2, 6)
