"""Unit tests for Stage 4 Step 3: T.88 arithmetic symbol dictionary decoder.

Ports expectations from caj2pdf-rust `jbig2/dictionary/tests.rs`,
`tests/jbig2_dictionary/{decode,faults}.rs`, and
`tests/jbig2_refinement_dictionary.rs` (MIT licence).
"""

from __future__ import annotations

import struct

import pytest
from jbig2_test_support import MqEncoder

from caj2pdf_py.core.error import (
    U32_MAX,
    LimitExceededError,
    MalformedError,
    TruncatedError,
    UnsupportedFormatError,
)
from caj2pdf_py.core.iosrc import BytesSource, Payload
from caj2pdf_py.core.jbig2 import (
    BITMAP_BASE,
    IAID_BASE,
    DictionaryMode,
    DictionaryStores,
    ImportedDictionary,
    IntegerProcedure,
    MqContextBank,
    SegmentSpan,
    SymbolDescriptor,
    SymbolDictionaryDecoder,
    SymbolStore,
    coding_unit_contexts,
    read_dictionary_data_header,
    read_segment_header,
    symbol_code_length,
    symbol_geometry,
)
from caj2pdf_py.core.limits import Limits


def _seg0(
    number: int,
    body: bytes,
    *,
    refs: list[int] | None = None,
    page: int = 1,
    seg_type: int = 0,
) -> bytes:
    refs = refs or []
    ret = (1 << (len(refs) + 1)) - 1
    out = bytearray(struct.pack(">IBB", number, seg_type, (len(refs) << 5) | ret))
    for r in refs:
        out.append(r)
    out.append(page)
    out += struct.pack(">I", len(body))
    out += body
    return bytes(out)


def _pack_rows(rows: list[list[bool]]) -> bytes:
    out = bytearray()
    for row in rows:
        buf = bytearray((len(row) + 7) // 8)
        for x, b in enumerate(row):
            if b:
                buf[x >> 3] |= 0x80 >> (x & 7)
        out.extend(buf)
    return bytes(out)


def _direct_header(
    exported: int, new: int, *, flags: int = 0x0800, at: tuple[int, int] = (2, -1)
) -> bytes:
    return struct.pack(">HbbII", flags, at[0], at[1], exported, new)


def test_symbol_geometry_and_code_length_boundaries() -> None:
    limits = Limits()
    wide = U32_MAX + 1
    for (w, h), exc_cls, msg in (
        ((-1, 1), MalformedError, "negative symbol dimension"),
        ((1, -1), MalformedError, "negative symbol dimension"),
        ((0, 1), UnsupportedFormatError, "zero-dimension symbol bitmap"),
        ((1, 0), UnsupportedFormatError, "zero-dimension symbol bitmap"),
        ((wide, 1), MalformedError, "symbol width exceeds 32 bits"),
        ((1, wide), MalformedError, "symbol height exceeds 32 bits"),
        ((4_000, 4_000), LimitExceededError, "symbol pixels"),
    ):
        with pytest.raises(exc_cls, match=msg):
            symbol_geometry(w, h, limits)
    assert symbol_geometry(9, 2, limits) == (9, 2, 18, 4)
    assert [symbol_code_length(n) for n in (0, 1, 2, 3, 4, 5, 8, 9)] == [0, 0, 1, 2, 2, 3, 3, 4]
    assert coding_unit_contexts(3) == IAID_BASE + 8
    assert coding_unit_contexts(64) is None


def test_dictionary_data_header_flags_and_at_validation() -> None:
    def parse(body: bytes, *, seg_type: int = 0, limits: Limits | None = None):
        raw = _seg0(1, body, seg_type=seg_type)
        hdr = read_segment_header(BytesSource(raw), SegmentSpan(0, len(raw)))
        return read_dictionary_data_header(BytesSource(raw), hdr, limits or Limits())

    dh = parse(_direct_header(2, 3) + b"\xff\xac")
    assert dh.mode is DictionaryMode.ARITHMETIC_DIRECT
    assert (dh.template, dh.at_count, dh.at[0]) == (2, 1, (2, -1))
    assert (dh.exported_symbols, dh.new_symbols, dh.header_bytes) == (2, 3, 12)

    # Huffman direct header has no AT bytes and does not require 2-byte MQ tail.
    huff_body = struct.pack(">HII", 0x0001, 0, 0)
    huff = parse(huff_body)
    assert huff.mode is DictionaryMode.HUFFMAN_DIRECT and huff.at_count == 0

    for bad_flags, msg in (
        (0x2000, "reserved dictionary flags"),
        (0x0804, "Huffman selection flags"),
        (0x0009, "reserved Huffman selector"),
        (0x0401, "Huffman dictionary template"),
        (0x0101, "Huffman direct bitmap flags"),
        (0x1800, "unused refinement template"),
    ):
        with pytest.raises(MalformedError, match=msg):
            parse(struct.pack(">HbbII", bad_flags, 2, -1, 0, 0) + b"\xff\xac")

    with pytest.raises(MalformedError, match="undecoded pixel"):
        parse(_direct_header(0, 0, at=(0, 0)) + b"\xff\xac")
    with pytest.raises(TruncatedError, match="MQ body terminal pair"):
        parse(_direct_header(0, 0) + b"\xff")
    with pytest.raises(LimitExceededError):
        parse(_direct_header(0, 5) + b"\xff\xac", limits=Limits(max_symbols=4))
    with pytest.raises(UnsupportedFormatError, match="segment type"):
        parse(_direct_header(0, 0) + b"\xff\xac", seg_type=6)


def test_direct_and_refinement_dictionary_roundtrip_and_numba_parity() -> None:
    # Direct dictionary (segment 1): 2 height classes (h=3: widths 4, 9; h=5: width 5),
    # exports symbols 0 and 2 (skip 0, export 1, skip 1, export 1).
    g0 = [[True, False, True, False], [False, True, False, True], [True, True, False, False]]
    g1 = [[(x + y) % 2 == 0 for x in range(9)] for y in range(3)]
    g2 = [[(x * 3 + y) % 4 == 0 for x in range(5)] for y in range(5)]

    enc1 = MqEncoder()
    enc1.integer(IntegerProcedure.IADH.base(), 3)
    enc1.integer(IntegerProcedure.IADW.base(), 4)
    enc1.template2(BITMAP_BASE, g0)
    enc1.integer(IntegerProcedure.IADW.base(), 5)  # 4 + 5 = 9
    enc1.template2(BITMAP_BASE, g1)
    enc1.integer(IntegerProcedure.IADW.base(), None)  # OOB ends height class 1
    enc1.integer(IntegerProcedure.IADH.base(), 2)  # 3 + 2 = 5
    enc1.integer(IntegerProcedure.IADW.base(), 5)
    enc1.template2(BITMAP_BASE, g2)
    enc1.integer(IntegerProcedure.IADW.base(), None)
    # Exports: [0, 2] out of 3 -> runs: skip 0, take 1, skip 1, take 1
    for run in (0, 1, 1, 1):
        enc1.integer(IntegerProcedure.IAEX.base(), run)
    raw1 = _seg0(1, _direct_header(2, 3) + enc1.finish())
    pay1 = Payload.from_bytes(raw1)
    seg1 = read_segment_header(pay1, SegmentSpan(0, len(raw1)))

    # Refinement dictionary (segment 2, flags 0x1802): imports [g0, g2] (2 symbols),
    # creates 2 refined symbols: r0 refines imported id=1 (g2), r1 refines new id=2 (r0).
    # Total active capacity = 4 -> SBSYMCODELEN = 2.
    r0 = [[(x + y) % 3 == 0 for x in range(6)] for y in range(5)]
    r1 = [[(x + 2 * y) % 3 == 1 for x in range(6)] for y in range(5)]
    enc2 = MqEncoder()
    enc2.integer(IntegerProcedure.IADH.base(), 5)
    # r0: width 6, IAAI=1, id=1 (g2), dx=1, dy=-1
    enc2.integer(IntegerProcedure.IADW.base(), 6)
    enc2.integer(IntegerProcedure.IAAI.base(), 1)
    enc2.iaid(IAID_BASE, 2, 1)
    enc2.integer(IntegerProcedure.IARDX.base(), 1)
    enc2.integer(IntegerProcedure.IARDY.base(), -1)
    enc2.template1(BITMAP_BASE, r0, g2, (1, -1))
    # r1: delta width 0 -> width 6, IAAI=1, id=2 (r0), dx=0, dy=0
    enc2.integer(IntegerProcedure.IADW.base(), 0)
    enc2.integer(IntegerProcedure.IAAI.base(), 1)
    enc2.iaid(IAID_BASE, 2, 2)
    enc2.integer(IntegerProcedure.IARDX.base(), 0)
    enc2.integer(IntegerProcedure.IARDY.base(), 0)
    enc2.template1(BITMAP_BASE, r1, r0, (0, 0))
    enc2.integer(IntegerProcedure.IADW.base(), None)
    # Export imported id=0 (g0) and new id=3 (r1): skip 0, take 1, skip 2, take 1
    for run in (0, 1, 2, 1):
        enc2.integer(IntegerProcedure.IAEX.base(), run)
    raw2 = _seg0(2, _direct_header(2, 2, flags=0x1802) + enc2.finish(), refs=[1])
    pay2 = Payload.from_bytes(raw2)
    seg2 = read_segment_header(pay2, SegmentSpan(0, len(raw2)))

    snapshots = []
    for use_numba in (False, True):
        store1 = bytearray(b"\xfe")  # prefilled store base = 1
        bank1 = MqContextBank(IAID_BASE, Limits())
        dec1 = SymbolDictionaryDecoder(
            pay1,
            seg1,
            None,
            DictionaryStores(b"", 0, store1, 1),
            bank1,
            Limits(),
            use_numba=use_numba,
        )
        rep1 = dec1.decode()
        assert len(rep1.catalog.new_symbols) == 3
        assert len(rep1.catalog.exported_symbols) == 2
        assert store1[1:] == _pack_rows(g0) + _pack_rows(g1) + _pack_rows(g2)

        store2 = bytearray()
        ctx_count = coding_unit_contexts(2)
        assert ctx_count is not None
        bank2 = MqContextBank(ctx_count, Limits())
        dec2 = SymbolDictionaryDecoder(
            pay2,
            seg2,
            ImportedDictionary(seg1, rep1),
            DictionaryStores(store1, 1, store2, 0),
            bank2,
            Limits(),
            use_numba=use_numba,
        )
        rep2 = dec2.decode()
        assert store2 == _pack_rows(r0) + _pack_rows(r1)
        assert rep2.progress.iaai.single_reference == 2
        assert [s.store for s in rep2.catalog.exported_symbols] == [
            SymbolStore.IMPORTED,
            SymbolStore.NEW,
        ]
        assert rep2.catalog.exported_symbols[0].store_base == 1
        assert rep2.catalog.exported_symbols[1].symbol == SymbolDescriptor(6, 5, 1, 5, 5)
        snapshots.append((rep1, rep2, bytes(store1), bytes(store2)))

    assert snapshots[0] == snapshots[1]


def test_empty_hnc8_dictionary_and_fault_cases() -> None:
    # HN/C8 empty dictionary with only `FF AC` fails strict `decode()`, succeeds in `decode_hnc8()`.
    raw = _seg0(1, _direct_header(0, 0) + b"\xff\xac")
    pay = Payload.from_bytes(raw)
    seg = read_segment_header(pay, SegmentSpan(0, len(raw)))

    bank = MqContextBank(IAID_BASE, Limits())
    dec_strict = SymbolDictionaryDecoder(
        pay, seg, None, DictionaryStores(b"", 0, bytearray(), 0), bank
    )
    with pytest.raises(MalformedError):
        dec_strict.decode()

    dec_hnc8 = SymbolDictionaryDecoder(
        pay, seg, None, DictionaryStores(b"", 0, bytearray(), 0), bank
    )
    rep = dec_hnc8.decode_hnc8()
    assert rep.catalog.new_symbols == [] and rep.catalog.exported_symbols == []

    # Aggregation (`IAAI = 2`) increments `iaai.aggregation` and raises UnsupportedFormatError.
    enc_empty = MqEncoder()
    enc_empty.integer(IntegerProcedure.IAEX.base(), 0)
    raw_imp = _seg0(1, _direct_header(0, 0) + enc_empty.finish())
    pay_imp = Payload.from_bytes(raw_imp)
    seg_imp = read_segment_header(pay_imp, SegmentSpan(0, len(raw_imp)))
    rep_imp = SymbolDictionaryDecoder(
        pay_imp,
        seg_imp,
        None,
        DictionaryStores(b"", 0, bytearray(), 0),
        MqContextBank(IAID_BASE, Limits()),
    ).decode()

    enc_agg = MqEncoder()
    enc_agg.integer(IntegerProcedure.IADH.base(), 2)
    enc_agg.integer(IntegerProcedure.IADW.base(), 2)
    enc_agg.integer(IntegerProcedure.IAAI.base(), 2)
    raw_agg = _seg0(2, _direct_header(0, 1, flags=0x1802) + enc_agg.finish(), refs=[1])
    pay_agg = Payload.from_bytes(raw_agg)
    seg_agg = read_segment_header(pay_agg, SegmentSpan(0, len(raw_agg)))
    dec_agg = SymbolDictionaryDecoder(
        pay_agg,
        seg_agg,
        ImportedDictionary(seg_imp, rep_imp),
        DictionaryStores(b"", 0, bytearray(), 0),
        MqContextBank(IAID_BASE + 1, Limits()),
    )
    with pytest.raises(UnsupportedFormatError, match="REFAGGNINST aggregation"):
        dec_agg.decode()
    assert dec_agg.progress().iaai.aggregation == 1

    # Counter overflow guards (`dictionary/tests.rs:62-140`).
    dec_ovf = SymbolDictionaryDecoder(
        pay, seg, None, DictionaryStores(b"", 0, bytearray(), 0), bank
    )
    dec_ovf._progress.export_runs = U32_MAX
    with pytest.raises(MalformedError, match="export run count overflow"):
        dec_ovf.decode()
