"""Unit tests for Stage 4 Step 5: JBIG2 5-segment page profile & bytewise OR sink.

Ports expectations from caj2pdf-rust `jbig2/page_profile.rs` and
`tests/jbig2_page_compose.rs` (MIT licence).
"""

from __future__ import annotations

import io
import struct
from dataclasses import replace

import pytest
from jbig2_test_support import MqEncoder

from caj2pdf_py.core.error import (
    U32_MAX,
    Jbig2Context,
    MalformedError,
    UnsupportedFormatError,
)
from caj2pdf_py.core.iosrc import Payload
from caj2pdf_py.core.jbig2 import (
    BITMAP_BASE,
    IAID_BASE,
    CodedSpan,
    DictionaryStores,
    GenericRegionDecoder,
    GenericRegionHeader,
    GenericRegionInfo,
    ImportedDictionary,
    IntegerProcedure,
    MqContextBank,
    PageInfo,
    PageOrSink,
    ReferenceCorner,
    RegionCombination,
    RegionInfo,
    SegmentDirectory,
    SegmentHeader,
    SegmentSpan,
    SymbolCombination,
    SymbolDictionaryDecoder,
    TextComposer,
    TextHeaderAnomaly,
    TextHeaderPolicy,
    TextInstanceDecoder,
    TextRegionFlags,
    TextRegionHeader,
    coding_unit_contexts,
    read_embedded_directory,
    read_generic_region_header,
    read_page_info,
    read_text_region_header_with_policy,
    validate_observed_page_profile,
)
from caj2pdf_py.core.limits import Limits


def _mk_seg(number: int, seg_type: int, refs: tuple[int, ...] = ()) -> SegmentHeader:
    data = SegmentSpan(11, 19) if number == 0 else SegmentSpan(number * 64, 32)
    return SegmentHeader(
        number=number,
        segment_type=seg_type,
        deferred_non_retain=False,
        page_association=1,
        referred_to=refs,
        data=data,
        header_length=11 if number == 0 else 8,
        _retention=b"\x00",
    )


def _sample_inputs() -> tuple[SegmentDirectory, PageInfo, TextRegionHeader, GenericRegionHeader]:
    directory = SegmentDirectory(
        span=SegmentSpan(0, 320),
        segments=(
            _mk_seg(0, 48),
            _mk_seg(1, 0),
            _mk_seg(2, 0, (1,)),
            _mk_seg(3, 6, (2,)),
            _mk_seg(4, 38),
        ),
    )
    page = PageInfo(SegmentSpan(11, 19), 9, 2, 3000, 4000, 0x01, 0, 2, 4)
    text = TextRegionHeader(
        segment=3,
        page_association=1,
        dictionary_segment=2,
        region=RegionInfo(9, 2, 0, 0, RegionCombination.OR),
        flags=TextRegionFlags(
            raw=0,
            huffman=False,
            refine=False,
            log_strips=0,
            reference_corner=ReferenceCorner.TOP_LEFT,
            transposed=False,
            combination=SymbolCombination.OR,
            default_pixel=False,
            ds_offset=0,
            refinement_template=0,
        ),
        anomaly=None,
        huffman_flags=None,
        refinement_at=None,
        instances=7,
        header_bytes=23,
        body=SegmentSpan(215, 9),
    )
    generic = GenericRegionHeader(
        segment=4,
        page_association=1,
        reference_count=0,
        data=SegmentSpan(256, 32),
        info=GenericRegionInfo(9, 2, 0, 0, 0, 2),
        mq_span=CodedSpan(276, 12),
        pixels=18,
    )
    return directory, page, text, generic


def test_observed_page_profile_accepts_valid_and_rejects_deviations() -> None:
    directory, page, text, generic = _sample_inputs()
    profile = validate_observed_page_profile(directory, page, text, generic)
    assert (profile.page().width, profile.page().height) == (9, 2)
    assert (profile.text_segment(), profile.generic_segment()) == (3, 4)
    assert profile.text_header().instances == 7

    # Extra segment, swapped order, wrong reference.
    extra = replace(directory, segments=(*directory.segments, _mk_seg(5, 38)))
    with pytest.raises(UnsupportedFormatError, match="segment count"):
        validate_observed_page_profile(extra, page, text, generic)

    swapped = replace(
        directory,
        segments=(
            directory.segments[0],
            directory.segments[1],
            directory.segments[2],
            directory.segments[4],
            directory.segments[3],
        ),
    )
    with pytest.raises(UnsupportedFormatError, match="segment number/order"):
        validate_observed_page_profile(swapped, page, text, generic)

    bad_ref = replace(
        directory,
        segments=(
            *directory.segments[:3],
            replace(directory.segments[3], referred_to=(1,)),
            directory.segments[4],
        ),
    )
    with pytest.raises(MalformedError, match="unexpected segment references") as e:
        validate_observed_page_profile(bad_ref, page, text, generic)
    assert e.value.context == Jbig2Context(segment=3)

    # Every non-0x01 page flag, non-zero striping, and unknown height.
    for flags in (0x80, 0x00, 0x03, 0x05, 0x09, 0x11, 0x21, 0x41):
        with pytest.raises(UnsupportedFormatError, match="page flags or striping"):
            validate_observed_page_profile(directory, replace(page, flags_raw=flags), text, generic)
    for striping in (1, 0x8000, 0x8001):
        with pytest.raises(UnsupportedFormatError, match="page flags or striping"):
            validate_observed_page_profile(
                directory, replace(page, striping_raw=striping), text, generic
            )
    with pytest.raises(UnsupportedFormatError, match="unknown page height"):
        validate_observed_page_profile(directory, replace(page, height=U32_MAX), text, generic)

    # Non-full-page or non-OR region operator rejected.
    with pytest.raises(UnsupportedFormatError, match="text external operator"):
        validate_observed_page_profile(
            directory,
            page,
            replace(text, region=replace(text.region, combination=RegionCombination.XOR)),
            generic,
        )
    with pytest.raises(UnsupportedFormatError, match="generic region x"):
        validate_observed_page_profile(
            directory, page, text, replace(generic, info=replace(generic.info, x=1))
        )

    # Forged zero width & anomaly passthrough.
    with pytest.raises(MalformedError, match="zero page dimension") as zw:
        validate_observed_page_profile(directory, replace(page, width=0), text, generic)
    assert str(zw.value) == "malformed JBIG2, segment 0: zero page dimension"

    anom = replace(
        text,
        flags=replace(text.flags, raw=0xA40C, refinement_template=1),
        anomaly=TextHeaderAnomaly.UNUSED_REFINEMENT_TEMPLATE,
    )
    p_anom = validate_observed_page_profile(directory, page, anom, generic)
    assert p_anom.text_header_anomaly() is TextHeaderAnomaly.UNUSED_REFINEMENT_TEMPLATE


def _wire_seg(num: int, stype: int, body: bytes, refs: list[int] | None = None) -> bytes:
    refs = refs or []
    ret = (1 << (len(refs) + 1)) - 1
    out = bytearray(struct.pack(">IBB", num, stype, (len(refs) << 5) | ret))
    for r in refs:
        out.append(r)
    out.append(1)
    out += struct.pack(">I", len(body)) + body
    return bytes(out)


def test_full_five_segment_page_or_compose_and_arming_guard() -> None:
    # Full 9x3 page = text glyph at (0, 0) OR generic diagonal pattern, with io_chunk_bytes=1.
    glyph = [[True, False, True], [False, True, False]]
    e1 = MqEncoder()
    e1.integer(IntegerProcedure.IADH.base(), 2)
    e1.integer(IntegerProcedure.IADW.base(), 3)
    e1.template2(BITMAP_BASE, glyph)
    e1.integer(IntegerProcedure.IADW.base(), None)
    e1.integer(IntegerProcedure.IAEX.base(), 0)
    e1.integer(IntegerProcedure.IAEX.base(), 1)
    s1 = _wire_seg(1, 0, struct.pack(">HbbII", 0x0800, 2, -1, 1, 1) + e1.finish())

    e2 = MqEncoder()
    e2.integer(IntegerProcedure.IAEX.base(), 0)
    e2.integer(IntegerProcedure.IAEX.base(), 1)
    s2 = _wire_seg(2, 0, struct.pack(">HbbII", 0x1802, 2, -1, 1, 0) + e2.finish(), [1])

    # Text region with HN/C8 unused refinement template anomaly (0x800C: 8 strips, bottom-left, OR).
    et = MqEncoder()
    et.integer(IntegerProcedure.IADT.base(), -1)  # strip_t = 1 (bottom of 2px glyph -> y=0)
    et.integer(IntegerProcedure.IADT.base(), 0)
    et.integer(IntegerProcedure.IAFS.base(), 0)
    et.integer(IntegerProcedure.IAIT.base(), 0)
    # 1 exported symbol -> code_len = 0 (0 IAID bits), SBREFINE = 0
    s3 = _wire_seg(3, 6, struct.pack(">IIIIBHI", 9, 3, 0, 0, 0, 0x800C, 1) + et.finish(), [2])

    gen_rows = [
        [False, False, False, False, False, False, False, False, True],
        [True, False, False, False, False, False, False, False, False],
        [False, True, False, True, False, False, False, False, True],
    ]
    eg = MqEncoder()
    eg.template2(0, gen_rows)
    s4 = _wire_seg(4, 38, struct.pack(">IIIIBBbb", 9, 3, 0, 0, 0, 2 << 1, 2, -1) + eg.finish())

    s0 = _wire_seg(0, 48, struct.pack(">IIIIBH", 9, 3, 11811, 11811, 0x01, 0))
    stream = s0 + s1 + s2 + s3 + s4
    payload = Payload.from_bytes(stream)
    limits = Limits(io_chunk_bytes=1)

    directory = read_embedded_directory(payload, SegmentSpan(0, len(stream)), limits)
    page = read_page_info(payload, directory.segments[0], limits)
    text_hdr = read_text_region_header_with_policy(
        payload,
        directory.segments[3],
        directory.segments[2],
        limits,
        policy=TextHeaderPolicy.HNC8_UNUSED_REFINEMENT_TEMPLATE,
    )
    gen_hdr = read_generic_region_header(payload, directory.segments[4], limits)
    profile = validate_observed_page_profile(directory, page, text_hdr, gen_hdr)

    imp, new, ref, txt_bmp = bytearray(), bytearray(), bytearray(), bytearray()
    rep1 = SymbolDictionaryDecoder(
        payload,
        directory.segments[1],
        None,
        DictionaryStores(b"", 0, imp, 0),
        MqContextBank(IAID_BASE, limits),
        limits,
    ).decode()
    ctx2 = coding_unit_contexts(0)
    assert ctx2 is not None
    rep2 = SymbolDictionaryDecoder(
        payload,
        directory.segments[2],
        ImportedDictionary(directory.segments[1], rep1),
        DictionaryStores(imp, 0, new, 0),
        MqContextBank(ctx2, limits),
        limits,
    ).decode()
    inst = TextInstanceDecoder(
        payload,
        directory.segments[3],
        text_hdr,
        directory.segments[2],
        rep2,
        imp,
        0,
        new,
        0,
        ref,
        0,
        MqContextBank(ctx2, limits),
        limits,
        policy=TextHeaderPolicy.HNC8_UNUSED_REFINEMENT_TEMPLATE,
    )
    txt_rep = TextComposer(
        3, text_hdr, rep2.catalog.exported_symbols, inst, imp, 0, new, 0, 0, txt_bmp, limits
    ).compose()

    # Writing before arming fails and records located failure in `take_failure()`.
    unarmed = PageOrSink(profile, txt_rep, txt_bmp, io.BytesIO(), limits)
    with pytest.raises(MalformedError, match="take_failure"):
        unarmed.write(b"\x00")
    assert unarmed.take_failure() is not None

    # Nonzero padding bit rejected.
    pad_bad_sink = PageOrSink(profile, txt_rep, txt_bmp, io.BytesIO(), limits)
    pad_bad_sink.arm_checked_header(gen_hdr)
    pad_bad_sink.write(b"\x00")
    with pytest.raises(MalformedError, match="take_failure"):
        pad_bad_sink.write(b"\x01")  # bit 0 is padding for width=9!
    pad_err = pad_bad_sink.take_failure()
    assert pad_err is not None and pad_err.reason == "nonzero row padding" and pad_err.offset == 1

    # Complete armed composition produces exact OR of text + generic rows.
    out = io.BytesIO()
    or_sink = PageOrSink(profile, txt_rep, txt_bmp, out, limits)
    gdec = GenericRegionDecoder(
        payload, directory.segments[4], MqContextBank(1024, limits), or_sink, limits
    )
    gdec.arm_page_output(profile.generic_header())
    while gdec.decode_next_row():
        pass
    grep = gdec.finish()
    prep = or_sink.finish(grep)
    assert prep.text_header_anomaly is TextHeaderAnomaly.UNUSED_REFINEMENT_TEMPLATE
    assert prep.progress.rows_written == 3 and prep.progress.max_request_bytes == 1
    assert out.getvalue() == bytes(
        [
            0b1010_0000,
            0b1000_0000,  # row 0: text 101..... | gen ........1
            0b1100_0000,
            0b0000_0000,  # row 1: text .1...... | gen 1........
            0b0101_0000,
            0b1000_0000,  # row 2: text 00000000 | gen .1.1....1
        ]
    )
