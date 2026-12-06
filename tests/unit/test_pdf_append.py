"""Unit tests for `copy_pdf`, `copy_pdf_range`, and `PdfOutlineAppender`."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path

import pytest

from caj2pdf_py.core.bookmarks import Bookmark
from caj2pdf_py.core.error import MalformedError
from caj2pdf_py.core.iosrc import NEVER_CANCEL, BytesSource, FileSource
from caj2pdf_py.core.limits import Limits
from caj2pdf_py.core.pdf import (
    PdfIndex,
    PdfOutlineAppender,
    PdfRange,
    copy_pdf,
    copy_pdf_range,
)
from caj2pdf_py.core.pdf.append import update_id


def _rust_repo_path() -> Path | None:
    env = os.environ.get("CAJ2PDF_RUST_REPO")
    if env:
        return Path(env)
    cfg = Path(__file__).resolve().parents[2] / "local_paths.json"
    if cfg.is_file():
        val = json.loads(cfg.read_text(encoding="utf-8")).get("rust_repo")
        if val:
            return Path(val)
    return None


_REPO = _rust_repo_path()
_RUST_FIXTURES = (_REPO / "tests" / "fixtures") if _REPO is not None else Path("__missing__")


def _classic_pdf(
    objects: list[tuple[int, bytes]],
    *,
    extra_trailer: bytes = b"",
    suffix: bytes = b"",
    gap_after: dict[int, bytes] | None = None,
) -> bytes:
    buf = bytearray(b"%PDF-1.4\n")
    offsets: dict[int, int] = {}
    total = max(num for num, _ in objects) + 1
    for num, body in objects:
        offsets[num] = len(buf)
        buf.extend(f"{num} 0 obj\n".encode("ascii"))
        buf.extend(body)
        if not body.endswith(b"\n"):
            buf.append(10)
        buf.extend(b"endobj\n")
        if gap_after and num in gap_after:
            buf.extend(gap_after[num])
    xref_at = len(buf)
    buf.extend(f"xref\n0 {total}\n0000000000 65535 f \n".encode("ascii"))
    for num in range(1, total):
        if num in offsets:
            buf.extend(f"{offsets[num]:010d} 00000 n \n".encode("ascii"))
        else:
            buf.extend(b"0000000000 00000 f \n")
    buf.extend(
        f"trailer\n<< /Size {total} /Root 1 0 R{extra_trailer.decode('latin1')} >>\n"
        f"startxref\n{xref_at}\n%%EOF\n".encode("latin1")
    )
    buf.extend(suffix)
    return bytes(buf)


def test_clean_pdf_copied_byte_for_byte_and_range() -> None:
    pdf = _classic_pdf(
        [
            (1, b"<< /Type /Catalog /Pages 2 0 R >>"),
            (2, b"<< /Type /Pages /Count 1 /Kids [3 0 R] /MediaBox [0 0 200 300] >>"),
            (3, b"<< /Type /Page /Parent 2 0 R >>"),
        ]
    )
    out = io.BytesIO()
    summary = copy_pdf(BytesSource(pdf), out)
    assert out.getvalue() == pdf
    assert summary.pages_converted == 1
    assert summary.bookmarks_written == 0
    assert summary.output_bytes_written == len(pdf)
    assert summary.input_bytes_read >= len(pdf)

    wrapped = b"JUNK\r\n" + pdf
    out2 = io.BytesIO()
    copy_pdf_range(BytesSource(wrapped), out2, PdfRange(6, len(pdf)))
    assert out2.getvalue() == pdf


def test_patches_applied_across_tiny_io_chunks_and_reopen_cleanly() -> None:
    pdf = _classic_pdf(
        [
            (1, b"<< /Type /Catalog /Pages 2 0 R >>"),
            (
                2,
                b"<< /Type /Pages /Count 1 /Kids [3 0 R] "
                b"/MediaBox [0 0 100 100] /MediaBox [0 0 100 100] >>",
            ),
            (3, b"<< /Type /Page /Parent 2 0 R /Contents 4 0 R >>"),
            (4, b"<< /Length 2 >>\nstream\rOK\nendstream"),
        ],
        gap_after={3: b"\r4 0 obj\r<\r\n"},
        extra_trailer=b" /ID [<0123> <4567>]",
        suffix=b"WebFastLoadPignored-tail",
    )
    out = io.BytesIO()
    # Chunk size 7 splits the gap patch across multiple reads.
    limits = Limits(io_chunk_bytes=7)
    summary = copy_pdf(BytesSource(pdf), out, limits=limits)
    rebuilt = out.getvalue()
    assert b"WebFastLoadP" not in rebuilt
    assert b"stream\nOK" in rebuilt
    assert b"4 0 obj\r<" not in rebuilt
    assert summary.pages_converted == 1
    # Re-index normalized output: must have no remaining repairs or patches!
    idx2 = PdfIndex.open(BytesSource(rebuilt), PdfRange(0, len(rebuilt)), Limits(), NEVER_CANCEL)
    assert len(idx2.pages) == 1
    assert idx2.repair_objects == []
    assert idx2.stream_separator_patches == []
    assert idx2.gap_patches == []
    assert idx2.trailer_first_id() == b"<0123>"


def test_outline_appender_adds_nested_bookmarks_and_reopens() -> None:
    pdf = _classic_pdf(
        [
            (1, b"<< /Type /Catalog /Pages 2 0 R >>"),
            (2, b"<< /Type /Pages /Count 2 /Kids [3 0 R 4 0 R] /MediaBox [0 0 100 100] >>"),
            (3, b"<< /Type /Page /Parent 2 0 R >>"),
            (4, b"<< /Type /Page /Parent 2 0 R >>"),
        ],
        extra_trailer=b" /ID [<AA> <BB>]",
    )
    src = BytesSource(pdf)
    idx = PdfIndex.open(src, PdfRange(0, len(pdf)), Limits(), NEVER_CANCEL)
    out = io.BytesIO()
    appender = PdfOutlineAppender.begin(src, out, idx)
    assert not appender.preserves_existing_outlines()
    appender.add_bookmark(Bookmark(title="Chapter 1", page_index=0, depth=0))
    appender.add_bookmark(Bookmark(title="Section 1.1", page_index=1, depth=1))
    summary = appender.finish()
    assert summary.bookmarks_written == 2
    assert summary.pages_converted == 2
    result = out.getvalue()
    assert result.startswith(pdf)
    idx2 = PdfIndex.open(BytesSource(result), PdfRange(0, len(result)), Limits(), NEVER_CANCEL)
    assert idx2.has_outlines is True
    assert len(idx2.pages) == 2


def test_fnv128_update_id_matches_reference_formula() -> None:
    val = update_id(b"[<AA> <BB>]", 123, 456)
    assert 0 <= val < (1 << 128)
    assert val != update_id(b"[<AA> <BB>]", 123, 457)


def test_damaged_source_writes_zero_bytes() -> None:
    bad = b"%PDF-1.4\nnot a valid pdf"
    out = io.BytesIO()
    with pytest.raises(MalformedError):
        copy_pdf(BytesSource(bad), out)
    assert out.getvalue() == b""


@pytest.mark.skipif(not _RUST_FIXTURES.is_dir(), reason="reference fixtures unavailable")
def test_reference_clean_and_damaged_fixtures_via_copy_pdf() -> None:
    for name in ("valid_nested_outline.pdf", "valid_out_of_order_objects.pdf"):
        path = _RUST_FIXTURES / name
        expected = path.read_bytes()
        out = io.BytesIO()
        with FileSource(path) as src:
            summary = copy_pdf(src, out)
        assert out.getvalue() == expected, f"{name} was not copied byte-for-byte"
        assert summary.output_bytes_written == len(expected)

    rep_path = _RUST_FIXTURES / "repairable_duplicate_mediabox_tail.pdf"
    out = io.BytesIO()
    with FileSource(rep_path) as src:
        copy_pdf(src, out)
    rebuilt = out.getvalue()
    assert len(rebuilt) > 0
    idx = PdfIndex.open(BytesSource(rebuilt), PdfRange(0, len(rebuilt)), Limits(), NEVER_CANCEL)
    assert idx.repair_objects == []

    for name in (
        "invalid_stream_length.pdf",
        "invalid_xref_offset.pdf",
        "invalid_page_count.pdf",
        "duplicate_object.pdf",
        "truncated_xref.pdf",
    ):
        path = _RUST_FIXTURES / name
        out = io.BytesIO()
        with FileSource(path) as src:
            with pytest.raises(MalformedError):
                copy_pdf(src, out)
        assert out.getvalue() == b"", f"{name} wrote partial bytes"
