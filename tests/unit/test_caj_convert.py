"""Unit tests for CAJ to PDF conversion orchestration.

Ports unit cases from `crates/caj2pdf-core/src/caj/converter.rs:938-1117`
plus end-to-end synthetic CAJ reconstruction cases (MIT licence).
"""

from __future__ import annotations

import io
import struct

import pytest

from caj2pdf_py.core import (
    NEVER_CANCEL,
    BytesSource,
    CajContext,
    LimitExceededError,
    Limits,
    MalformedError,
)
from caj2pdf_py.core.caj import (
    MAGIC,
    PAGE_COUNT_OFFSET,
    PAGE_TABLE_POINTER_OFFSET,
    TOC_COUNT_OFFSET,
    TOC_RECORD_BYTES,
    TOC_RECORDS_OFFSET,
    convert_caj,
)
from caj2pdf_py.core.caj.converter import (
    ExtendedSource,
    _BoundedSuffix,
    _push_synthetic,
    _retain_repair,
    _SyntheticPageTree,
    _write_page_tree,
)
from caj2pdf_py.core.error import U32_MAX, U64_MAX
from caj2pdf_py.core.pdf.fragment import InspectedObject
from caj2pdf_py.core.pdf.input import PdfIndex
from caj2pdf_py.core.pdf.input.link_repair import (
    DirectPageTarget,
    LinkRepairCandidate,
    LinkRepairKind,
)
from caj2pdf_py.core.pdf.types import PdfRange, PdfRef


def _build_caj(
    page_rows: list[tuple[int, bytes]],
    bookmarks: list[tuple[str, int, int]] | None = None,
    *,
    tail_extra: bytes = b"",
) -> bytes:
    """Build a minimal synthetic CAJ file with explicit `(page_obj_id, row_bytes)`."""
    tocs = bookmarks or []
    toc_end = TOC_RECORDS_OFFSET + len(tocs) * TOC_RECORD_BYTES
    table_start = max(0x400, toc_end)
    body_start = table_start + len(page_rows) * 12
    buf = bytearray(body_start)
    buf[0:4] = MAGIC
    struct.pack_into("<I", buf, PAGE_COUNT_OFFSET, len(page_rows))
    struct.pack_into("<I", buf, PAGE_TABLE_POINTER_OFFSET, table_start)
    struct.pack_into("<I", buf, TOC_COUNT_OFFSET, len(tocs))
    for i, (title, page_1based, level_1based) in enumerate(tocs):
        off = TOC_RECORDS_OFFSET + i * TOC_RECORD_BYTES
        enc = title.encode("gb18030")
        buf[off : off + len(enc)] = enc
        p_bytes = str(page_1based).encode("ascii")
        buf[off + 280 : off + 280 + len(p_bytes)] = p_bytes
        struct.pack_into("<i", buf, off + 304, level_1based)
    cursor = body_start
    for i, (page_id, payload) in enumerate(page_rows):
        struct.pack_into("<III", buf, table_start + i * 12, cursor, len(payload), page_id)
        buf.extend(payload)
        cursor += len(payload)
    buf.extend(tail_extra)
    return bytes(buf)


def test_synthetic_page_tree_appends_within_budget_at_maximum_object_width() -> None:
    kids = [PdfRef(U32_MAX - 1, 0), PdfRef(U32_MAX, 0)]
    node = _SyntheticPageTree(number=U32_MAX, parent=U32_MAX - 1, kids=kids, count=2)
    suffix = bytearray(b"prefix")
    objects: list[InspectedObject] = []
    index_by_ref: dict[PdfRef, int] = {}
    estimated = len(suffix) + 160 + 24 * len(kids)
    limits = Limits(io_chunk_bytes=1, max_allocation_bytes=estimated)
    limits.validate()
    _push_synthetic(suffix, objects, index_by_ref, 100, node, limits)
    body = bytes(suffix[len(b"prefix") :])
    assert body == (
        b"4294967295 0 obj\n"
        b"<< /Type /Pages /Parent 4294967294 0 R /Count 2 "
        b"/Kids [4294967294 0 R 4294967295 0 R ] >>\nendobj\n"
    )
    assert len(suffix) <= estimated
    assert len(objects) == 1
    assert objects[0].object.range == PdfRange(106, len(body))

    too_small = bytearray(b"prefix")
    rejected: list[InspectedObject] = []
    tight = Limits(io_chunk_bytes=1, max_allocation_bytes=estimated - 1)
    tight.validate()
    with pytest.raises(LimitExceededError):
        _push_synthetic(too_small, rejected, {}, 100, node, tight)
    assert bytes(too_small) == b"prefix"
    assert not rejected


def test_repeated_link_repair_is_charged_in_place_of_the_first() -> None:
    obj = PdfRef(9, 0)

    def _cand(length: int) -> LinkRepairCandidate:
        return LinkRepairCandidate(
            object=obj,
            kind=LinkRepairKind.LINK,
            target=DirectPageTarget(PdfRef(3, 0)),
            retains_destination_reference=False,
            replacement=b" " * length,
        )

    limits = Limits(io_chunk_bytes=1, max_allocation_bytes=128 + 100)
    repaired: dict[PdfRef, LinkRepairCandidate] = {}
    retained = _retain_repair(repaired, 0, _cand(100), 0, limits, 7)
    assert retained == 100
    retained = _retain_repair(repaired, retained, _cand(60), 0, limits, 7)
    assert retained == 60
    assert len(repaired) == 1
    assert len(repaired[obj].replacement) == 60
    with pytest.raises(LimitExceededError) as exc_info:
        _retain_repair(repaired, retained, _cand(101), 0, limits, 7)
    err = exc_info.value
    assert err.resource == "retained link repairs"
    assert err.attempted == 229
    assert err.offset == 7
    assert isinstance(err.context, CajContext)


def test_extended_source_splits_reads_at_suffix_boundary() -> None:
    ext = ExtendedSource(BytesSource(b"abc"), b"XYZ")
    assert ext.size() == 6
    assert ext.read_at(1, 8) == b"bc"
    assert ext.read_at(4, 8) == b"YZ"
    assert ext.read_at(6, 8) == b""
    assert ext.read_at(U64_MAX, 8) == b""


def test_bounded_suffix_and_page_tree_stop_at_reserved_bound() -> None:
    buf = bytearray(b"12")
    suffix = _BoundedSuffix(buf, 5)
    suffix.write_str("345")
    with pytest.raises(MalformedError):
        suffix.write_str("6")
    suffix.write_str("")
    assert bytes(buf) == b"12345"

    node = _SyntheticPageTree(number=9, parent=3, kids=[PdfRef(7, 0)], count=1)
    expected = b"9 0 obj\n<< /Type /Pages /Parent 3 0 R /Count 1 /Kids [7 0 R ] >>\nendobj\n"
    for maximum_len in (0, 20, 30, 45, 50, len(expected) - 1):
        out = bytearray()
        with pytest.raises(MalformedError, match="exceeds reserved bound"):
            _write_page_tree(_BoundedSuffix(out, maximum_len), node)
        assert len(out) <= maximum_len
    ok = bytearray()
    _write_page_tree(_BoundedSuffix(ok, len(expected)), node)
    assert bytes(ok) == expected


def test_convert_caj_multiple_missing_groups_letter_fallback_and_bookmarks() -> None:
    # Two pages referencing two different missing /Pages groups, omitting /MediaBox
    # (relies on synthetic root's Letter fallback [0 0 612 792]), plus dangling links
    # (direct and indirect) and a 10-byte understated tail extension.
    p1 = (
        b"9 0 obj\n<< /Type /Page /Parent 5 0 R /Resources << >> /Annots [20 0 R 21 0 R] >>\n"
        b"endobj\n"
        b"20 0 obj\n<< /Type /Annot /Subtype /Link /Dest [99 0 R /Fit] >>\nendobj\n"
        b"21 0 obj\n<< /Type /Annot /Subtype /Link /Dest 22 0 R >>\nendobj\n"
        b"22 0 obj\n[98 0 R /XYZ 0 0 null]\nendobj\n"
    )
    p2_full = b"3 0 obj\n<< /Type /Page /Parent 6 0 R /Resources << >> >>\nendobj\n"
    caj = _build_caj(
        [(9, p1), (3, p2_full[:-10])],
        bookmarks=[("摘要", 1, 1), ("正文", 2, 2)],
        tail_extra=p2_full[-10:],
    )
    sink = io.BytesIO()
    summary = convert_caj(BytesSource(caj), sink, Limits(), NEVER_CANCEL)
    assert summary.pages_converted == 2
    assert summary.bookmarks_written == 2
    assert summary.omitted_pages == []
    assert summary.output_bytes_written == len(sink.getvalue())
    assert summary.input_bytes_read > 0
    pdf_bytes = sink.getvalue()
    assert b"/MediaBox [0 0 612 792]" in pdf_bytes
    assert b"22 0 obj\nnull\nendobj\n" in pdf_bytes
    idx = PdfIndex.open(
        BytesSource(pdf_bytes), PdfRange(0, len(pdf_bytes)), Limits(), NEVER_CANCEL
    )
    assert idx.pages == [PdfRef(9, 0), PdfRef(3, 0)]
    assert idx.has_outlines is True

    # include_bookmarks=False omits outline
    sink2 = io.BytesIO()
    s2 = convert_caj(
        BytesSource(caj), sink2, Limits(), NEVER_CANCEL, include_bookmarks=False
    )
    assert s2.bookmarks_written == 0


def test_convert_caj_allow_damaged_replaces_only_affected_page() -> None:
    p1 = (
        b"1 0 obj\n<< /Type /Page /Parent 10 0 R /MediaBox [0 0 200 300] "
        b"/Contents 3 0 R /Resources << >> >>\nendobj\n"
        b"3 0 obj\n<< /Length 5 >>\nstream\ntruncated_junk_not_endstream\n"
    )
    p2 = (
        b"2 0 obj\n<< /Type /Page /Parent 10 0 R /MediaBox [0 0 200 300] "
        b"/Resources << >> >>\nendobj\n"
    )
    caj = _build_caj([(1, p1), (2, p2)], bookmarks=[("P1", 1, 1), ("P2", 2, 1)])
    # Strict mode rejects and writes nothing
    strict_sink = io.BytesIO()
    with pytest.raises(MalformedError):
        convert_caj(BytesSource(caj), strict_sink, Limits(), NEVER_CANCEL)
    assert strict_sink.getvalue() == b""

    # allow_damaged=True replaces page 1 with blank and preserves both pages & bookmarks
    part_sink = io.BytesIO()
    summary = convert_caj(
        BytesSource(caj), part_sink, Limits(), NEVER_CANCEL, allow_damaged=True
    )
    assert summary.pages_converted == 2
    assert summary.bookmarks_written == 2
    assert len(summary.omitted_pages) == 1
    assert summary.omitted_pages[0].page_index == 0
    idx = PdfIndex.open(
        BytesSource(part_sink.getvalue()),
        PdfRange(0, len(part_sink.getvalue())),
        Limits(),
        NEVER_CANCEL,
    )
    assert idx.pages == [PdfRef(1, 0), PdfRef(2, 0)]
