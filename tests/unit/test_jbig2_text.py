"""Unit tests for Stage 4 Step 4: text-region headers, instance pull decoder & composer.

Ports expectations from caj2pdf-rust `tests/jbig2_text_region.rs`,
`jbig2/text_instances/tests.rs`, and `jbig2/text_composer/tests.rs` (MIT licence),
plus exhaustive row-blit vs pixel-by-pixel verification for all 4 operators.
"""

from __future__ import annotations

import struct

import pytest
from jbig2_test_support import MqEncoder

from caj2pdf_py.core.error import MalformedError, UnsupportedFormatError
from caj2pdf_py.core.iosrc import BytesSource, Payload
from caj2pdf_py.core.jbig2 import (
    BITMAP_BASE,
    IAID_BASE,
    DictionaryStores,
    ImportedDictionary,
    IntegerProcedure,
    MqContextBank,
    ReferenceCorner,
    RegionCombination,
    SegmentSpan,
    SymbolCombination,
    SymbolDescriptor,
    SymbolDictionaryDecoder,
    TextComposer,
    TextHeaderAnomaly,
    TextHeaderPolicy,
    TextInstanceDecoder,
    coding_unit_contexts,
    padding_mask,
    read_segment_header,
    read_text_region_header,
    read_text_region_header_with_policy,
)
from caj2pdf_py.core.jbig2.text_composer import _blit_span
from caj2pdf_py.core.jbig2.text_instances import _geometry, _refined_geometry
from caj2pdf_py.core.limits import Limits


def _seg(number: int, seg_type: int, body: bytes, *, refs: list[int] | None = None, page: int = 1):
    refs = refs or []
    ret = (1 << (len(refs) + 1)) - 1
    out = bytearray(struct.pack(">IBB", number, seg_type, (len(refs) << 5) | ret))
    for r in refs:
        out.append(r)
    out.append(page)
    out += struct.pack(">I", len(body)) + body
    return bytes(out)


def _pack(rows: list[list[bool]]) -> bytes:
    out = bytearray()
    for row in rows:
        b = bytearray((len(row) + 7) // 8)
        for x, bit in enumerate(row):
            if bit:
                b[x >> 3] |= 0x80 >> (x & 7)
        out.extend(b)
    return bytes(out)


def test_text_region_header_flags_ds_offset_and_hnc8_anomaly_policy() -> None:
    d_raw = _seg(2, 0, b"")
    d_hdr = read_segment_header(BytesSource(d_raw), SegmentSpan(0, len(d_raw)))

    # Signed 5-bit SBDSOFFSET extremes: -16 (0x10 << 10) and +15 (0x0F << 10).
    for raw_ds, expected_ds in ((0, 0), (1, 1), (15, 15), (16, -16), (31, -1)):
        # Arithmetic, refine=0, log_strips=3 (8 strips), bottom-left, OR, default_pixel=0,
        # SBRTEMPLATE=1 (nonconforming without SBREFINE -> 0x800C | (raw_ds << 10)).
        flags = 0x800C | (raw_ds << 10)
        body = struct.pack(">IIIIBHI", 20, 12, 1, 2, 0, flags, 3) + b"\xff\xac"
        t_raw = _seg(3, 6, body, refs=[2])
        t_hdr = read_segment_header(BytesSource(t_raw), SegmentSpan(0, len(t_raw)))

        with pytest.raises(MalformedError, match="SBRTEMPLATE without SBREFINE"):
            read_text_region_header(BytesSource(t_raw), t_hdr, d_hdr)

        parsed = read_text_region_header_with_policy(
            BytesSource(t_raw),
            t_hdr,
            d_hdr,
            Limits(),
            policy=TextHeaderPolicy.HNC8_UNUSED_REFINEMENT_TEMPLATE,
        )
        assert parsed.anomaly is TextHeaderAnomaly.UNUSED_REFINEMENT_TEMPLATE
        assert parsed.flags.ds_offset == expected_ds
        assert parsed.flags.strips() == 8
        assert parsed.region.combination is RegionCombination.OR

    # Outside the exact 0x800C mask (e.g. default_pixel=1 -> 0x820C), still refused!
    bad_body = struct.pack(">IIIIBHI", 20, 12, 0, 0, 0, 0x820C, 0) + b"\xff\xac"
    bad_raw = _seg(3, 6, bad_body, refs=[2])
    bad_hdr = read_segment_header(BytesSource(bad_raw), SegmentSpan(0, len(bad_raw)))
    with pytest.raises(MalformedError, match="SBRTEMPLATE without SBREFINE"):
        read_text_region_header_with_policy(
            BytesSource(bad_raw),
            bad_hdr,
            d_hdr,
            Limits(),
            policy=TextHeaderPolicy.HNC8_UNUSED_REFINEMENT_TEMPLATE,
        )

    # Huffman flags and refinement AT validation.
    huff_body = struct.pack(">IIIIBHHI", 10, 10, 0, 0, 4, 0x0001, 0x0000, 0)
    huff_raw = _seg(3, 6, huff_body, refs=[2])
    huff_hdr = read_segment_header(BytesSource(huff_raw), SegmentSpan(0, len(huff_raw)))
    hp = read_text_region_header(BytesSource(huff_raw), huff_hdr, d_hdr)
    assert hp.unsupported_feature() == ("Huffman text region", 0)

    # Intermediate / lossless text regions are Unsupported.
    for st in (4, 7):
        raw = _seg(3, st, struct.pack(">IIIIBHI", 4, 4, 0, 0, 0, 0, 0) + b"\xff\xac", refs=[2])
        hdr = read_segment_header(BytesSource(raw), SegmentSpan(0, len(raw)))
        with pytest.raises(UnsupportedFormatError, match="text region segment type"):
            read_text_region_header(BytesSource(raw), hdr, d_hdr)


def test_geometry_corners_transposed_and_negative_odd_refinement_floor() -> None:
    # Non-transposed 4x3 glyph at (s=10, t=20).
    assert _geometry(10, 20, 4, 3, ReferenceCorner.TOP_LEFT, False) == (10, 20, 13)
    assert _geometry(10, 20, 4, 3, ReferenceCorner.BOTTOM_LEFT, False) == (10, 18, 13)
    assert _geometry(10, 20, 4, 3, ReferenceCorner.TOP_RIGHT, False) == (10, 20, 13)
    assert _geometry(10, 20, 4, 3, ReferenceCorner.BOTTOM_RIGHT, False) == (10, 18, 13)
    # Transposed swaps s/t roles and advances along height - 1 = 2.
    assert _geometry(10, 20, 4, 3, ReferenceCorner.TOP_LEFT, True) == (20, 10, 12)
    assert _geometry(10, 20, 4, 3, ReferenceCorner.BOTTOM_RIGHT, True) == (17, 10, 12)

    # T.88 Table 12 mathematical floor for negative odd deltas:
    # floor(-1 / 2) == -1, floor(-3 / 2) == -2.
    sym = SymbolDescriptor(5, 5, 1, 0, 5)
    assert _refined_geometry(sym, -1, -3, 0, 0) == (4, 2, -1, -2)
    with pytest.raises(MalformedError, match="nonpositive"):
        _refined_geometry(sym, -5, 0, 0, 0)


def test_blit_span_matches_naive_pixel_loop_for_all_operators() -> None:
    def naive(
        target: bytearray,
        width: int,
        src: bytes,
        x0: int,
        x1: int,
        sx0: int,
        op: SymbolCombination,
    ) -> None:
        for i in range(x1 - x0):
            tx = x0 + i
            sx = sx0 + i
            sp = (src[sx >> 3] & (0x80 >> (sx & 7))) != 0
            tp = (target[tx >> 3] & (0x80 >> (tx & 7))) != 0
            if op is SymbolCombination.OR:
                out = tp or sp
            elif op is SymbolCombination.AND:
                out = tp and sp
            elif op is SymbolCombination.XOR:
                out = tp != sp
            else:
                out = tp == sp
            mask = 0x80 >> (tx & 7)
            if out:
                target[tx >> 3] |= mask
            else:
                target[tx >> 3] &= ~mask & 0xFF
        target[-1] &= padding_mask(width)

    src = bytes([0xD5, 0x3A, 0x9C, 0xF1, 0x07])
    for op in SymbolCombination:
        for width in (1, 5, 8, 13, 27):
            stride = (width + 7) // 8
            pad = padding_mask(width)
            init = bytearray((i * 73 + 0x5A) & 0xFF for i in range(stride))
            init[-1] &= pad
            for x0 in range(0, width, 3):
                for x1 in range(x0 + 1, width + 1, 4):
                    for sx0 in (0, 1, 5, 8, 11):
                        if sx0 + (x1 - x0) > len(src) * 8:
                            continue
                        fast = bytearray(init)
                        ref = bytearray(init)
                        _blit_span(fast, 0, src, 0, x0, x1, sx0, sx0 + (x1 - x0), op)
                        fast[-1] &= pad
                        naive(ref, width, src, x0, x1, sx0, op)
                        assert fast == ref, (op, width, x0, x1, sx0)


def test_text_instances_and_composer_end_to_end_with_refinement_and_clipping() -> None:
    # Build direct dict (seg 1) exporting one 3x3 cross glyph.
    cross = [
        [False, True, False],
        [True, True, True],
        [False, True, False],
    ]
    e1 = MqEncoder()
    e1.integer(IntegerProcedure.IADH.base(), 3)
    e1.integer(IntegerProcedure.IADW.base(), 3)
    e1.template2(BITMAP_BASE, cross)
    e1.integer(IntegerProcedure.IADW.base(), None)
    e1.integer(IntegerProcedure.IAEX.base(), 0)
    e1.integer(IntegerProcedure.IAEX.base(), 1)
    raw1 = _seg(1, 0, struct.pack(">HbbII", 0x0800, 2, -1, 1, 1) + e1.finish())
    p1 = Payload.from_bytes(raw1)
    s1 = read_segment_header(p1, SegmentSpan(0, len(raw1)))
    imp_store = bytearray()
    r1 = SymbolDictionaryDecoder(
        p1,
        s1,
        None,
        DictionaryStores(b"", 0, imp_store, 0),
        MqContextBank(IAID_BASE, Limits()),
    ).decode()

    # Build refinement dict (seg 2, flags 0x1802) exporting imported `cross` (id=0)
    # plus refined 3x3 solid bar `bar` (id=1).
    bar = [
        [True, True, True],
        [False, False, False],
        [True, True, True],
    ]
    e2 = MqEncoder()
    e2.integer(IntegerProcedure.IADH.base(), 3)
    e2.integer(IntegerProcedure.IADW.base(), 3)
    e2.integer(IntegerProcedure.IAAI.base(), 1)
    e2.iaid(IAID_BASE, 1, 0)
    e2.integer(IntegerProcedure.IARDX.base(), 0)
    e2.integer(IntegerProcedure.IARDY.base(), 0)
    e2.template1(BITMAP_BASE, bar, cross, (0, 0))
    e2.integer(IntegerProcedure.IADW.base(), None)
    e2.integer(IntegerProcedure.IAEX.base(), 0)
    e2.integer(IntegerProcedure.IAEX.base(), 2)
    raw2 = _seg(2, 0, struct.pack(">HbbII", 0x1802, 2, -1, 2, 1) + e2.finish(), refs=[1])
    p2 = Payload.from_bytes(raw2)
    s2 = read_segment_header(p2, SegmentSpan(0, len(raw2)))
    new_store = bytearray()
    c2 = coding_unit_contexts(1)
    assert c2 is not None
    r2 = SymbolDictionaryDecoder(
        p2,
        s2,
        ImportedDictionary(s1, r1),
        DictionaryStores(imp_store, 0, new_store, 0),
        MqContextBank(c2, Limits()),
    ).decode()

    # Text region (seg 3): 10x6, SBREFINE=1, SBRTEMPLATE=1 (0x8002), log_strips=1 (2 strips),
    # TOP_LEFT (1 << 4), OR, ds_offset=+1 (1 << 10) -> flags = 0x8002 | (1<<2) | (1<<4) | (1<<10).
    # 3 instances:
    #   inst 0: strip 0 (T=1, within=0 -> y=1), s=1 -> x=1, id=0 (cross, ri=0), next_s=3
    #   inst 1: same strip, delta_s=2 (+ds_offset 1 -> s=6), within=1 -> y=2, bar refined to 2x2
    #   inst 2: strip 1 (dt=1 -> T=3, within=0 -> y=3), dfs=-2 -> s=-1 (clipped left), cross
    dot = [[True, False], [False, True]]
    flags = 0x8002 | (1 << 2) | (1 << 4) | (1 << 10)
    et = MqEncoder()
    et.integer(IntegerProcedure.IADT.base(), -1)  # initial_strip_t = -(-1) = 1
    et.integer(IntegerProcedure.IADT.base(), 0)   # dt = 0 -> strip_t = 1
    et.integer(IntegerProcedure.IAFS.base(), 1)   # first_s = 1
    et.integer(IntegerProcedure.IAIT.base(), 0)   # t = 1
    et.iaid(IAID_BASE, 1, 0)                      # cross
    et.integer(IntegerProcedure.IARI.base(), 0)
    # inst 1
    et.integer(IntegerProcedure.IADS.base(), 2)   # s = 3 + 2 + 1 = 6
    et.integer(IntegerProcedure.IAIT.base(), 1)   # t = 2
    et.iaid(IAID_BASE, 1, 1)                      # bar
    et.integer(IntegerProcedure.IARI.base(), 1)
    et.integer(IntegerProcedure.IARDW.base(), -1) # 3 - 1 = 2
    et.integer(IntegerProcedure.IARDH.base(), -1) # 3 - 1 = 2
    et.integer(IntegerProcedure.IARDX.base(), 1)  # dx = floor(-1/2) + 1 = 0
    et.integer(IntegerProcedure.IARDY.base(), 1)  # dy = floor(-1/2) + 1 = 0
    et.template1(BITMAP_BASE, dot, bar, (0, 0))
    # end strip 0 -> inst 2 in strip 1
    et.integer(IntegerProcedure.IADS.base(), None)
    et.integer(IntegerProcedure.IADT.base(), 1)   # strip_t = 1 + 1*2 = 3
    et.integer(IntegerProcedure.IAFS.base(), -2)  # first_s = 1 - 2 = -1 (clipped left col!)
    et.integer(IntegerProcedure.IAIT.base(), 0)   # t = 3
    et.iaid(IAID_BASE, 1, 0)                      # cross
    et.integer(IntegerProcedure.IARI.base(), 0)

    t_body = struct.pack(">IIIIBHI", 10, 6, 0, 0, 0, flags, 3) + et.finish()
    raw3 = _seg(3, 6, t_body, refs=[2])
    p3 = Payload.from_bytes(raw3)
    s3 = read_segment_header(p3, SegmentSpan(0, len(raw3)))
    th = read_text_region_header(p3, s3, s2)

    refined_store = bytearray()
    inst_dec = TextInstanceDecoder(
        p3,
        s3,
        th,
        s2,
        r2,
        imp_store,
        0,
        new_store,
        0,
        refined_store,
        0,
        MqContextBank(c2, Limits()),
    )
    region_bmp = bytearray()
    report = TextComposer(
        3, th, r2.catalog.exported_symbols, inst_dec, imp_store, 0, new_store, 0, 0, region_bmp
    ).compose()

    assert (report.width, report.height, report.row_stride, report.packed_bytes) == (10, 6, 2, 12)
    assert report.progress.completed_instances == 3
    assert report.progress.touched_pixels == 9 + 4 + 6  # inst 2 clips x=-1 -> 2x3 = 6 px
    assert inst_dec.progress().ri_zero == 2 and inst_dec.progress().ri_one == 1

    # Expected 10x6 grid constructed manually.
    grid = [[False] * 10 for _ in range(6)]
    for dy in range(3):
        for dx in range(3):
            if cross[dy][dx]:
                grid[1 + dy][1 + dx] = True
            if cross[dy][dx] and -1 + dx >= 0:
                grid[3 + dy][-1 + dx] = True
    for dy in range(2):
        for dx in range(2):
            if dot[dy][dx]:
                grid[2 + dy][6 + dx] = True
    assert bytes(region_bmp) == _pack(grid)
