"""Unit tests for PDF fragment inspection and classic-xref reconstruction.

Covers core cases from caj2pdf-rust `crates/caj2pdf-core/src/pdf/fragment/tests.rs`
(MIT licence).
"""

from __future__ import annotations

import pytest

from caj2pdf_py.core import (
    NEVER_CANCEL,
    BytesSource,
    CancelAfter,
    LimitExceededError,
    Limits,
    MalformedError,
    OperationCancelledError,
    PdfContext,
    TruncatedError,
    UnsupportedFormatError,
)
from caj2pdf_py.core.bookmarks import Bookmark
from caj2pdf_py.core.pdf.fragment import (
    FragmentObject,
    FragmentPlan,
    InspectedObject,
    InspectedPlan,
    append_replacement,
    reconstruct_fragment_with_bookmarks,
    reconstruct_inspected,
)
from caj2pdf_py.core.pdf.input import PdfIndex
from caj2pdf_py.core.pdf.input.fragment_inspect import inspect_generated_object
from caj2pdf_py.core.pdf.types import PdfRange, PdfRef


class _ShortSource:
    def __init__(self, data: bytes | bytearray, *, over_report: bool = False) -> None:
        self.data = bytearray(data)
        self.over_report = over_report
        self.bytes_read = 0

    def size(self) -> int:
        return len(self.data)

    def read_at(self, offset: int, length: int) -> bytes:
        avail = max(0, len(self.data) - offset)
        copied = min(avail, length, 7)
        self.bytes_read += copied
        if self.over_report:
            return b"\x00" * (length + 1)
        return bytes(self.data[offset : offset + copied])


class _ShortSink:
    def __init__(self) -> None:
        self.data = bytearray()

    def write(self, data: bytes, /) -> int:
        take = min(len(data), 11)
        self.data.extend(data[:take])
        return take

    def flush(self) -> None:
        return None


def _ref(number: int, generation: int = 0) -> PdfRef:
    return PdfRef(number, generation)


def _add_object(buf: bytearray, number: int, body: bytes) -> FragmentObject:
    offset = len(buf)
    buf.extend(f"{number} 0 obj\n".encode("ascii"))
    buf.extend(body)
    buf.extend(b"\nendobj\n")
    return FragmentObject(
        reference=_ref(number),
        range=PdfRange(offset=offset, length=len(buf) - offset),
    )


def _two_page_fragment() -> tuple[_ShortSource, list[FragmentObject], list[PdfRef]]:
    buf = bytearray(b"CAJ\0unrelated metadata\n")
    second = _add_object(
        buf,
        9,
        b"<< /Type /Page /Parent 5 0 R /MediaBox [0 0 400 250] /Resources << >> >>",
    )
    first = _add_object(
        buf,
        3,
        b"<< /Type /Page /Parent 5 0 R /MediaBox [0 0 200 300] /Resources << >> >>",
    )
    fake_markers = b"endobj\nxref\nstartxref\n%%EOF\n"
    scalar = _add_object(buf, 4, str(len(fake_markers)).encode("ascii"))
    stream_body = b"<< /Length 4 0 R >>\nstream\n" + fake_markers + b"\nendstream"
    stream = _add_object(buf, 6, stream_body)
    return (_ShortSource(buf), [second, first, scalar, stream], [_ref(9), _ref(3)])


def _existing_tree_fragment() -> tuple[_ShortSource, list[FragmentObject], list[PdfRef]]:
    buf = bytearray(b"CAJ\0object fragments\n")
    first = _add_object(
        buf,
        9,
        b"<< /Type /Page /Parent 5 0 R /MediaBox [0 0 200 300] /Resources << >> >>",
    )
    second = _add_object(
        buf,
        3,
        b"<< /Type /Page /Parent 7 0 R /Resources << >> >>",
    )
    branch = _add_object(
        buf,
        7,
        b"<< /Type /Pages /Parent 5 0 R /Count 1 /Kids [3 0 R] /MediaBox [0 0 400 250] >>",
    )
    root = _add_object(
        buf,
        5,
        b"<< /Type /Pages /Count 2 /Kids [9 0 R 7 0 R] >>",
    )
    return (_ShortSource(buf), [first, second, branch, root], [_ref(9), _ref(3)])


def test_sparse_out_of_order_objects_use_explicit_page_order() -> None:
    source, objects, pages = _two_page_fragment()
    sink = _ShortSink()
    plan = FragmentPlan(objects=objects, pages=pages, pages_root=_ref(5))
    report = reconstruct_fragment_with_bookmarks(
        source, sink, plan, [], Limits(), NEVER_CANCEL
    )
    assert report.pages_converted == 2
    assert report.bookmarks_written == 0
    assert report.output_bytes_written == len(sink.data)
    assert report.input_bytes_read == source.bytes_read
    assert report.input_bytes_read > sum(obj.range.length for obj in objects)
    text = sink.data.decode("latin1")
    assert text.startswith("%PDF-1.7")
    assert "/Kids [9 0 R 3 0 R ]" in text
    assert "/Root 10 0 R" in text
    assert "xref\n0 11\n" in text
    # Re-index emitted PDF strictly with PdfIndex.open
    out_src = BytesSource(bytes(sink.data))
    idx = PdfIndex.open(out_src, PdfRange(0, out_src.size()), Limits(), NEVER_CANCEL)
    assert idx.pages == [_ref(9), _ref(3)]


def test_existing_tree_with_inherited_mediabox_and_nested_bookmarks() -> None:
    source, objects, pages = _existing_tree_fragment()
    sink = _ShortSink()
    bookmarks = [
        Bookmark(depth=0, title="摘要", page_index=0),
        Bookmark(depth=1, title="子节😀", page_index=1),
        Bookmark(depth=0, title="结论", page_index=1),
    ]
    plan = FragmentPlan(objects=objects, pages=pages, pages_root=_ref(5))
    report = reconstruct_fragment_with_bookmarks(
        source, sink, plan, bookmarks, Limits(), NEVER_CANCEL
    )
    assert report.pages_converted == 2
    assert report.bookmarks_written == 3
    text = sink.data.decode("latin1")
    assert "/Outlines 11 0 R" in text
    assert "11 0 obj\n<< /Type /Outlines /First 12 0 R /Last 14 0 R /Count 3 >>\nendobj\n" in text
    assert "/Dest [9 0 R /XYZ null null null]" in text
    assert "/First 13 0 R /Last 13 0 R /Count 1" in text
    out_src = BytesSource(bytes(sink.data))
    idx = PdfIndex.open(out_src, PdfRange(0, out_src.size()), Limits(), NEVER_CANCEL)
    assert idx.has_outlines is True
    assert idx.pages == [_ref(9), _ref(3)]


def test_blank_duplicate_identical_mediabox_across_tiny_chunks_and_page_labels() -> None:
    buf = bytearray()
    page = _add_object(
        buf,
        2,
        b"<< /Type /Page /Parent 1 0 R /MediaBox [0 0 200 300] "
        b"/Resources << >> /MediaBox [0 0 200 300] >>",
    )
    labels = _add_object(buf, 3, b"<< /Nums [0 << /S /D >>] >>")
    limits = Limits(io_chunk_bytes=3)
    inspected = [
        InspectedObject(
            page, inspect_generated_object(bytes(buf[page.range.offset : page.range.end()]), limits)
        ),
        InspectedObject(
            labels,
            inspect_generated_object(bytes(buf[labels.range.offset : labels.range.end()]), limits),
        ),
    ]
    assert inspected[0].inspection.blank_media_box is not None
    sink = _ShortSink()
    plan = InspectedPlan(
        objects=inspected,
        pages=[_ref(2)],
        pages_root=_ref(1),
        page_labels=_ref(3),
    )
    reconstruct_inspected(BytesSource(bytes(buf)), sink, plan, [], limits, NEVER_CANCEL)
    text = sink.data.decode("latin1")
    assert text.count("/MediaBox") == 1
    assert "/PageLabels 3 0 R" in text
    out_src = BytesSource(bytes(sink.data))
    idx = PdfIndex.open(out_src, PdfRange(0, out_src.size()), Limits(), NEVER_CANCEL)
    assert idx.pages == [_ref(2)]


def test_rejects_differing_duplicate_mediabox_as_ambiguous_repair() -> None:
    buf = bytearray()
    page = _add_object(
        buf,
        2,
        b"<< /Type /Page /Parent 1 0 R /MediaBox [0 0 200 300] /MediaBox [0 0 200 400] >>",
    )
    plan = FragmentPlan(objects=[page], pages=[_ref(2)], pages_root=_ref(1))
    with pytest.raises(MalformedError) as exc_info:
        reconstruct_fragment_with_bookmarks(
            BytesSource(bytes(buf)), _ShortSink(), plan, [], Limits(), NEVER_CANCEL
        )
    assert isinstance(exc_info.value.context, PdfContext)
    assert exc_info.value.context.repair is True


def test_rejects_supplied_catalog_dangling_ref_overlap_duplicate_and_gen() -> None:
    buf = bytearray()
    page = _add_object(buf, 2, b"<< /Type /Page /Parent 1 0 R /MediaBox [0 0 10 10] >>")
    cat = _add_object(buf, 3, b"<< /Type /Catalog /Pages 1 0 R >>")
    with pytest.raises(MalformedError, match="unselected catalog") as exc_info:
        reconstruct_fragment_with_bookmarks(
            BytesSource(bytes(buf)),
            _ShortSink(),
            FragmentPlan([page, cat], [_ref(2)], _ref(1)),
            [],
            Limits(),
            NEVER_CANCEL,
        )
    assert isinstance(exc_info.value.context, PdfContext) and exc_info.value.context.repair

    # Dangling indirect reference
    buf2 = bytearray()
    p_bad = _add_object(
        buf2, 2, b"<< /Type /Page /Parent 1 0 R /MediaBox [0 0 10 10] /Contents 99 0 R >>"
    )
    with pytest.raises(MalformedError, match="missing object"):
        reconstruct_fragment_with_bookmarks(
            BytesSource(bytes(buf2)),
            _ShortSink(),
            FragmentPlan([p_bad], [_ref(2)], _ref(1)),
            [],
            Limits(),
            NEVER_CANCEL,
        )

    # Overlapping spans
    overlap = FragmentObject(_ref(4), PdfRange(page.range.offset + 1, 5))
    with pytest.raises(MalformedError, match="overlap"):
        reconstruct_fragment_with_bookmarks(
            BytesSource(bytes(buf)),
            _ShortSink(),
            FragmentPlan([page, overlap], [_ref(2)], _ref(1)),
            [],
            Limits(),
            NEVER_CANCEL,
        )

    # Duplicate object number
    dup = FragmentObject(_ref(2), cat.range)
    with pytest.raises(MalformedError, match="duplicate indirect object"):
        reconstruct_fragment_with_bookmarks(
            BytesSource(bytes(buf)),
            _ShortSink(),
            FragmentPlan([page, dup], [_ref(2)], _ref(1)),
            [],
            Limits(),
            NEVER_CANCEL,
        )

    # Non-zero generation
    gen1 = FragmentObject(_ref(2, 1), page.range)
    with pytest.raises(UnsupportedFormatError, match="generation-zero"):
        reconstruct_fragment_with_bookmarks(
            BytesSource(bytes(buf)),
            _ShortSink(),
            FragmentPlan([gen1], [_ref(2, 1)], _ref(1)),
            [],
            Limits(),
            NEVER_CANCEL,
        )

    # Truncated span beyond source
    past = FragmentObject(_ref(2), PdfRange(0, len(buf) + 10))
    with pytest.raises(TruncatedError):
        reconstruct_fragment_with_bookmarks(
            BytesSource(bytes(buf)),
            _ShortSink(),
            FragmentPlan([past], [_ref(2)], _ref(1)),
            [],
            Limits(),
            NEVER_CANCEL,
        )


def test_stream_tail_checked_before_deferred_inspection_error() -> None:
    buf = bytearray()
    page = _add_object(buf, 2, b"<< /Type /Page /Parent 1 0 R /MediaBox [0 0 10 10] >>")
    # Bad /Type /Catalog (missing /Pages) AND missing stream endstream!
    bad_stream = _add_object(
        buf, 3, b"<< /Type /Catalog /Length 5 >>\nstream\nabcde_not_endstream_here"
    )
    with pytest.raises(MalformedError, match="endstream"):
        reconstruct_fragment_with_bookmarks(
            BytesSource(bytes(buf)),
            _ShortSink(),
            FragmentPlan([page, bad_stream], [_ref(2)], _ref(1)),
            [],
            Limits(),
            NEVER_CANCEL,
        )


def test_validates_contents_indirect_array_and_page_tree_errors() -> None:
    # Page Contents referencing non-stream object fails
    buf = bytearray()
    page = _add_object(
        buf, 2, b"<< /Type /Page /Parent 1 0 R /MediaBox [0 0 10 10] /Contents 3 0 R >>"
    )
    not_stream = _add_object(buf, 3, b"<< /Foo /Bar >>")
    with pytest.raises(MalformedError, match="neither a stream nor a stream reference array"):
        reconstruct_fragment_with_bookmarks(
            BytesSource(bytes(buf)),
            _ShortSink(),
            FragmentPlan([page, not_stream], [_ref(2)], _ref(1)),
            [],
            Limits(),
            NEVER_CANCEL,
        )

    # Indirect scalar array pointing to a stream succeeds
    buf_ok = bytearray()
    p_ok = _add_object(
        buf_ok, 2, b"<< /Type /Page /Parent 1 0 R /MediaBox [0 0 10 10] /Contents 3 0 R >>"
    )
    arr = _add_object(buf_ok, 3, b"[4 0 R]")
    st = _add_object(buf_ok, 4, b"<< /Length 0 >>\nstream\n\nendstream")
    sink = _ShortSink()
    rep = reconstruct_fragment_with_bookmarks(
        BytesSource(bytes(buf_ok)),
        sink,
        FragmentPlan([p_ok, arr, st], [_ref(2)], _ref(1)),
        [],
        Limits(),
        NEVER_CANCEL,
    )
    assert rep.pages_converted == 1

    # Existing page tree order mismatch
    src, objs, pages = _existing_tree_fragment()
    with pytest.raises(MalformedError, match="page-tree order differs"):
        reconstruct_fragment_with_bookmarks(
            src,
            _ShortSink(),
            FragmentPlan(objs, list(reversed(pages)), _ref(5)),
            [],
            Limits(),
            NEVER_CANCEL,
        )


def test_overread_cancellation_limits_and_append_replacement() -> None:
    source, objects, pages = _two_page_fragment()
    plan = FragmentPlan(objects=objects, pages=pages, pages_root=_ref(5))

    with pytest.raises(OperationCancelledError):
        reconstruct_fragment_with_bookmarks(
            source, _ShortSink(), plan, [], Limits(), CancelAfter.always()
        )

    with pytest.raises(LimitExceededError):
        reconstruct_fragment_with_bookmarks(
            source, _ShortSink(), plan, [], Limits(max_pages=1), NEVER_CANCEL
        )

    bad_src = _ShortSource(source.data, over_report=True)
    with pytest.raises(MalformedError, match="more bytes than requested"):
        reconstruct_fragment_with_bookmarks(
            bad_src, _ShortSink(), plan, [], Limits(), NEVER_CANCEL
        )

    suffix = bytearray()
    r1 = append_replacement(suffix, 100, b"abc")
    r2 = append_replacement(suffix, 100, b"defg")
    assert r1 == PdfRange(100, 3)
    assert r2 == PdfRange(103, 4)
    assert bytes(suffix) == b"abcdefg"


def test_sparse_dense_xref_streams_and_respects_output_limit() -> None:
    # A ~100-byte fragment numbered 8_388_605 must fail promptly on max_output_bytes
    # without allocating an 8.4M-entry free_next dict.
    buf = bytearray()
    page = _add_object(
        buf,
        8_388_605,
        b"<< /Type /Page /Parent 1 0 R /MediaBox [0 0 100 100] /Resources << >> >>",
    )
    plan = FragmentPlan(objects=[page], pages=[_ref(8_388_605)], pages_root=_ref(1))
    tight_out = Limits(max_output_bytes=8192)
    with pytest.raises(LimitExceededError):
        reconstruct_fragment_with_bookmarks(
            BytesSource(bytes(buf)), _ShortSink(), plan, [], tight_out, NEVER_CANCEL
        )

    # Verify exact dense free-list chain on a small sparse table (1, 3, 4 in use; 0, 2 free).
    buf2 = bytearray()
    p_sparse = _add_object(
        buf2, 3, b"<< /Type /Page /Parent 1 0 R /MediaBox [0 0 10 10] /Resources << >> >>"
    )
    out = _ShortSink()
    reconstruct_fragment_with_bookmarks(
        BytesSource(bytes(buf2)),
        out,
        FragmentPlan([p_sparse], [_ref(3)], _ref(1)),
        [],
        Limits(),
        NEVER_CANCEL,
    )
    xref_text = out.data.decode("latin1").split("xref\n0 5\n", 1)[1].splitlines()
    assert xref_text[0] == "0000000002 65535 f "
    assert xref_text[1].endswith(" 00000 n ")
    assert xref_text[2] == "0000000000 00000 f "
    assert xref_text[3].endswith(" 00000 n ")
    assert xref_text[4].endswith(" 00000 n ")


def test_negative_bookmark_depth_is_rejected_not_wrapped() -> None:
    source, objects, pages = _two_page_fragment()
    plan = FragmentPlan(objects=objects, pages=pages, pages_root=_ref(5))
    for bad_depth in (-1, -255, -257):
        bookmarks = [
            Bookmark(depth=0, title="Root", page_index=0),
            Bookmark(depth=bad_depth, title="Bad", page_index=1),
        ]
        with pytest.raises(MalformedError, match="bookmark depth"):
            reconstruct_fragment_with_bookmarks(
                source, _ShortSink(), plan, bookmarks, Limits(), NEVER_CANCEL
            )
