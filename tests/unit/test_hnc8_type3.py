"""Unit tests for Stage 4 Step 6: HN/C8 Type-3 (JBIG2) image preflight & composition.

Ports expectations from caj2pdf-rust `hnc8/type3_image.rs` and
`tests/hnc8_type3_pdf.rs` (MIT licence).
"""

from __future__ import annotations

import io
import struct
import zlib

import pypdf
import pytest
from jbig2_test_support import MqEncoder
from test_hnc8_placement_compose import _build_hna_container, _raw_tagged_text

from caj2pdf_py.core.convert import ConvertOptions, convert
from caj2pdf_py.core.error import (
    Hnc8Context,
    Hnc8Stage,
    MalformedError,
    Type3Stage,
    UnsupportedFormatError,
)
from caj2pdf_py.core.hnc8 import (
    ComposeOptions,
    ComposePage,
    convert_source_pages_pdf,
)
from caj2pdf_py.core.iosrc import BytesSource
from caj2pdf_py.core.jbig2 import (
    BITMAP_BASE,
    IntegerProcedure,
    TextHeaderAnomaly,
    TextHeaderPolicy,
)
from caj2pdf_py.core.limits import Limits


def _dib(width: int, height: int, *, hdr_size: int = 40, bpp: int = 1) -> bytes:
    header = struct.pack(
        "<IiiHHIIiiII",
        hdr_size,
        width,
        height,
        1,
        bpp,
        0,
        0,
        11811,
        11811,
        2,
        0,
    )
    return header + bytes([255, 255, 255, 0, 0, 0, 0, 0])


def _wire_seg(num: int, stype: int, body: bytes, refs: list[int] | None = None) -> bytes:
    refs = refs or []
    ret = (1 << (len(refs) + 1)) - 1
    out = bytearray(struct.pack(">IBB", num, stype, (len(refs) << 5) | ret))
    for r in refs:
        out.append(r)
    out.append(1)
    out += struct.pack(">I", len(body)) + body
    return bytes(out)


def _type3_five_segment_payload(
    width: int,
    height: int,
    *,
    text_flags: int = 0x0010,  # TOP_LEFT, 1 strip, OR, strict
) -> bytes:
    glyph = [[True, False], [False, True]]
    e1 = MqEncoder()
    e1.integer(IntegerProcedure.IADH.base(), 2)
    e1.integer(IntegerProcedure.IADW.base(), 2)
    e1.template2(BITMAP_BASE, glyph)
    e1.integer(IntegerProcedure.IADW.base(), None)
    e1.integer(IntegerProcedure.IAEX.base(), 0)
    e1.integer(IntegerProcedure.IAEX.base(), 1)
    s1 = _wire_seg(1, 0, struct.pack(">HbbII", 0x0800, 2, -1, 1, 1) + e1.finish())

    e2 = MqEncoder()
    e2.integer(IntegerProcedure.IAEX.base(), 0)
    e2.integer(IntegerProcedure.IAEX.base(), 1)
    s2 = _wire_seg(2, 0, struct.pack(">HbbII", 0x1802, 2, -1, 1, 0) + e2.finish(), [1])

    et = MqEncoder()
    is_bottom_left = ((text_flags >> 4) & 3) == 0
    et.integer(IntegerProcedure.IADT.base(), -1 if is_bottom_left else 0)
    et.integer(IntegerProcedure.IADT.base(), 0)
    et.integer(IntegerProcedure.IAFS.base(), 0)
    if ((text_flags >> 2) & 3) != 0:
        et.integer(IntegerProcedure.IAIT.base(), 0)
    s3 = _wire_seg(
        3,
        6,
        struct.pack(">IIIIBHI", width, height, 0, 0, 0, text_flags, 1) + et.finish(),
        [2],
    )

    gen = [[False] * width for _ in range(height)]
    gen[height - 1][width - 1] = True
    eg = MqEncoder()
    eg.template2(0, gen)
    s4 = _wire_seg(
        4, 38, struct.pack(">IIIIBBbb", width, height, 0, 0, 0, 2 << 1, 2, -1) + eg.finish()
    )
    s0 = _wire_seg(0, 48, struct.pack(">IIIIBH", width, height, 11811, 11811, 0x01, 0))
    return _dib(width, height) + s0 + s1 + s2 + s3 + s4


def _type3_generic_only_payload(width: int, height: int) -> bytes:
    gen = [[(x == y) for x in range(width)] for y in range(height)]
    eg = MqEncoder()
    eg.template2(0, gen)
    s0 = _wire_seg(0, 48, struct.pack(">IIIIBH", width, height, 11811, 11811, 0x01, 0))
    s1 = _wire_seg(
        1, 38, struct.pack(">IIIIBBbb", width, height, 0, 0, 0, 2 << 1, 2, -1) + eg.finish()
    )
    return _dib(width, height) + s0 + s1


def _extract_first_bilevel_stream(pdf_bytes: bytes) -> bytes:
    marker = b"/BitsPerComponent 1\n"
    idx = pdf_bytes.index(marker)
    s_start = pdf_bytes.index(b"stream\n", idx) + 7
    return zlib.decompress(pdf_bytes[s_start:])


def test_type3_five_segment_and_two_segment_compose_into_pdf() -> None:
    p_text = _type3_five_segment_payload(9, 3, text_flags=0x0010)
    p_gen = _type3_generic_only_payload(4, 3)

    doc = _build_hna_container(
        [
            (_raw_tagged_text([(0, 0, 742, 742)]), [(3, p_text)]),
            (_raw_tagged_text([(0, 0, 742, 742)]), [(3, p_gen)]),
        ],
        header_size=(742, 742),
    )
    out = io.BytesIO()
    report = convert(BytesSource(doc), out, Limits())
    assert report.pages_converted == 2
    assert report.images.type3 == 2

    raw_pdf = out.getvalue()
    pdf = pypdf.PdfReader(io.BytesIO(raw_pdf))
    assert len(pdf.pages) == 2
    # Type-3 is top-first -> positive height in `cm` matrix.
    p0_ops = pdf.pages[0].get_contents().get_data().decode("ascii")  # type: ignore[union-attr]
    cm_line = next(line for line in p0_ops.splitlines() if line.endswith(" cm"))
    vals = [float(v) for v in cm_line.split()[:6]]
    assert vals == pytest.approx([72.0, 0.0, 0.0, 72.0, 0.0, 0.0])

    # Page 1 pixel stream: 9x3 -> 2 bytes/row, text 2x2 diagonal at (0,0) OR pixel (8,2).
    assert _extract_first_bilevel_stream(raw_pdf) == bytes(
        [0b1000_0000, 0x00, 0b0100_0000, 0x00, 0x00, 0b1000_0000]
    )


def test_type3_text_header_anomaly_strict_low_level_vs_convert_default() -> None:
    anom_payload = _type3_five_segment_payload(6, 3, text_flags=0x800C)
    doc = _build_hna_container(
        [(_raw_tagged_text([(0, 0, 742, 742)]), [(3, anom_payload)])],
        header_size=(742, 742),
    )

    # Low-level `convert_source_pages_pdf` defaults to `TextHeaderPolicy.STRICT`.
    with pytest.raises(MalformedError, match="SBRTEMPLATE without SBREFINE") as err:
        convert_source_pages_pdf(BytesSource(doc), io.BytesIO())
    assert isinstance(err.value.context, Hnc8Context)
    assert err.value.context.stage is Type3Stage.TEXT_HEADER
    assert err.value.context.segment == 3

    # Explicit anomaly policy reports `UNUSED_REFINEMENT_TEMPLATE` to visitor.
    seen: list[ComposePage] = []

    class Capture:
        def page(self, p: ComposePage) -> None:
            seen.append(p)

    rep = convert_source_pages_pdf(
        BytesSource(doc),
        io.BytesIO(),
        options=ComposeOptions(
            text_header_policy=TextHeaderPolicy.HNC8_UNUSED_REFINEMENT_TEMPLATE
        ),
        visitor=Capture(),
    )
    assert rep.type3_images == 1
    assert seen[0].images[0].type3_text_header_anomaly is (
        TextHeaderAnomaly.UNUSED_REFINEMENT_TEMPLATE
    )

    # Repeated Type-3 descriptor inherits `type3_text_header_anomaly` (`compose.rs:736-742`).
    dup_doc = _build_hna_container(
        [(_raw_tagged_text([(0, 0, 742, 742)]), [(3, anom_payload), (3, anom_payload)])],
        header_size=(742, 742),
    )
    dup_seen: list[ComposePage] = []

    class CaptureDup:
        def page(self, p: ComposePage) -> None:
            dup_seen.append(p)

    dup_rep = convert_source_pages_pdf(
        BytesSource(dup_doc),
        io.BytesIO(),
        options=ComposeOptions(
            text_header_policy=TextHeaderPolicy.HNC8_UNUSED_REFINEMENT_TEMPLATE
        ),
        visitor=CaptureDup(),
    )
    assert dup_rep.type3_images == 1 and dup_rep.duplicate_image_records == 1
    assert [img.type3_text_header_anomaly for img in dup_seen[0].images] == [
        TextHeaderAnomaly.UNUSED_REFINEMENT_TEMPLATE,
        TextHeaderAnomaly.UNUSED_REFINEMENT_TEMPLATE,
    ]

    # Top-level `convert()` admits the anomaly by default (`operations/convert.rs:82`).
    top = convert(BytesSource(doc), io.BytesIO(), Limits())
    assert top.images.type3 == 1
    with pytest.raises(MalformedError, match="SBRTEMPLATE without SBREFINE"):
        convert(
            BytesSource(doc),
            io.BytesIO(),
            Limits(),
            options=ConvertOptions(text_header_policy=TextHeaderPolicy.STRICT),
        )


def test_type3_dib_and_profile_error_stages() -> None:
    # Too short to hold enclosed JBIG2 segments.
    short_doc = _build_hna_container(
        [(_raw_tagged_text([(0, 0, 742, 742)]), [(3, b"\x00" * 48)])],
        header_size=(742, 742),
    )
    with pytest.raises(MalformedError, match="no enclosed JBIG2 segments") as e1:
        convert(BytesSource(short_doc), io.BytesIO())
    assert isinstance(e1.value.context, Hnc8Context) and e1.value.context.stage is Hnc8Stage.HEADERS

    # DIB width disagrees with JBIG2 page info.
    bad_dim = bytearray(_type3_generic_only_payload(4, 3))
    struct.pack_into("<i", bad_dim, 4, 5)
    dim_doc = _build_hna_container(
        [(_raw_tagged_text([(0, 0, 742, 742)]), [(3, bytes(bad_dim))])],
        header_size=(742, 742),
    )
    with pytest.raises(MalformedError, match="DIB and JBIG2 page dimensions differ") as e2:
        convert(BytesSource(dim_doc), io.BytesIO())
    assert isinstance(e2.value.context, Hnc8Context) and e2.value.context.stage is Hnc8Stage.HEADERS

    # Wrong segment count (1 segment instead of 2 or 5) -> Type3Stage.PROFILE.
    one_seg = _dib(4, 3) + _wire_seg(0, 48, struct.pack(">IIIIBH", 4, 3, 0, 0, 0x01, 0))
    one_doc = _build_hna_container(
        [(_raw_tagged_text([(0, 0, 742, 742)]), [(3, one_seg)])],
        header_size=(742, 742),
    )
    with pytest.raises(UnsupportedFormatError, match="segment count") as e3:
        convert(BytesSource(one_doc), io.BytesIO())
    assert isinstance(e3.value.context, Hnc8Context)
    assert e3.value.context.stage is Type3Stage.PROFILE
