"""Unit tests for `core/hnc8/placement.py`, `core/hnc8/compose.py`, and `core/convert.py`.

Ports the hand-computed expectations of caj2pdf-rust `hnc8/placement/tests.rs`
and `hnc8/compose/tests.rs` (MIT licence).
"""

from __future__ import annotations

import io
import math
import struct
import sys
import zlib

import pypdf
import pytest
from test_hnc8_jpeg import base_jpeg, marker_offset
from test_inspect import application_info, put_u32

from caj2pdf_py.core.convert import ConvertOptions, convert
from caj2pdf_py.core.error import (
    U32_MAX,
    ErrorKind,
    Hnc8Stage,
    MalformedError,
    UnsupportedFormatError,
)
from caj2pdf_py.core.hnc8 import (
    EMPIRICAL_COORDINATE_POINTS_PER_UNIT,
    ComposePage,
    EmpiricalPageGeometry,
    RawTextCoordinate,
    Variant,
    convert_source_pages_pdf,
    empirical_image_transform,
    empirical_page_from_pixels,
    source_image_transform,
    source_page_geometry,
)
from caj2pdf_py.core.iosrc import BytesSource
from caj2pdf_py.core.limits import Limits
from caj2pdf_py.core.pdf import PageSpec


def _minimal_jpeg(width: int = 8, height: int = 8, *, gray: bool = False) -> bytes:
    """The verified synthetic JFIF baseline JPEG of `test_hnc8_jpeg.base_jpeg`, with its
    SOF0 height and width words replaced."""
    data = bytearray(base_jpeg(1 if gray else 3))
    sof = marker_offset(data, 0xC0)
    # FF C0, length (2), precision (1), then height and width (big-endian u16).
    data[sof + 5 : sof + 7] = height.to_bytes(2, "big")
    data[sof + 7 : sof + 9] = width.to_bytes(2, "big")
    return bytes(data)


def _type0_payload(width: int, height: int, coded: bytes = b"\x00\x00\x00") -> bytes:
    header = bytearray(
        struct.pack(
            "<IiiHHIIiiII",
            40,
            width,
            height,
            1,
            1,
            0,
            0,
            11811,
            11811,
            2,
            0,
        )
    )
    header += b"\xff\xff\xff\x00\x00\x00\x00\x00"
    return bytes(header) + coded


def _raw_tagged_text(
    coords: list[tuple[int, int, int, int]],
    *,
    paired_size: tuple[int, int] | None = None,
    marked_d300: bool = False,
) -> bytes:
    buf = bytearray()
    if paired_size is not None:
        buf += struct.pack("<HH", 0x8003, paired_size[0])
        buf += struct.pack("<HH", 0x8003, paired_size[1])
    for x, y, w, h in coords:
        marker = b"\x0a\x80\x00\xd3" if marked_d300 else b"\x0a\x80\x00\x00"
        rec = bytearray(28)
        rec[0:4] = marker
        rec[4:12] = struct.pack("<HHHH", x, y, w, h)
        buf += rec
    while len(buf) + 4 < 24:
        buf += struct.pack("<HH", 0x801C, 0)
    buf += struct.pack("<HH", 0x8004, 0)
    return bytes(buf)


def _legacy24_compressed_text(
    coords: list[tuple[int, int, int, int]],
    *,
    paired_size: tuple[int, int] = (100, 200),
) -> bytes:
    decoded = bytearray(b"\x1c\x80\x00\x00\xce\x80\x00\x00")
    for x, y, w, h in coords:
        rec = bytearray(28)
        rec[0:4] = b"\x0a\x80\x00\x00"
        rec[4:12] = struct.pack("<HHHH", x, y, w, h)
        decoded += rec
    decoded += b"\x04\x80\x00\x00"
    compressed = zlib.compress(bytes(decoded))
    hdr = (
        struct.pack("<HHHH", 0x8003, paired_size[0], 0x8003, paired_size[1])
        + b"COMPRESSTEXT"
        + struct.pack("<I", len(decoded))
    )
    return hdr + compressed


def _build_hna_container(
    pages: list[tuple[bytes, list[tuple[int, bytes]]]],
    *,
    header_size: tuple[int, int] = (742, 1484),
    bookmarks: list[tuple[str, int, int]] | None = None,
) -> bytes:
    """Build a synthetic HN-A container from `(text_bytes, images)` tuples."""
    bms = bookmarks or []
    buf = bytearray(0x15C)
    buf[0:2] = b"HN"
    put_u32(buf, 4, 0x0190)
    put_u32(buf, 0x90, len(pages))
    buf[0xA8:0xAC] = struct.pack("<HH", header_size[0], header_size[1])
    put_u32(buf, 0x158, len(bms))
    for title, dest_page, level in bms:
        rec = bytearray(308)
        encoded = title.encode("gb18030")
        rec[0 : len(encoded)] = encoded
        page_str = str(dest_page).encode("ascii")
        rec[280 : 280 + len(page_str)] = page_str
        put_u32(rec, 304, level)
        buf += rec

    page_index_offset = len(buf)
    buf += bytearray(20 * len(pages))
    for page_idx, (text_bytes, images) in enumerate(pages):
        text_offset = len(buf)
        buf += text_bytes
        for rec_type, img_payload in images:
            desc_offset = len(buf)
            pay_offset = desc_offset + 12
            buf += struct.pack("<iii", rec_type, pay_offset, len(img_payload))
            buf += img_payload
        row_at = page_index_offset + 20 * page_idx
        put_u32(buf, row_at, text_offset)
        put_u32(buf, row_at + 4, len(text_bytes))
        buf[row_at + 8 : row_at + 10] = struct.pack("<H", len(images))
    return bytes(buf)


def _build_hnb_container(
    pages: list[list[tuple[int, bytes]]], *, mode: int = 0, texts: list[bytes] | None = None
) -> bytes:
    """An HN-B container with 20-byte page rows (the word at 0x88 selects them, as
    `test_inspect.hn_b` does)."""
    buf = bytearray(0xD8)
    buf[0:8] = b"HN\0\0\xc8\0\0\0"
    put_u32(buf, 0x88, 0xC8)
    put_u32(buf, 0x90, len(pages))
    put_u32(buf, 0x94, mode)
    buf[0xAC:0xB0] = struct.pack("<HH", 600, 800)
    page_index_offset = 0xD8
    buf += bytearray(20 * len(pages))
    for idx, images in enumerate(pages):
        text_offset = len(buf)
        text = texts[idx] if texts else b""
        buf += text
        for rec_type, payload in images:
            desc_offset = len(buf)
            buf += struct.pack("<iii", rec_type, desc_offset + 12, len(payload))
            buf += payload
        row_at = page_index_offset + 20 * idx
        put_u32(buf, row_at, text_offset)
        put_u32(buf, row_at + 4, len(text))
        buf[row_at + 8 : row_at + 10] = struct.pack("<H", len(images))
    return bytes(buf)


# --- Placement tests (ported from hnc8/placement/tests.rs) ---


def test_page_extents_predict_wine_device_boundaries() -> None:
    """placement/tests.rs:26-49, values copied verbatim."""
    cases = [
        (4736, 2800, [460, 613, 919], [272, 362, 543]),
        (5105, 2800, [495, 660, 991], [272, 362, 543]),
        (5166, 2800, [501, 668, 1003], [272, 362, 543]),
        (5168, 2800, [501, 669, 1003], [272, 362, 543]),
        (2973, 2973, [288, 385, 577], [288, 385, 577]),
        (4038, 4038, [392, 522, 784], [392, 522, 784]),
        (5150, 5150, [500, 666, 999], [500, 666, 999]),
    ]
    zooms = (0.75, 1.0, 1.5)
    for width, height, expected_w, expected_h in cases:
        size = source_page_geometry((width, height)).size
        for zoom, ew, eh in zip(zooms, expected_w, expected_h, strict=True):
            # Rust `f64::round` rounds half away from zero; none of these values is a tie.
            assert round(size.width_points * (96.0 / 72.0) * zoom) == ew, (width, zoom)
            assert round(size.height_points * (96.0 / 72.0) * zoom) == eh, (height, zoom)


def test_empirical_pixel_dimensions_round_ratio_once_and_preserve_origins() -> None:
    page = empirical_page_from_pixels(2071, 153, (0.0, 0.0))
    assert (page.size.width_points, page.size.height_points) == (497.04, 36.72)
    assert page.size.width_points != 2071.0 * 0.24
    ctm = empirical_image_transform(page, 2071, 153)
    assert ctm == (497.04, 0.0, 0.0, -36.72, 0.0, 36.72)

    huge = empirical_page_from_pixels(U32_MAX, U32_MAX)
    assert huge.size.width_points == float(U32_MAX) * 72.0 / 300.0

    neg = empirical_page_from_pixels(100, 250, (-3.25, 1.125))
    assert neg.media_box() == (-3.25, 1.125, 20.75, 61.125)
    off = empirical_image_transform(neg, 3, 7, (742, 742))
    assert off == (0.72, 0.0, 0.0, -1.68, 68.75, -10.875)


def test_ieee754_coordinate_bits_and_unsigned_u16_domain() -> None:
    neg = empirical_page_from_pixels(100, 250, (-3.25, 1.125))
    ctm = source_image_transform(neg, RawTextCoordinate(2, 4, 10, 20))
    x_bits = struct.unpack(">Q", struct.pack(">d", ctm[4]))[0]
    y_bits = struct.unpack(">Q", struct.pack(">d", ctm[5]))[0]
    assert x_bits == 0xC008728B62AC81BA
    assert y_bits == 0x404E5E516C559037

    page = source_page_geometry((742, 742))
    for word in (32767, 32768, 65535):
        t = source_image_transform(page, RawTextCoordinate(word, word, 742, 742))
        assert t[4] == pytest.approx(word * EMPIRICAL_COORDINATE_POINTS_PER_UNIT)
        assert t[5] == pytest.approx(72.0 - word * EMPIRICAL_COORDINATE_POINTS_PER_UNIT)

    # placement/tests.rs:176-240: non-finite origins and overflowing rectangles.
    for value in (math.nan, math.inf, -math.inf):
        for origin in ((value, 0.0), (0.0, value)):
            with pytest.raises(MalformedError):
                empirical_page_from_pixels(1, 1, origin)
    for origin, size in (
        ((sys.float_info.max, 0.0), PageSpec(sys.float_info.max, 1.0)),
        ((0.0, sys.float_info.max), PageSpec(1.0, sys.float_info.max)),
        ((sys.float_info.max, 0.0), PageSpec(1.0, 1.0)),
        ((0.0, sys.float_info.max), PageSpec(1.0, 1.0)),
    ):
        with pytest.raises(MalformedError):
            EmpiricalPageGeometry(origin, size).media_box()

    # placement/tests.rs:262-322: non-collapsed extreme origins losing precision.
    for bad_page in (
        EmpiricalPageGeometry((1.0e18, 0.0), PageSpec(1000.0, 24.0)),
        EmpiricalPageGeometry((0.0, 1.0e18), PageSpec(24.0, 1000.0)),
    ):
        with pytest.raises(MalformedError, match="page dimension precision"):
            bad_page.media_box()
    for ok_page, bad_coord in (
        (EmpiricalPageGeometry((1.0e18, 0.0), PageSpec(1024.0, 24.0)), (1, 0)),
        (EmpiricalPageGeometry((0.0, 1.0e18), PageSpec(24.0, 1024.0)), (0, 1)),
    ):
        ok_page.media_box()
        with pytest.raises(MalformedError, match="selected coordinate precision"):
            empirical_image_transform(ok_page, 1, 1, bad_coord)
        empirical_image_transform(ok_page, 1, 1, (0, 0))

    # placement/tests.rs:325-354: accumulated rounding error on top - offset vs bottom.
    accum_page = empirical_page_from_pixels(1, 9, (0.0, 274_877_906_944.0))
    with pytest.raises(MalformedError, match="selected coordinate precision"):
        empirical_image_transform(accum_page, 1, 1, (0, 14))


# --- Composition & Convert tests (ported from hnc8/compose/tests.rs) ---


def test_source_extents_orientation_and_paired_8003_override() -> None:
    jpeg_small = _minimal_jpeg(8, 8)
    jpeg_other = _minimal_jpeg(32, 16, gray=True)

    # Page 1: Type-1 JPEG (flipped +h) + Type-2 JPEG (bottom-first -h);
    # Page 2: paired 8003 override (1484, 742) -> (144 pt, 72 pt).
    p1_text = _raw_tagged_text([(17, 3, 80, 40), (7, 11, 3710, 742)])
    p2_text = _raw_tagged_text([(0, 0, 1484, 742)], paired_size=(1484, 742))
    raw_doc = _build_hna_container(
        [
            (p1_text, [(1, jpeg_small), (2, jpeg_other)]),
            (p2_text, [(2, jpeg_small)]),
        ],
        header_size=(742, 1484),
        bookmarks=[("第一章", 1, 1), ("第二节", 2, 2), ("越界跳过", 99, 1)],
    )

    sink = io.BytesIO()
    rep = convert(
        BytesSource(raw_doc),
        sink,
        Limits(),
        options=ConvertOptions(include_bookmarks=True),
    )
    assert rep.pages_converted == 2
    assert rep.bookmarks_written == 2
    assert rep.outline.defects == 1
    assert rep.images.jpeg == 3

    pdf = pypdf.PdfReader(io.BytesIO(sink.getvalue()))
    assert len(pdf.pages) == 2
    mb0 = pdf.pages[0].mediabox
    mb1 = pdf.pages[1].mediabox
    assert (float(mb0.width), float(mb0.height)) == (72.0, 144.0)
    assert (float(mb1.width), float(mb1.height)) == (144.0, 72.0)

    # Type-1 is top-first: flipped to a positive height; Type-2 keeps a negative one.
    p1_stream = pdf.pages[0].get_contents().get_data().decode("ascii")  # type: ignore[union-attr]
    matrices = [
        [float(v) for v in line.split()[:6]]
        for line in p1_stream.splitlines()
        if line.endswith(" cm")
    ]
    s = EMPIRICAL_COORDINATE_POINTS_PER_UNIT
    assert len(matrices) == 2
    t1, t2 = matrices
    assert t1 == pytest.approx([80 * s, 0.0, 0.0, 40 * s, 17 * s, 144.0 - 3 * s - 40 * s])
    assert t2 == pytest.approx([360.0, 0.0, 0.0, -72.0, 7 * s, 144.0 - 11 * s])


def test_marked_d300_and_repeated_descriptor_groups_produce_identical_pdf() -> None:
    j1 = _minimal_jpeg(8, 8)
    j2 = _minimal_jpeg(16, 8, gray=True)
    # 0xC000 bits on x and width with 0xD300 marker are stripped to exact coordinates
    marked_text = _raw_tagged_text(
        [(0xC000 | 10, 20, 0xC000 | 742, 742), (0, 0, 742, 742)],
        marked_d300=True,
    )
    plain_text = _raw_tagged_text([(10, 20, 742, 742), (0, 0, 742, 742)], marked_d300=False)

    doc_once = _build_hna_container([(plain_text, [(2, j1), (2, j2)])])
    doc_marked_3x = _build_hna_container(
        [(marked_text, [(2, j1), (2, j2), (2, j1), (2, j2), (2, j1), (2, j2)])]
    )

    out_once = io.BytesIO()
    out_3x = io.BytesIO()
    seen: list[ComposePage] = []

    class Capture:
        def page(self, p: ComposePage) -> None:
            seen.append(p)

    r1 = convert_source_pages_pdf(BytesSource(doc_once), out_once)
    r3 = convert_source_pages_pdf(BytesSource(doc_marked_3x), out_3x, visitor=Capture())
    assert out_once.getvalue() == out_3x.getvalue()
    assert r1.jpeg_images == r3.jpeg_images == 2
    assert r3.duplicate_image_records == 4
    assert [img.duplicate_of for img in seen[0].images] == [None, None, 1, 2, 1, 2]

    # Mutating 1 byte in a repeated image fails before emitting PDF images
    bad_j2 = bytearray(j2)
    bad_j2[-3] ^= 0xFF
    doc_conflict = _build_hna_container(
        [(plain_text, [(2, j1), (2, j2), (2, j1), (2, bytes(bad_j2))])]
    )
    bad_sink = io.BytesIO()
    with pytest.raises(UnsupportedFormatError, match="repeated image payload differs") as err:
        convert_source_pages_pdf(BytesSource(doc_conflict), bad_sink)
    assert err.value.context.stage is Hnc8Stage.HEADERS  # type: ignore[attr-defined]
    assert b"/Subtype /Image" not in bad_sink.getvalue()


@pytest.mark.parametrize("mode", [0, 2, 1, 3, 0xFFFFFFFF])
def test_hnb_text_after_an_image_only_page_is_never_dropped(mode: int) -> None:
    pages = [[(2, base_jpeg(1))]] * 2
    image_only = _build_hnb_container(pages, mode=mode)
    assert convert(BytesSource(image_only), io.BytesIO()).images.jpeg == 2

    text = struct.pack("<8H", 0x8001, 60, 0x8002, 0x1084, 30, 0xD6D0, 0x8004, 39)
    mixed = _build_hnb_container(pages, mode=mode, texts=[b"", text])
    out = io.BytesIO()
    if mode in (0, 2):
        with pytest.raises(MalformedError, match="requires explicit fonts"):
            convert(BytesSource(mixed), out)
    else:
        with pytest.raises(UnsupportedFormatError, match="HN-B native text mode") as exc:
            convert(BytesSource(mixed), out)
        assert exc.value.context.page == 2
    assert not out.getvalue()
    with pytest.raises(UnsupportedFormatError, match="would omit HN-B text"):
        convert_source_pages_pdf(BytesSource(mixed), io.BytesIO())


def test_hnb_sparse_rows_and_complete_pages_refusal() -> None:
    j_wide = _minimal_jpeg(16, 8)
    j_tall = _minimal_jpeg(8, 16)
    hnb_bytes = _build_hnb_container([[(2, j_wide)], [], [], [], [], [(2, j_tall)]])

    # Low-level compose with default noop visitor maps rows 1 & 6 -> PDF pages 1 & 2
    mapped: list[tuple[int, int | None]] = []

    class RowRecorder:
        def page(self, p: ComposePage) -> None:
            mapped.append((p.source.page_number, p.output_page))

    out = io.BytesIO()
    rep = convert_source_pages_pdf(BytesSource(hnb_bytes), out, visitor=RowRecorder())
    assert rep.source_variant is Variant.HN_B
    assert (rep.source_pages, rep.output_pages, rep.no_image_pages) == (6, 2, 4)
    assert mapped == [(1, 1), (2, None), (3, None), (4, None), (5, None), (6, 2)]

    # Top-level `convert` refuses omitting image-less rows
    with pytest.raises(UnsupportedFormatError) as refused:
        convert(BytesSource(hnb_bytes), io.BytesIO())
    assert refused.value.kind is ErrorKind.UNSUPPORTED_FORMAT


def test_c8_application_info_written_to_pdf_info_and_multi_type0_context_reset() -> None:
    # Two Type-0 images on one page verify shared ContextBank resets cleanly between images
    t0_a = _type0_payload(9, 3, b"\x00\x00\x00")
    t0_b = _type0_payload(9, 3, b"\xff\xff\xff\xff")
    txt = _legacy24_compressed_text([(0, 0, 742, 742), (0, 742, 742, 742)], paired_size=(742, 1484))

    # Build C8 container with valid APPINFOSIGN package
    # Same C8 layout as `test_inspect.image_c8`: page count at 0x08, page size at 0x20.
    c8 = bytearray(0x50)
    c8[0:4] = b"\xc8\x00\x00\x00"
    put_u32(c8, 0x08, 1)
    c8[0x20:0x24] = struct.pack("<HH", 742, 1484)
    c8 += bytearray(20)
    text_at = len(c8)
    c8 += txt
    d1 = len(c8)
    c8 += struct.pack("<iii", 0, d1 + 12, len(t0_a)) + t0_a
    d2 = len(c8)
    c8 += struct.pack("<iii", 0, d2 + 12, len(t0_b)) + t0_b
    put_u32(c8, 0x50, text_at)
    put_u32(c8, 0x54, len(txt))
    c8[0x58:0x5A] = struct.pack("<H", 2)

    xml = (
        b"<Package><FileProperty-Package><DOI>CNKI:TEST:1</DOI>"
        b"<DURL>https://example.org/p</DURL></FileProperty-Package></Package>"
    )
    app_start = len(c8)
    c8 += application_info(app_start, xml, len(xml))

    out = io.BytesIO()
    rep = convert(BytesSource(bytes(c8)), out, options=ConvertOptions(include_bookmarks=True))
    assert rep.pages_converted == 1
    assert rep.images.type0 == 2
    assert rep.outline.unverified is True
    raw_pdf = out.getvalue()
    assert b"/CNKI_DOI <FEFF" in raw_pdf
    assert b"/CNKI_URL <FEFF" in raw_pdf


def test_review_fixes_preflight_order_qm_table_kind_and_refused_formats() -> None:
    from caj2pdf_py.core.detect import InputFormat
    from caj2pdf_py.core.error import LimitExceededError, NoContext
    from caj2pdf_py.core.pdf import MAX_PAGE_IMAGE_PLACEMENTS

    # 1. `require_qm_table=True` fails with `MalformedError` (matches `compose.rs:372-375`).
    t0_doc = _build_hna_container(
        [(_raw_tagged_text([(0, 0, 742, 742)]), [(0, _type0_payload(8, 8))])],
        header_size=(742, 742),
    )
    with pytest.raises(MalformedError, match="requires a caller QM table") as qm_err:
        convert_source_pages_pdf(BytesSource(t0_doc), io.BytesIO(), require_qm_table=True)
    assert qm_err.value.context.stage is Hnc8Stage.HEADERS  # type: ignore[attr-defined]

    # 2. Oversized `image_count` fails at `PREFLIGHT` before reading missing descriptors.
    bad_count = bytearray(t0_doc)
    bad_count[0x15C + 8 : 0x15C + 10] = struct.pack("<H", MAX_PAGE_IMAGE_PLACEMENTS + 1)
    with pytest.raises(LimitExceededError) as lim_err:
        convert_source_pages_pdf(BytesSource(bytes(bad_count)), io.BytesIO())
    assert lim_err.value.context.stage is Hnc8Stage.PREFLIGHT  # type: ignore[attr-defined]

    # 3. `NH`, `TEB`, `CAA` refuse with unlocated empty `UnsupportedFormatError` (`refused()`).
    for fmt, payload in (
        (InputFormat.TEB, b"TEB" + bytes(32)),
        (InputFormat.NH, b"NH" + bytes(32)),
        (
            InputFormat.CAA,
            b"[TARGET]\nA1=1\nA2=ABC+/=\nB1=0\nB2=\nC1=0\nC2=\nD1=2\nD2=X\nDOCTYPE=NH\n",
        ),
    ):
        with pytest.raises(UnsupportedFormatError) as ref_err:
            convert(BytesSource(payload), io.BytesIO(), options=ConvertOptions(format=fmt))
        assert ref_err.value.offset is None
        assert ref_err.value.reason == ""
        assert isinstance(ref_err.value.context, NoContext)
