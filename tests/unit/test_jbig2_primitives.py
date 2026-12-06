"""Unit tests for Stage 4 Step 1: JBIG2 framing, directory, page info, MQ, integer, IAID.

Ports hand-derived expectations from caj2pdf-rust `jbig2/mq.rs`, `jbig2/integer.rs`,
`jbig2/iaid/tests.rs`, `tests/jbig2_segment_header.rs`, `tests/jbig2_directory.rs`,
and `tests/jbig2_page_info.rs` (MIT licence).
"""

from __future__ import annotations

import struct

import pytest
from jbig2_test_support import MqEncoder

from caj2pdf_py.core.error import (
    Jbig2Context,
    LimitExceededError,
    MalformedError,
    OperationCancelledError,
    TruncatedError,
    UnsupportedFormatError,
)
from caj2pdf_py.core.iosrc import BytesSource, CancelAfter, Payload
from caj2pdf_py.core.jbig2 import (
    CONTEXTS_PER_PROCEDURE,
    EMPTY_SYMBOL_SET,
    IAID_BASE,
    INTEGER_CONTEXT_COUNT,
    INVALID_CONTEXT,
    INVALID_MARKER,
    MISSING_TERMINATOR,
    OUT_OF_BAND,
    SYMBOL_ARRAY_LENGTH,
    SYMBOL_COUNT,
    SYMBOL_OUT_OF_RANGE,
    CodedSpan,
    IntegerProcedure,
    IntegerValue,
    MqContextBank,
    MqContextState,
    MqDecoder,
    SegmentSpan,
    checked_symbol_index,
    decode_iaid,
    decode_integer,
    read_embedded_directory,
    read_page_info,
    read_segment_header,
)
from caj2pdf_py.core.jbig2.integer import MAX_DECISIONS, _take
from caj2pdf_py.core.limits import Limits


def _seg(
    number: int,
    seg_type: int,
    *,
    page: int = 1,
    long_page: bool = False,
    deferred: bool = False,
    refs: list[int] | None = None,
    retain_self: bool = True,
    retain_refs: list[bool] | None = None,
    data: bytes = b"",
    force_long_refs: bool = False,
) -> bytes:
    refs = refs or []
    rrefs = [True] * len(refs) if retain_refs is None else retain_refs
    assert len(rrefs) == len(refs)
    flags = (seg_type & 0x3F) | (0x40 if long_page else 0) | (0x80 if deferred else 0)
    out = bytearray(struct.pack(">IB", number, flags))
    if len(refs) <= 4 and not force_long_refs:
        ret = 1 if retain_self else 0
        for i, keep in enumerate(rrefs):
            if keep:
                ret |= 1 << (i + 1)
        out.append((len(refs) << 5) | ret)
    else:
        out += struct.pack(">I", (7 << 29) | len(refs))
        ret_len = (len(refs) + 1 + 7) // 8
        ret_buf = bytearray(ret_len)
        if retain_self:
            ret_buf[0] |= 1
        for i, keep in enumerate(rrefs):
            if keep:
                bit = i + 1
                ret_buf[bit // 8] |= 1 << (bit % 8)
        out += ret_buf
    ref_width = 1 if number <= 256 else (2 if number <= 65_536 else 4)
    for ref in refs:
        out += ref.to_bytes(ref_width, "big")
    out += page.to_bytes(4 if long_page else 1, "big")
    out += struct.pack(">I", len(data))
    out += data
    return bytes(out)


def _whole(data: bytes) -> CodedSpan:
    return CodedSpan(0, len(data))


# --- MQ tests (`mq.rs:262-308`) ---


def test_mq_init_markers_stuffing_and_context_bounds() -> None:
    limits = Limits()
    with pytest.raises(MalformedError) as empty_bank:
        MqContextBank(0, limits)
    assert empty_bank.value.reason == INVALID_CONTEXT

    bank = MqContextBank(1, limits)
    with pytest.raises(MalformedError, match="two terminal bytes"):
        MqDecoder(Payload.from_bytes(b"\xff"), CodedSpan(0, 1), bank, limits)

    with pytest.raises(MalformedError) as bad_marker:
        MqDecoder(Payload.from_bytes(b"\xff\x90"), CodedSpan(0, 2), bank, limits)
    assert (bad_marker.value.offset, bad_marker.value.reason) == (1, INVALID_MARKER)

    # Terminal marker at initialization synthesizes one bit-fill.
    term = MqDecoder(Payload.from_bytes(b"\xff\xac"), CodedSpan(0, 2), bank, limits)
    assert term.snapshot().synthesized_inputs == 1
    term.finish(0)

    # Stuffed 0xFF followed by data byte <= 0x8F consumes 7 bits.
    stuffed = MqDecoder(Payload.from_bytes(b"\xff\x7f\xff\xac"), CodedSpan(0, 4), bank, limits)
    assert (stuffed.bp, stuffed.current_byte) == (1, 0x7F)
    with pytest.raises(MalformedError) as bad_cnt:
        stuffed.finish(1)
    assert bad_cnt.value.reason == SYMBOL_COUNT

    # Unknown context index rejected before touching stream.
    dec = MqDecoder(Payload.from_bytes(b"\x00\xff\xac"), CodedSpan(0, 3), bank, limits)
    with pytest.raises(MalformedError) as bad_cx:
        dec.decode_bit(1)
    assert bad_cx.value.reason == INVALID_CONTEXT


def test_mq_zero_copy_numpy_view_over_bytearray_bank() -> None:
    import numpy as np

    bank = MqContextBank(8, Limits())
    s_view = np.frombuffer(bank.state_index, dtype=np.uint8)
    m_view = np.frombuffer(bank.mps, dtype=np.uint8)
    assert s_view.flags.writeable and m_view.flags.writeable
    s_view[3] = 17
    m_view[3] = 1
    assert bank.get(3) == MqContextState(17, True)
    bank.reset()
    assert bank.get(3) == MqContextState(0, False)


# --- Integer tests (`integer.rs:133-468`) ---


def _decode_int_decisions(
    procedure: IntegerProcedure, decisions: list[tuple[int, bool]]
) -> tuple[IntegerValue, list[MqContextState]]:
    enc = MqEncoder()
    for cx, bit in decisions:
        enc.encode(procedure.base() + cx, bit)
    data = enc.finish()
    bank = MqContextBank(INTEGER_CONTEXT_COUNT, Limits())
    dec = MqDecoder(Payload.from_bytes(data), _whole(data), bank, Limits())
    val = decode_integer(dec, procedure)
    assert dec.snapshot().symbols_decoded == len(decisions)
    dec.finish(len(decisions))
    states = [bank.get(i) for i in range(INTEGER_CONTEXT_COUNT)]
    return val, [s for s in states if s is not None]


def _assert_only_used_contexts_moved(
    procedure: IntegerProcedure,
    decisions: list[tuple[int, bool]],
    states: list[MqContextState],
) -> None:
    base = procedure.base()
    seen: set[int] = set()
    for cx, bit in decisions:
        if bit and cx not in seen:
            assert states[base + cx] != MqContextState(), cx
        seen.add(cx)
    for i, st in enumerate(states):
        if not (i >= base and (i - base) in seen):
            assert st == MqContextState(), i


def test_integer_annex_a2_example_bands_rollover_and_banks() -> None:
    # Annex A.2: 0101000 is IADW 12 in contexts [1, 2, 5, 10, 21, 42, 84].
    coded = list(zip([1, 2, 5, 10, 21, 42, 84], [c == "1" for c in "0101000"], strict=True))
    val, states = _decode_int_decisions(IntegerProcedure.IADW, coded)
    assert val == IntegerValue.signed(12)
    _assert_only_used_contexts_moved(IntegerProcedure.IADW, coded, states)

    cases = [
        ("00", "00", IntegerValue.signed(0)),
        ("00", "11", IntegerValue.signed(3)),
        ("10", "00", OUT_OF_BAND),
        ("10", "01", IntegerValue.signed(-1)),
        ("10", "11", IntegerValue.signed(-3)),
        ("010", "0000", IntegerValue.signed(4)),
        ("010", "1111", IntegerValue.signed(19)),
        ("110", "0000", IntegerValue.signed(-4)),
        ("110", "1111", IntegerValue.signed(-19)),
        ("0110", "000000", IntegerValue.signed(20)),
        ("0110", "111111", IntegerValue.signed(83)),
        ("1110", "000000", IntegerValue.signed(-20)),
        ("1110", "111111", IntegerValue.signed(-83)),
        ("01110", "00000000", IntegerValue.signed(84)),
        ("01110", "11111111", IntegerValue.signed(339)),
        ("11110", "00000000", IntegerValue.signed(-84)),
        ("11110", "11111111", IntegerValue.signed(-339)),
        ("011110", "000000000000", IntegerValue.signed(340)),
        ("011110", "111111111111", IntegerValue.signed(4435)),
        ("111110", "000000000000", IntegerValue.signed(-340)),
        ("111110", "111111111111", IntegerValue.signed(-4435)),
        ("011111", "0" * 32, IntegerValue.signed(4436)),
        ("111111", "0" * 32, IntegerValue.signed(-4436)),
        ("011111", "1" * 32, IntegerValue.signed(4_294_971_731)),
        ("111111", "1" * 32, IntegerValue.signed(-4_294_971_731)),
    ]
    for prefix, payload, expected in cases:
        code = prefix + payload
        prev = 1
        seq: list[tuple[int, bool]] = []
        for ch in code:
            bit = ch == "1"
            seq.append((prev, bit))
            nxt = (prev << 1) | int(bit)
            prev = nxt if prev < 256 else ((nxt & 511) | 256)
        assert len(seq) <= MAX_DECISIONS
        got, _ = _decode_int_decisions(IntegerProcedure.IAAI, seq)
        assert got == expected, code

    # 9-bit PREV rollover (`integer.rs:291-314`).
    zeroes = list(
        zip(
            [1, 2, 5, 11, 23, 47, 95, 190, 380, 504, 496, 480],
            [c == "1" for c in "011111000000"],
            strict=True,
        )
    )
    prev = 448
    for _ in range(26):
        zeroes.append((prev, False))
        prev = ((prev << 1) & 511) | 256
    assert len(zeroes) == 38 and zeroes[37][0] == 256
    val, states = _decode_int_decisions(IntegerProcedure.IAAI, zeroes)
    assert val == IntegerValue.signed(4436)
    _assert_only_used_contexts_moved(IntegerProcedure.IAAI, zeroes, states)

    ones = list(
        zip(
            [1, 2, 5, 11, 23, 47, 95, 191, 383, 511],
            [c == "1" for c in "0111111111"],
            strict=True,
        )
    ) + [(511, True)] * 28
    val, states = _decode_int_decisions(IntegerProcedure.IAAI, ones)
    assert val == IntegerValue.signed(4_294_971_731)
    _assert_only_used_contexts_moved(IntegerProcedure.IAAI, ones, states)

    # All 13 procedures have disjoint 512-context banks.
    procs = list(IntegerProcedure)
    assert len(procs) * CONTEXTS_PER_PROCEDURE == INTEGER_CONTEXT_COUNT
    for i, proc in enumerate(procs):
        assert proc.base() == i * CONTEXTS_PER_PROCEDURE
        neg_one = [(1, True), (3, False), (6, False), (12, True)]
        v, st = _decode_int_decisions(proc, neg_one)
        assert v == IntegerValue.signed(-1)
        _assert_only_used_contexts_moved(proc, neg_one, st)


def test_integer_faults_and_shared_stream() -> None:
    limits = Limits()
    # Incomplete MQ stream preserves offset.
    for raw in (b"\x00\x00", b"\x00\x00\x00\x00"):
        bank = MqContextBank(INTEGER_CONTEXT_COUNT, limits)
        dec = MqDecoder(Payload.from_bytes(raw), _whole(raw), bank, limits)
        with pytest.raises(MalformedError) as err:
            decode_integer(dec, IntegerProcedure.IADW)
        assert (err.value.reason, err.value.offset) == (MISSING_TERMINATOR, len(raw))

    # Decision limit checked before next MQ symbol.
    bank = MqContextBank(INTEGER_CONTEXT_COUNT, limits)
    dec = MqDecoder(Payload.from_bytes(b"\xff\xac"), CodedSpan(0, 2), bank, limits)
    with pytest.raises(LimitExceededError) as lim:
        _take(dec, 0, 1, MAX_DECISIONS)
    assert (lim.value.resource, lim.value.limit, lim.value.attempted) == (
        "T.88 integer decisions",
        38,
        39,
    )
    assert dec.snapshot().symbols_decoded == 0

    # Shared stream with multiple procedures.
    seq = [
        (IntegerProcedure.IADW, 4_294_971_731),
        (IntegerProcedure.IADW, -4_026_536_276),
        (IntegerProcedure.IADH, 2),
        (IntegerProcedure.IADW, None),
    ]
    enc = MqEncoder()
    for proc, val in seq:
        enc.integer(proc.base(), val)
    raw = enc.finish()
    bank = MqContextBank(INTEGER_CONTEXT_COUNT, limits)
    dec = MqDecoder(Payload.from_bytes(raw), _whole(raw), bank, limits)
    for proc, val in seq:
        assert decode_integer(dec, proc) == IntegerValue(val)
    dec.finish(enc.decisions)

    # Missing last bank refused before any MQ decision.
    small = MqContextBank(INTEGER_CONTEXT_COUNT - 1, limits)
    dec = MqDecoder(Payload.from_bytes(b"\xff\xac"), CodedSpan(0, 2), small, limits)
    before = dec.snapshot()
    with pytest.raises(MalformedError) as miss:
        decode_integer(dec, IntegerProcedure.IAAI)
    assert miss.value.reason == INVALID_CONTEXT
    assert dec.snapshot() == before
    dec.finish(0)

    # Invalid terminal pair after valid integer.
    enc2 = MqEncoder()
    enc2.integer(IntegerProcedure.IAAI.base(), 3)
    bad_tail = bytearray(enc2.finish_zero_padded())
    bad_tail.extend(bytes(max(0, 19 - len(bad_tail))))
    bad_tail.extend(b"\xff\x90")
    bank = MqContextBank(INTEGER_CONTEXT_COUNT, limits)
    dec = MqDecoder(Payload.from_bytes(bad_tail), _whole(bad_tail), bank, limits)
    assert decode_integer(dec, IntegerProcedure.IAAI) == IntegerValue.signed(3)
    with pytest.raises(MalformedError) as bad_end:
        dec.finish(dec.snapshot().symbols_decoded)
    assert bad_end.value.reason == INVALID_MARKER


# --- IAID tests (`iaid/tests.rs`) ---


def _iaid_round_trip(code_len: int, values: list[int]) -> tuple[list[int], list[MqContextState]]:
    enc = MqEncoder()
    for v in values:
        enc.iaid(IAID_BASE, code_len, v)
    data = enc.finish()
    count = IAID_BASE + (1 << code_len)
    bank = MqContextBank(count, Limits())
    dec = MqDecoder(Payload.from_bytes(data), _whole(data), bank, Limits())
    got = [decode_iaid(dec, code_len) for _ in values]
    assert enc.decisions == code_len * len(values)
    dec.finish(enc.decisions)
    states = [bank.get(i) for i in range(count)]
    return got, [s for s in states if s is not None]


def test_iaid_annex_a3_roundtrips_and_checks() -> None:
    got, states = _iaid_round_trip(3, [2])
    assert got == [2]
    assert states[IAID_BASE + 2] != MqContextState()
    for i, st in enumerate(states):
        if i not in (IAID_BASE + 1, IAID_BASE + 2, IAID_BASE + 5):
            assert st == MqContextState(), i

    for length in range(4):
        vals = list(range(1 << length))
        assert _iaid_round_trip(length, vals)[0] == vals

    got15, st15 = _iaid_round_trip(15, [0x5555, 0x7FFF, 0])
    assert got15 == [0x5555, 0x7FFF, 0]
    assert all(s == MqContextState() for s in st15[:IAID_BASE])

    bank = MqContextBank(IAID_BASE + 8, Limits())
    dec = MqDecoder(Payload.from_bytes(b"\xff\xac"), CodedSpan(0, 2), bank, Limits())
    before = dec.snapshot()
    for bad_len in (4, 64, 0xFFFF_FFFF):
        with pytest.raises(MalformedError) as err:
            decode_iaid(dec, bad_len)
        assert err.value.reason == INVALID_CONTEXT
        assert dec.snapshot() == before
    assert decode_iaid(dec, 0) == 0
    dec.finish(0)

    assert checked_symbol_index(0, 1, 1) == 0
    for args, reason in (
        ((0, 0, 0), EMPTY_SYMBOL_SET),
        ((0, 2, 1), SYMBOL_ARRAY_LENGTH),
        ((2, 2, 2), SYMBOL_OUT_OF_RANGE),
    ):
        with pytest.raises(MalformedError) as e:
            checked_symbol_index(*args)
        assert e.value.reason == reason


# --- Segment header, directory, and page info tests ---


def test_segment_header_widths_retention_and_faults() -> None:
    # 1-byte, 2-byte (257), and 4-byte (65537) reference widths + long page + long refs (5).
    s1 = _seg(256, 0, page=0, refs=[0, 1], retain_refs=[True, False], data=b"abcd")
    h1 = read_segment_header(BytesSource(s1), SegmentSpan(0, len(s1)))
    assert (h1.number, h1.segment_type, h1.page_association) == (256, 0, 0)
    assert h1.referred_to == (0, 1)
    assert h1.retain_current() is True
    assert h1.retain_reference(0) is True and h1.retain_reference(1) is False
    assert h1.retain_reference(2) is None
    assert h1.data == SegmentSpan(len(s1) - 4, 4)

    s2 = _seg(257, 6, page=1, refs=[256], data=b"x")
    h2 = read_segment_header(BytesSource(s2), SegmentSpan(0, len(s2)))
    assert h2.referred_to == (256,) and h2.header_length == 4 + 1 + 1 + 2 + 1 + 4

    s3 = _seg(65_537, 0, page=300, long_page=True, refs=[1, 2, 3, 4, 5], deferred=True)
    h3 = read_segment_header(BytesSource(s3), SegmentSpan(0, len(s3)))
    assert h3.deferred_non_retain is True and h3.page_association == 300
    assert h3.referred_to == (1, 2, 3, 4, 5)

    # Trailing bytes after declared data rejected.
    with pytest.raises(MalformedError, match="bytes follow"):
        read_segment_header(BytesSource(s1 + b"\x00"), SegmentSpan(0, len(s1) + 1))

    # Reserved segment type, reserved ref count tag, noncanonical long ref count, unknown length.
    bad_type = _seg(0, 1)
    with pytest.raises(UnsupportedFormatError, match="reserved segment type"):
        read_segment_header(BytesSource(bad_type), SegmentSpan(0, len(bad_type)))

    bad_tag = bytearray(_seg(1, 0))
    bad_tag[5] = 5 << 5
    with pytest.raises(UnsupportedFormatError, match="reserved reference-count form"):
        read_segment_header(BytesSource(bytes(bad_tag)), SegmentSpan(0, len(bad_tag)))

    noncanon = _seg(10, 0, refs=[1, 2], force_long_refs=True)
    with pytest.raises(MalformedError, match="noncanonical long reference count"):
        read_segment_header(BytesSource(noncanon), SegmentSpan(0, len(noncanon)))

    unused_ret = bytearray(_seg(0, 48, page=1, data=bytes(19)))
    unused_ret[5] |= 0x02
    with pytest.raises(MalformedError, match="unused short retention bits"):
        read_segment_header(BytesSource(bytes(unused_ret)), SegmentSpan(0, len(unused_ret)))

    unk_len = bytearray(_seg(0, 48, page=1))
    unk_len[-4:] = b"\xff\xff\xff\xff"
    with pytest.raises(UnsupportedFormatError, match="unknown segment data length"):
        read_segment_header(BytesSource(bytes(unk_len)), SegmentSpan(0, len(unk_len)))

    # Reference >= segment number.
    self_ref = _seg(3, 0, refs=[3])
    with pytest.raises(MalformedError, match="not lower"):
        read_segment_header(BytesSource(self_ref), SegmentSpan(0, len(self_ref)))

    # Truncated header reports offset == span end (`mod.rs:133`).
    with pytest.raises(TruncatedError) as trunc:
        read_segment_header(BytesSource(b"\x00\x00\x00\x05\x30"), SegmentSpan(0, 5))
    assert trunc.value.offset == 5
    assert trunc.value.context == Jbig2Context(segment=5)


def test_embedded_directory_graph_rules() -> None:
    # Out-of-number physical order is legal (`directory.rs:204-205`).
    d0 = _seg(0, 0, page=0, retain_self=True)
    t2 = _seg(2, 6, page=1, refs=[0], retain_refs=[False])
    p1 = _seg(1, 48, page=1, data=bytes(19))
    stream = t2 + p1 + d0
    directory = read_embedded_directory(BytesSource(stream), SegmentSpan(0, len(stream)))
    assert [s.number for s in directory.segments] == [2, 1, 0]

    # Expired reference rejected for segment 3 after segment 2 dropped retention of segment 0.
    t3 = _seg(3, 6, page=1, refs=[0])
    with pytest.raises(MalformedError, match="after non-retention"):
        read_embedded_directory(BytesSource(d0 + t2 + t3), SegmentSpan(0, len(d0 + t2 + t3)))

    # Duplicate segment number, duplicate ref, missing ref, disallowed page, disallowed type.
    for bad_stream, msg in (
        (p1 + p1, "duplicate segment number"),
        (d0 + _seg(2, 6, page=1, refs=[0, 0]), "duplicate reference"),
        (_seg(2, 6, page=1, refs=[0]), "missing segment"),
        (_seg(0, 0, page=1) + _seg(2, 6, page=2, refs=[0]), "disallowed page"),
        (p1 + _seg(2, 6, page=1, refs=[1]), "disallowed type"),
    ):
        with pytest.raises(MalformedError, match=msg):
            read_embedded_directory(BytesSource(bad_stream), SegmentSpan(0, len(bad_stream)))

    # Intermediate segment cannot have two non-extension users.
    inter = _seg(1, 36, page=1)
    u1 = _seg(2, 42, page=1, refs=[1])
    u2 = _seg(3, 42, page=1, refs=[1])
    with pytest.raises(MalformedError, match="multiple non-extension users"):
        read_embedded_directory(BytesSource(inter + u1 + u2), SegmentSpan(0, len(inter + u1 + u2)))

    # Symbol dictionary (type 0) allows at most 4 table (type 53) references.
    tables = b"".join(_seg(i, 53, page=0) for i in range(5))
    too_many = tables + _seg(5, 0, page=0, refs=[0, 1, 2, 3, 4])
    with pytest.raises(LimitExceededError) as tlim:
        read_embedded_directory(BytesSource(too_many), SegmentSpan(0, len(too_many)))
    assert (tlim.value.resource, tlim.value.limit, tlim.value.attempted) == (
        "JBIG2 table references",
        4,
        5,
    )


def test_page_info_fields_chunking_limits_and_cancellation() -> None:
    body = struct.pack(">IIIIBH", 25, 10, 11811, 11811, 0x05, 0x8002)
    raw = _seg(7, 48, page=1, data=body)
    hdr = read_segment_header(BytesSource(raw), SegmentSpan(0, len(raw)))
    info = read_page_info(BytesSource(raw), hdr, Limits(io_chunk_bytes=3))
    assert (info.width, info.height) == (25, 10)
    assert (info.x_resolution, info.y_resolution) == (11811, 11811)
    assert (info.flags_raw, info.striping_raw) == (0x05, 0x8002)
    assert (info.row_stride, info.packed_bytes) == (4, 40)

    # Pixel / allocation / output caps.
    with pytest.raises(LimitExceededError):
        read_page_info(BytesSource(raw), hdr, Limits(max_image_pixels=249))
    with pytest.raises(LimitExceededError):
        read_page_info(BytesSource(raw), hdr, Limits(max_allocation_bytes=39))
    with pytest.raises(LimitExceededError):
        read_page_info(BytesSource(raw), hdr, Limits(max_output_bytes=39))

    # Truncated and extra body lengths.
    short_raw = _seg(7, 48, page=1, data=body[:-1])
    short_hdr = read_segment_header(BytesSource(short_raw), SegmentSpan(0, len(short_raw)))
    with pytest.raises(TruncatedError):
        read_page_info(BytesSource(short_raw), short_hdr)

    extra_raw = _seg(7, 48, page=1, data=body + b"\x00")
    extra_hdr = read_segment_header(BytesSource(extra_raw), SegmentSpan(0, len(extra_raw)))
    with pytest.raises(MalformedError, match="extra page information"):
        read_page_info(BytesSource(extra_raw), extra_hdr)

    # Cancellation checked before reading.
    with pytest.raises(OperationCancelledError):
        read_page_info(BytesSource(raw), hdr, Limits(), CancelAfter(0))
