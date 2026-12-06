"""Unit tests for Stage 4 Step 2: template-2 generic & template-1 refinement decoders.

Ports hand-derived expectations from caj2pdf-rust `jbig2/generic.rs`,
`jbig2/refinement.rs`, `tests/jbig2_generic.rs`, `tests/jbig2_refinement.rs`,
and `tests/jbig2_refinement_faults.rs` (MIT licence), and verifies exact
bit/register/context/error parity between the Numba kernel and pure Python.
"""

from __future__ import annotations

import io
import struct

import pytest
from jbig2_test_support import MqEncoder

from caj2pdf_py.core.error import (
    U32_MAX,
    Jbig2Context,
    LimitExceededError,
    MalformedError,
    OperationCancelledError,
    TruncatedError,
    UnsupportedFormatError,
)
from caj2pdf_py.core.iosrc import BytesSource, CancelAfter, Payload
from caj2pdf_py.core.jbig2 import (
    BITMAP_BASE,
    IAID_BASE,
    INVALID_MARKER,
    MISSING_TERMINATOR,
    REFERENCE_OUTPUT,
    CodedSpan,
    GenericRegionDecoder,
    IntegerProcedure,
    IntegerValue,
    MqContextBank,
    MqDecoder,
    RefinementDecoder,
    RefinementProgress,
    RefinementReference,
    RefinementRequest,
    SegmentSpan,
    SymbolDescriptor,
    decode_integer,
    read_generic_region_header,
    read_segment_header,
    template1_context,
    template2_context,
)
from caj2pdf_py.core.jbig2.refinement import _cache_slot
from caj2pdf_py.core.limits import Limits


def _seg38(body: bytes, *, number: int = 4, seg_type: int = 38) -> bytes:
    header = struct.pack(">IBBBBI", number, seg_type, 0x01, 1, 0, 0)
    del header
    return struct.pack(">IBBBI", number, seg_type, 0x01, 1, len(body)) + body


def _pack_rows(rows: list[list[bool]]) -> bytes:
    out = bytearray()
    for row in rows:
        stride = (len(row) + 7) // 8
        buf = bytearray(stride)
        for x, bit in enumerate(row):
            if bit:
                buf[x >> 3] |= 0x80 >> (x & 7)
        out.extend(buf)
    return bytes(out)


def _pattern(width: int, height: int, seed: int) -> list[list[bool]]:
    state = seed
    rows: list[list[bool]] = []
    for _ in range(height):
        row: list[bool] = []
        for _ in range(width):
            state = (state * 1_103_515_245 + 12_345) & 0x7FFF_FFFF
            row.append((state % 5) in (0, 2))
        rows.append(row)
    return rows


# --- Generic region tests (`generic.rs`) ---


def test_template2_hand_derived_bits_and_edges() -> None:
    two = bytes([0b1010_0000])
    one = bytes([0b0111_1000])
    curr = bytes([0b1100_0000])
    assert template2_context(two, one, curr, 5, 2) == 319
    assert template2_context(two, one, curr, 5, 4) == 112
    assert template2_context(two, one, curr, 5, 0) == 268
    assert template2_context(b"\x00", b"\x00", b"\x00", 1, 0) == 0

    positions = [
        (0, 2, 1 << 9),
        (0, 3, 1 << 8),
        (0, 4, 1 << 7),
        (1, 1, 1 << 6),
        (1, 2, 1 << 5),
        (1, 3, 1 << 4),
        (1, 4, 1 << 3),
        (1, 5, 1 << 2),
        (2, 1, 1 << 1),
        (2, 2, 1),
    ]
    for row_idx, col, expected in positions:
        rows = [bytearray(1), bytearray(1), bytearray(1)]
        rows[row_idx][0] = 0x80 >> col
        assert template2_context(rows[0], rows[1], rows[2], 7, 3) == expected


def test_generic_header_validation_and_limits() -> None:
    def parse(body: bytes, *, seg_type: int = 38, limits: Limits | None = None):
        raw = _seg38(body, number=9, seg_type=seg_type)
        hdr = read_segment_header(BytesSource(raw), SegmentSpan(0, len(raw)))
        return read_generic_region_header(BytesSource(raw), hdr, limits or Limits())

    good_head = struct.pack(">IIIIBBbb", 10, 4, 2, 3, 0, 2 << 1, 2, -1)
    good = parse(good_head + b"\xff\xac")
    assert (good.info.width, good.info.height, good.info.x, good.info.y) == (10, 4, 2, 3)
    assert (good.info.row_stride, good.pixels, good.mq_span.length) == (2, 40, 2)

    with pytest.raises(UnsupportedFormatError, match="segment type"):
        parse(good_head + b"\xff\xac", seg_type=39)

    with pytest.raises(TruncatedError) as short_flags:
        parse(good_head[:17])
    assert short_flags.value.context == Jbig2Context(segment=9)
    assert short_flags.value.reason == "generic flags"

    with pytest.raises(TruncatedError, match="template-2 adaptive pixel"):
        parse(good_head[:19])

    for flag_byte, exc_cls, msg in (
        (0x10 | (2 << 1), MalformedError, "generic reserved flags"),
        (0x01 | (2 << 1), UnsupportedFormatError, "MMR generic coding"),
        (0 << 1, UnsupportedFormatError, "generic template"),
        (0x08 | (2 << 1), UnsupportedFormatError, "typical prediction"),
    ):
        bad = struct.pack(">IIIIBBbb", 10, 4, 0, 0, 0, flag_byte, 2, -1) + b"\xff\xac"
        with pytest.raises(exc_cls, match=msg):
            parse(bad)

    for w, h, x, y, rf, ax, ay, exc_cls, msg in (
        (0, 4, 0, 0, 0, 2, -1, MalformedError, "zero region dimension"),
        (10, 4, U32_MAX, 0, 0, 2, -1, MalformedError, "x plus width overflows"),
        (10, 4, 0, U32_MAX, 0, 2, -1, MalformedError, "y plus height overflows"),
        (10, 4, 0, 0, 0x08, 2, -1, MalformedError, "region reserved flags"),
        (10, 4, 0, 0, 5, 2, -1, MalformedError, "region combination operator"),
        (10, 4, 0, 0, 0, 0, 0, MalformedError, "undecoded pixel"),
        (10, 4, 0, 0, 0, 0, 1, MalformedError, "undecoded pixel"),
        (10, 4, 0, 0, 0, -1, -1, UnsupportedFormatError, "adaptive pixel"),
    ):
        body = struct.pack(">IIIIBBbb", w, h, x, y, rf, 2 << 1, ax, ay) + b"\xff\xac"
        with pytest.raises(exc_cls, match=msg):
            parse(body)

    with pytest.raises(TruncatedError, match="MQ terminal pair"):
        parse(good_head + b"\xff")
    with pytest.raises(LimitExceededError):
        parse(good_head + b"\xff\xac", limits=Limits(max_image_pixels=39))
    with pytest.raises(LimitExceededError):
        parse(good_head + b"\xff\xac", limits=Limits(max_output_bytes=7))
    with pytest.raises(LimitExceededError):
        parse(good_head + b"\xff\xac", limits=Limits(max_allocation_bytes=2000))


@pytest.mark.parametrize(("width", "height", "seed"), [(1, 1, 1), (13, 9, 42), (37, 15, 999)])
def test_generic_numba_and_python_parity(width: int, height: int, seed: int) -> None:
    rows = _pattern(width, height, seed)
    expected = _pack_rows(rows)
    enc = MqEncoder()
    enc.template2(0, rows)
    mq_bytes = enc.finish()

    head = struct.pack(">IIIIBBbb", width, height, 0, 0, 0, 2 << 1, 2, -1)
    raw = _seg38(head + mq_bytes, number=3)
    base_offset = 100
    payload = Payload(base_offset, raw)
    hdr = read_segment_header(payload, SegmentSpan(base_offset, len(raw)))

    results = []
    for use_numba in (False, True):
        bank = MqContextBank(1024, Limits())
        # Dirty bank beforehand to prove `GenericRegionDecoder` resets contexts.
        bank.state_index[7] = 19
        bank.mps[7] = 1
        sink = io.BytesIO()
        dec = GenericRegionDecoder(payload, hdr, bank, sink, Limits(), use_numba=use_numba)
        count = 0
        while dec.decode_next_row():
            count += 1
        assert count == height
        report = dec.finish()
        assert sink.getvalue() == expected
        with pytest.raises(MalformedError, match="already finished"):
            dec.finish()
        results.append((report, bytes(bank.state_index), bytes(bank.mps)))

    assert results[0] == results[1]


def test_generic_error_parity_and_cancellation() -> None:
    head = struct.pack(">IIIIBBbb", 16, 4, 0, 0, 0, 2 << 1, 2, -1)
    for bad_mq, expected_reason in (
        (b"\x00\x00", MISSING_TERMINATOR),
        (b"\x00\xff\x90\xff\xac", INVALID_MARKER),
    ):
        raw = _seg38(head + bad_mq, number=5)
        payload = Payload(50, raw)
        hdr = read_segment_header(payload, SegmentSpan(50, len(raw)))
        errs = []
        for use_numba in (False, True):
            bank = MqContextBank(1024, Limits())
            dec = GenericRegionDecoder(
                payload, hdr, bank, io.BytesIO(), Limits(), use_numba=use_numba
            )
            with pytest.raises(MalformedError) as caught:
                while dec.decode_next_row():
                    pass
                dec.finish()
            errs.append(
                (
                    caught.value.offset,
                    caught.value.reason,
                    caught.value.context,
                    bytes(bank.state_index),
                    bytes(bank.mps),
                )
            )
        assert errs[0][1] == expected_reason
        assert errs[0] == errs[1]

    # Wrong context bank size, premature finish, and per-row cancellation.
    enc = MqEncoder()
    enc.template2(0, _pattern(8, 3, 7))
    raw = _seg38(struct.pack(">IIIIBBbb", 8, 3, 0, 0, 0, 2 << 1, 2, -1) + enc.finish(), number=6)
    payload = Payload.from_bytes(raw)
    hdr = read_segment_header(payload, SegmentSpan(0, len(raw)))

    with pytest.raises(MalformedError, match="1024 generic MQ contexts"):
        GenericRegionDecoder(payload, hdr, MqContextBank(512, Limits()), io.BytesIO())

    dec = GenericRegionDecoder(payload, hdr, MqContextBank(1024, Limits()), io.BytesIO())
    assert dec.decode_next_row() is True
    with pytest.raises(MalformedError, match="not all generic rows"):
        dec.finish()

    # Cancel on row 2 on the Numba path.
    cancel = CancelAfter(8)
    dec_c = GenericRegionDecoder(
        payload, hdr, MqContextBank(1024, Limits()), io.BytesIO(), Limits(), cancel, use_numba=True
    )
    with pytest.raises(OperationCancelledError):
        while dec_c.decode_next_row():
            pass


# --- Refinement decoder tests (`refinement.rs`) ---


def test_template1_figure13_hand_derived_bits_and_cache_slots() -> None:
    mappings = [
        (0, 0, 0x80),
        (0, 0, 0x40),
        (0, 0, 0x20),
        (1, 0, 0x80),
        (2, 0, 0x40),
        (2, 1, 0x80),
        (2, 1, 0x40),
        (2, 1, 0x20),
        (2, 2, 0x40),
        (2, 2, 0x20),
    ]
    for bit, (plane, row, mask) in enumerate(mappings):
        above = bytearray(1)
        curr = bytearray(1)
        ref = [bytearray(1), bytearray(1), bytearray(1)]
        if plane == 0:
            above[0] = mask
        elif plane == 1:
            curr[0] = mask
        else:
            ref[row][0] = mask
        got = template1_context(above, curr, 3, ref, [0, 1, 2], 3, 1, 1, 1)
        assert got == (1 << (9 - bit)), bit

    above_ff = b"\xff"
    curr_ff = b"\xff"
    ref_ff = [bytearray(b"\xff"), bytearray(b"\xff"), bytearray(b"\xff")]
    left = template1_context(above_ff, curr_ff, 1, ref_ff, [0, 1, 2], 1, 0, 1, 0)
    assert (left & ((1 << 9) | (1 << 6) | (1 << 7))) == 0
    for rx in (-2, 2):
        assert (template1_context(above_ff, curr_ff, 1, ref_ff, [0, 1, 2], 1, rx, 1, 0) & 0x3F) == 0
    assert (template1_context(above_ff, curr_ff, 1, ref_ff, [0, 1, 2], 1, 0, -1, 0) & 0x3F) == 2
    assert (template1_context(above_ff, curr_ff, 1, ref_ff, [0, 1, 2], 1, 0, 3, 0) & 0x3F) == 32

    for center in (*range(-7, 8), -(1 << 31), (1 << 32) + (1 << 31)):
        assert sorted(_cache_slot(center + d) for d in (-1, 0, 1)) == [0, 1, 2]


def test_refinement_chaining_interleaved_integers_and_numba_parity() -> None:
    ext_rows = _pattern(11, 7, 13)
    ext_bytes = b"\xaa\xbb" + _pack_rows(ext_rows)
    ext_sym = SymbolDescriptor(11, 7, 2, 0, len(ext_rows) * 2)

    t1_rows = _pattern(13, 9, 29)
    t2_rows = _pattern(9, 6, 71)
    enc = MqEncoder()
    enc.template1(BITMAP_BASE, t1_rows, ext_rows, (-1, 2))
    enc.integer(IntegerProcedure.IARDX.base(), -5)
    enc.template1(BITMAP_BASE, t2_rows, t1_rows, (2, -1))
    mq_bytes = enc.finish()

    outputs = []
    for use_numba in (False, True):
        bank = MqContextBank(IAID_BASE + 2, Limits())
        mq = MqDecoder(Payload.from_bytes(mq_bytes), CodedSpan(0, len(mq_bytes)), bank, Limits())
        # Prefilled output buffer: relative offsets still start at 0 (`refinement.rs:64-65`).
        store = bytearray(b"\xde\xad\xbe")
        store_base = len(store)
        dec = RefinementDecoder(mq, store, Limits(), use_numba=use_numba)

        r1 = dec.decode_bitmap(
            ext_bytes,
            RefinementRequest(13, 9, 1, False, -1, 2, RefinementReference(2, ext_sym)),
        )
        assert r1.target == SymbolDescriptor(13, 9, 2, 0, 18)
        assert store[store_base:] == _pack_rows(t1_rows)

        assert decode_integer(dec.mq, IntegerProcedure.IARDX) == IntegerValue.signed(-5)

        r2 = dec.decode_bitmap(
            REFERENCE_OUTPUT,
            RefinementRequest(9, 6, 1, False, 2, -1, RefinementReference(store_base, r1.target)),
        )
        assert r2.target == SymbolDescriptor(9, 6, 2, 18, 12)
        assert store[store_base + 18 :] == _pack_rows(t2_rows)
        snap = mq.finish(enc.decisions)
        outputs.append((bytes(store), r1, r2, snap, bytes(bank.state_index), bytes(bank.mps)))

    assert outputs[0] == outputs[1]


def test_refinement_faults_and_limits() -> None:
    limits = Limits()
    small_bank = MqContextBank(BITMAP_BASE + 1023, limits)
    small_mq = MqDecoder(Payload.from_bytes(b"\xff\xac"), CodedSpan(0, 2), small_bank, limits)
    with pytest.raises(MalformedError, match="GR context range"):
        RefinementDecoder(small_mq, bytearray(), limits)

    bank = MqContextBank(IAID_BASE + 2, limits)
    mq = MqDecoder(Payload.from_bytes(b"\x00\xff\xac"), CodedSpan(0, 3), bank, limits)
    sym = SymbolDescriptor(1, 1, 1, 0, 1)
    req = RefinementRequest(1, 1, 1, False, 0, 0, RefinementReference(0, sym))

    # Completed bitmap cap at u32::MAX (`refinement.rs:474-521`).
    capped = RefinementDecoder(
        mq, bytearray(), limits, previous=RefinementProgress(completed_bitmaps=U32_MAX)
    )
    with pytest.raises(LimitExceededError) as lim:
        capped.decode_bitmap(b"\x00", req)
    assert (lim.value.resource, lim.value.limit, lim.value.attempted) == (
        "completed bitmaps",
        U32_MAX,
        U32_MAX + 1,
    )

    dec = RefinementDecoder(mq, bytearray(), limits)
    for bad_req, exc_cls, msg in (
        (
            RefinementRequest(1, 1, 0, False, 0, 0, RefinementReference(0, sym)),
            UnsupportedFormatError,
            "refinement template",
        ),
        (
            RefinementRequest(1, 1, 1, True, 0, 0, RefinementReference(0, sym)),
            UnsupportedFormatError,
            "TPGRON",
        ),
        (
            RefinementRequest(0, 1, 1, False, 0, 0, RefinementReference(0, sym)),
            UnsupportedFormatError,
            "zero bitmap dimension",
        ),
        (
            RefinementRequest(
                1, 1, 1, False, 0, 0, RefinementReference(0, SymbolDescriptor(1, 1, 2, 0, 2))
            ),
            MalformedError,
            "noncanonical reference row stride",
        ),
        (
            RefinementRequest(
                1, 1, 1, False, 0, 0, RefinementReference(0, SymbolDescriptor(1, 1, 1, 0, 2))
            ),
            MalformedError,
            "reference stored byte length",
        ),
        (
            RefinementRequest(1, 1, 1, False, 0, 0, RefinementReference(1, sym)),
            MalformedError,
            "reference outside its store",
        ),
    ):
        with pytest.raises(exc_cls, match=msg):
            dec.decode_bitmap(b"\x00", bad_req)

    # Cancel before row 0.
    cancelled_dec = RefinementDecoder(mq, bytearray(), limits, CancelAfter(0))
    with pytest.raises(OperationCancelledError):
        cancelled_dec.decode_bitmap(b"\x00", req)
