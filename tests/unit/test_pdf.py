"""Unit tests for `core/pdf/`: xref, writer, outlines, 256-ary page tree and images.

Ports the hand-computed expectations of caj2pdf-rust `pdf/xref.rs`,
`pdf/writer.rs`, `pdf/outline.rs`, and `pdf/document/tests.rs` (MIT licence).
"""

from __future__ import annotations

import io
import math
import re
import sys

import pypdf
import pytest

from caj2pdf_py.core.bookmarks import Bookmark
from caj2pdf_py.core.error import LimitExceededError, MalformedError
from caj2pdf_py.core.iosrc import BytesSource
from caj2pdf_py.core.limits import Limits
from caj2pdf_py.core.pdf import (
    DEFLATE_RESERVATION_BYTES,
    HEADER,
    MAX_CLASSIC_PDF_BYTES,
    MAX_PDF_INTEGER,
    MAX_PDF_OBJECTS,
    BilevelImageSpec,
    BookmarkView,
    ImageEncoding,
    ImagePlacement,
    ImageSpec,
    PageSpec,
    PdfDocument,
    PdfRef,
    PdfWriter,
    Trailer,
    checked_object_number,
    dense_xref_len,
    format_matrix_decimals,
    in_use_row,
    write_xref,
    xref_row,
)


def test_xref_fixed_width_rows_and_10_digit_ceiling() -> None:
    assert xref_row(17, 0, "n") == b"0000000017 00000 n \n"
    assert xref_row(9, 65535, "f") == b"0000000009 65535 f \n"
    assert in_use_row(MAX_CLASSIC_PDF_BYTES, 0) == b"9999999999 00000 n \n"
    with pytest.raises(LimitExceededError) as exc:
        in_use_row(MAX_CLASSIC_PDF_BYTES + 1, 0)
    assert (exc.value.resource, exc.value.limit, exc.value.attempted) == (
        "classic PDF object offset",
        9_999_999_999,
        10_000_000_000,
    )


def test_dense_xref_free_list_chaining_and_trailer() -> None:
    buf = bytearray()
    trailer = Trailer(size=6, root=PdfRef(5, 0), info=PdfRef(2, 0))
    entries = [(PdfRef(2, 0), 30), (PdfRef(4, 0), 40), (PdfRef(5, 0), 50)]
    write_xref(buf.extend, entries, trailer, start=7, dense=True)
    expected = (
        b"xref\n0 6\n"
        b"0000000001 65535 f \n"
        b"0000000003 00000 f \n"
        b"0000000030 00000 n \n"
        b"0000000000 00000 f \n"
        b"0000000040 00000 n \n"
        b"0000000050 00000 n \n"
        b"trailer\n<< /Size 6 /Root 5 0 R /Info 2 0 R >>\nstartxref\n7\n%%EOF\n"
    )
    assert bytes(buf) == expected
    assert dense_xref_len(trailer, 7) == len(expected)


def test_sparse_xref_subsections_and_id_formatting() -> None:
    buf = bytearray()
    trailer = Trailer(
        size=12,
        root=PdfRef(1, 0),
        prev=99,
        info=PdfRef(3, 2),
        id=(b"<AB>", 0x1F),
    )
    entries = [(PdfRef(1, 0), 30), (PdfRef(7, 2), 40), (PdfRef(8, 0), 50)]
    write_xref(buf.extend, entries, trailer, start=7, dense=False)
    assert bytes(buf) == (
        b"xref\n"
        b"1 1\n0000000030 00000 n \n"
        b"7 2\n0000000040 00002 n \n0000000050 00000 n \n"
        b"trailer\n<< /Size 12 /Root 1 0 R /Prev 99 /Info 3 2 R "
        b"/ID [<AB> <0000000000000000000000000000001F>] >>\nstartxref\n7\n%%EOF\n"
    )


def test_pdf_writer_minimal_offsets_streams_and_limits() -> None:
    assert checked_object_number(MAX_PDF_OBJECTS) == MAX_PDF_OBJECTS
    with pytest.raises(LimitExceededError) as obj_exc:
        checked_object_number(MAX_PDF_OBJECTS + 1)
    assert obj_exc.value.resource == "PDF object count"

    sink = io.BytesIO()
    writer = PdfWriter(sink)
    assert writer.position() == len(HEADER) == 15
    cat = writer.reserve_object()
    writer.write_object(cat, b"<< >>")
    assert writer.position() == 36
    total = writer.finish(cat)
    assert total == len(sink.getvalue())
    assert sink.getvalue().endswith(
        b"\nxref\n0 2\n"
        b"0000000000 65535 f \n"
        b"0000000015 00000 n \n"
        b"trailer\n<< /Size 2 /Root 1 0 R >>\nstartxref\n36\n%%EOF\n"
    )

    # Stream containing embedded markers records exact 29-byte length
    s2 = io.BytesIO()
    w2 = PdfWriter(s2)
    root = w2.reserve_object()
    stream_id = w2.reserve_object()
    len_id = w2.reserve_object()
    w2.write_object(root, b"<< /Type /Catalog >>")
    payload = b"one\nendstream\nendobj\nxref\x00two\xff"
    assert len(payload) == 30
    w2.begin_stream(stream_id, len_id, b"/Filter /Identity")
    w2.write_stream_bytes(payload)
    w2.end_stream()
    w2.finish(root)
    assert b"3 0 obj\n30\nendobj\n" in s2.getvalue()

    # Output limit preflight refuses xref before writing any xref bytes
    s3 = io.BytesIO()
    w3 = PdfWriter(s3, Limits(max_output_bytes=100))
    c3 = w3.reserve_object()
    w3.write_object(c3, b"<< >>")
    assert len(s3.getvalue()) == 36
    with pytest.raises(LimitExceededError) as out_exc:
        w3.finish(c3)
    assert out_exc.value.resource == "output bytes"
    assert len(s3.getvalue()) == 36


def test_matrix_decimal_formatting_is_exponent_free_and_roundtrips() -> None:
    subnormal = sys.float_info.min * sys.float_info.epsilon
    vec = (
        subnormal,
        -subnormal,
        sys.float_info.min,
        -2_147_483_647.0,
        2_147_483_647.0,
        -0.0,
    )
    rendered = format_matrix_decimals(vec)
    tokens = rendered.split(" ")
    assert len(tokens) == 6
    assert tokens[5] == "0"
    for token, original in zip(tokens, vec, strict=True):
        assert re.fullmatch(r"-?[0-9]+(\.[0-9]+)?", token), token
        assert float(token) == original

    assert format_matrix_decimals((1e-20, 100.0, 0.0, -0.0, 1.5, 1e9)) == (
        "0.00000000000000000001 100 0 0 1.5 1000000000"
    )

    for bad in (
        math.nan,
        math.inf,
        -math.inf,
        float(MAX_PDF_INTEGER + 1),
        -float(MAX_PDF_INTEGER + 1),
    ):
        with pytest.raises(MalformedError):
            format_matrix_decimals((bad, 0.0, 0.0, 1.0, 0.0, 0.0))


def test_info_dictionary_utf16be_and_key_validation() -> None:
    def build_with_info(pairs: list[tuple[str, str | None]]) -> bytes:
        out = io.BytesIO()
        doc = PdfDocument(out)
        doc.add_blank_page(PageSpec(100.0, 200.0))
        doc.finish_with_info(pairs)
        return out.getvalue()

    assert build_with_info([("Subject", None)]) == build_with_info([])
    pdf_bytes = build_with_info([("Subject", "A\u4e2d"), ("Empty", None), ("X_1", "")])
    assert b"<< /Subject <FEFF00414E2D> /X_1 <FEFF> >>" in pdf_bytes

    for invalid_key in ("", "Sub ject", "/Subject", "中"):
        out = io.BytesIO()
        doc = PdfDocument(out)
        doc.add_blank_page(PageSpec(100.0, 200.0))
        with pytest.raises(MalformedError, match="PDF Info key"):
            doc.finish_with_info([(invalid_key, "val")])


def test_bilevel_stride_trimming_chunk_invariance_and_pypdf_readback() -> None:
    # Allocation preflight rejects < 512 KiB before opening stream
    with pytest.raises(LimitExceededError) as alloc_err:
        small_limits = Limits(max_allocation_bytes=DEFLATE_RESERVATION_BYTES - 1)
        doc_small = PdfDocument(io.BytesIO(), small_limits)
        doc_small.begin_bilevel_image(BilevelImageSpec(8, 2, 4))
    assert alloc_err.value.attempted == DEFLATE_RESERVATION_BYTES

    # Chunk-boundary invariance with non-zero DIB padding bytes stripped
    width, height, stride = 65, 7, 12  # visible = 9, padding = 3 bytes/row
    raw_rows = bytearray()
    for r in range(height):
        visible_part = bytes([(r * 17 + c) & 0xFF for c in range(9)])
        padding_part = bytes([0xAA, 0xBB, 0xCC])  # must be stripped identically
        raw_rows.extend(visible_part + padding_part)

    outputs: list[bytes] = []
    for io_chunk, write_split in [(64, 1), (1024, 5), (16384, len(raw_rows))]:
        buf = io.BytesIO()
        doc = PdfDocument(buf, Limits(io_chunk_bytes=io_chunk))
        bw = doc.begin_bilevel_image(BilevelImageSpec(width, height, stride))
        data = bytes(raw_rows)
        for pos in range(0, len(data), write_split):
            bw.write(data[pos : pos + write_split])
        img = bw.finish()
        doc.add_placed_page(
            PageSpec(200.0, 300.0),
            [ImagePlacement(img, (200.0, 0.0, 0.0, 300.0, 0.0, 0.0))],
        )
        summary = doc.finish()
        assert summary.pages_converted == 1
        outputs.append(buf.getvalue())

    assert outputs[0] == outputs[1] == outputs[2]
    reader = pypdf.PdfReader(io.BytesIO(outputs[0]))
    assert len(reader.pages) == 1
    mb = reader.pages[0].mediabox
    assert (float(mb.width), float(mb.height)) == (200.0, 300.0)


def test_nested_unicode_outlines_and_256_page_tree_rollover() -> None:
    buf = io.BytesIO()
    doc = PdfDocument(buf)
    img = doc.add_image(
        BytesSource(b"\x11\x22\x33\x44"),
        0,
        4,
        ImageSpec(2, 2, ImageEncoding.GRAY8),
    )
    for _ in range(260):
        doc.add_placed_page(
            PageSpec(595.0, 842.0),
            [ImagePlacement(img, (595.0, 0.0, 0.0, 842.0, 0.0, 0.0))],
        )

    tree = [
        Bookmark(depth=0, title="文😀", page_index=0),
        Bookmark(depth=1, title="First child", page_index=1),
        Bookmark(depth=2, title="Grandchild", page_index=2),
        Bookmark(depth=2, title="", page_index=3),
        Bookmark(depth=1, title="Second child", page_index=255),
        Bookmark(depth=0, title="Last root", page_index=259),
    ]
    for bm in tree:
        doc.add_bookmark_with_view(bm, BookmarkView.XYZ)
    summary = doc.finish()
    assert summary.pages_converted == 260
    assert summary.bookmarks_written == 6

    raw_pdf = buf.getvalue()
    assert b"<FEFF6587D83DDE00>" in raw_pdf
    assert b"/Title <FEFF> /Parent" in raw_pdf
    assert b"/XYZ null null null]" in raw_pdf
    assert b"/Count 4 >>" in raw_pdf  # root item has 4 total open descendants

    reader = pypdf.PdfReader(io.BytesIO(raw_pdf))
    assert len(reader.pages) == 260


def test_pdf_document_rejects_empty_doc_newline_info_key_and_negative_jpeg_len() -> None:
    empty_doc = PdfDocument(io.BytesIO())
    with pytest.raises(MalformedError, match="at least one page"):
        empty_doc.finish()

    doc = PdfDocument(io.BytesIO())
    with pytest.raises(MalformedError, match="must not be empty"):
        doc.add_image(
            BytesSource(b"\xff\xd8\xff\xd9"),
            0,
            -1,
            ImageSpec(1, 1, ImageEncoding.JPEG_GRAY8),
        )
    with pytest.raises(MalformedError, match="must not be empty"):
        ImageSpec(1, 1, ImageEncoding.JPEG_RGB8).validate(-4)

    img = doc.add_image(
        BytesSource(b"\x00"),
        0,
        1,
        ImageSpec(1, 1, ImageEncoding.GRAY8),
    )
    doc.add_placed_page(
        PageSpec(72.0, 72.0),
        [ImagePlacement(img, (72.0, 0.0, 0.0, 72.0, 0.0, 0.0))],
    )
    with pytest.raises(MalformedError, match="plain ASCII name"):
        doc.finish_with_info([("Author\n", "bad")])
    assert doc.finish_with_info([("Author_1", "ok")]).pages_converted == 1
