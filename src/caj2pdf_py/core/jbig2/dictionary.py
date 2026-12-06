"""Bounded ITU-T T.88 arithmetic symbol dictionary decoder (segment type 0, §6.5.5).

Ported from caj2pdf-rust `crates/caj2pdf-core/src/jbig2/dictionary.rs` (MIT licence).
Supports both observed HN/C8 arithmetic profiles:
- Direct dictionary (`0x0800`, template 2, AT `(2, -1)`, no imports).
- Single-reference refinement dictionary (`0x1802`, refinement template 1,
  `REFAGGNINST = 1`, over one imported direct dictionary).
"""

from __future__ import annotations

import struct
import sys
from dataclasses import dataclass, field
from enum import Enum, auto
from typing import Any

from ..error import (
    U32_MAX,
    U64_MAX,
    Caj2pdfError,
    Jbig2Context,
    UnsupportedFormatError,
    cancelled,
    invalid,
    limit,
    truncated,
)
from ..iosrc import NEVER_CANCEL, Cancellation, Payload, RangedSource
from ..limits import Limits
from .cursor import FieldCursor, FieldFault
from .framing import SegmentHeader, SegmentSpan, Site, SymbolDescriptor
from .generic import decode_template2_row_mq
from .iaid import IAID_BASE, checked_symbol_index, decode_iaid
from .integer import BITMAP_BASE, IntegerProcedure, IntegerValue, decode_integer
from .mq import CodedSpan, MqContextBank, MqDecoder, MqSnapshot
from .refinement import (
    REFERENCE_OUTPUT,
    ReferenceStore,
    RefinementDecoder,
    RefinementProgress,
    RefinementReference,
    RefinementRequest,
)

_I32_MIN = -(1 << 31)
_I32_MAX = (1 << 31) - 1
_USIZE_BITS = 64 if sys.maxsize > 0xFFFF_FFFF else 32
_USIZE_MAX = (1 << _USIZE_BITS) - 1

_SYMBOL_DESCRIPTOR_BYTES = 32
"""64-bit Rust `size_of::<SymbolDescriptor>()`."""

_STORED_SYMBOL_BYTES = 48
"""64-bit Rust `size_of::<StoredSymbol>()`."""


def _unsupported(reason: str) -> UnsupportedFormatError:
    return UnsupportedFormatError(reason=reason)


def _check_limit(resource: str, maximum: int, attempted: int) -> None:
    if attempted > maximum:
        raise limit(resource, maximum, attempted)


class DictionaryMode(Enum):
    """Coding mode identified from segment-data flags (`dictionary.rs:32-37`)."""

    ARITHMETIC_DIRECT = auto()
    ARITHMETIC_REFINEMENT_AGGREGATE = auto()
    HUFFMAN_DIRECT = auto()
    HUFFMAN_REFINEMENT_AGGREGATE = auto()


@dataclass(frozen=True)
class DictionaryDataHeader:
    """Parsed segment-data header of segment type 0 (`dictionary.rs:41-58`)."""

    flags: int
    mode: DictionaryMode
    template: int
    refinement_template: int
    bitmap_context_used: bool
    bitmap_context_retained: bool
    at: tuple[tuple[int, int], ...]
    at_count: int
    refinement_at: tuple[tuple[int, int], ...]
    refinement_at_count: int
    exported_symbols: int
    new_symbols: int
    header_bytes: int
    body: SegmentSpan


class SymbolStore(Enum):
    """Which store holds an exported symbol's packed bytes (`dictionary.rs:73-76`)."""

    IMPORTED = auto()
    NEW = auto()


@dataclass(frozen=True)
class StoredSymbol:
    """Checked offset plus store identity and absolute base (`dictionary.rs:82-86`)."""

    store: SymbolStore
    store_base: int
    symbol: SymbolDescriptor


@dataclass
class DictionaryCatalog:
    """Complete new-symbol catalog and ordered export list (`dictionary.rs:90-93`)."""

    new_symbols: list[SymbolDescriptor] = field(default_factory=list)
    exported_symbols: list[StoredSymbol] = field(default_factory=list)


@dataclass
class IaaiBranches:
    """Complete refinement-branch counts (`dictionary.rs:98-102`)."""

    single_reference: int = 0
    zero: int = 0
    aggregation: int = 0


@dataclass
class DictionaryProgress:
    """Observable dictionary decode progress (`dictionary.rs:108-119`)."""

    completed_symbols: int = 0
    stored_bitmap_bytes: int = 0
    decoded_pixels: int = 0
    height_classes: int = 0
    export_runs: int = 0
    iaai: IaaiBranches = field(default_factory=IaaiBranches)
    header_bytes_fetched: int = 0
    refinement: RefinementProgress = field(default_factory=RefinementProgress)
    mq: MqSnapshot | None = None


@dataclass
class DictionaryReport:
    """Successful symbol dictionary decode result (`dictionary.rs:124-128`)."""

    header: DictionaryDataHeader
    catalog: DictionaryCatalog
    progress: DictionaryProgress


@dataclass(frozen=True)
class ImportedDictionary:
    """Referred-to direct dictionary of a refinement dictionary (`dictionary.rs:375-378`)."""

    segment: SegmentHeader
    report: DictionaryReport


@dataclass
class DictionaryStores:
    """Caller-owned bitmap stores for one dictionary (`dictionary.rs:384-389`)."""

    imported: bytes | bytearray | memoryview
    imported_base: int
    new: bytearray
    new_base: int


@dataclass(frozen=True)
class _Plan:
    refine: bool
    code_len: int


class _HeaderCursor:
    __slots__ = ("header", "fields")

    def __init__(self, header: SegmentHeader, end: int, request_bytes: int) -> None:
        self.header = header
        self.fields = FieldCursor(header.data.offset, end, request_bytes)

    def error_at(self, offset: int, error: Caj2pdfError) -> Caj2pdfError:
        return Site(self.header.number, offset).locate(error)

    def error(self, error: Caj2pdfError) -> Caj2pdfError:
        return self.error_at(self.fields.at, error)

    def read(
        self, source: RangedSource, count: int, name: str, cancellation: Cancellation
    ) -> bytes:
        try:
            return self.fields.read_exact(source, cancellation, count)
        except FieldFault as fault:
            raise self.error(fault.to_error(self.fields.at, name)) from None


def _data_header_bounds(
    header: SegmentHeader, limits: Limits, cancellation: Cancellation, source_size: int
) -> int:
    site = Site(header.number, header.data.offset)
    if cancellation.is_cancelled():
        raise site.locate(cancelled())
    if header.segment_type != 0:
        raise site.unsupported("segment type")
    site.cap("dictionary data bytes", limits.max_input_bytes, header.data.length)
    end = header.data.offset + header.data.length
    if end > U64_MAX:
        raise site.malformed("data end overflow")
    if end > source_size:
        raise site.malformed("data outside source")
    return end


def read_dictionary_data_header(
    source: RangedSource,
    header: SegmentHeader,
    limits: Limits | None = None,
    cancellation: Cancellation = NEVER_CANCEL,
) -> DictionaryDataHeader:
    """Parse only the dictionary segment-data header (`dictionary.rs:215-351`)."""
    resolved = Limits() if limits is None else limits
    end = _data_header_bounds(header, resolved, cancellation, source.size())
    cursor = _HeaderCursor(header, end, max(1, resolved.io_chunk_bytes))

    (flags,) = struct.unpack(">H", cursor.read(source, 2, "dictionary flags", cancellation))

    def flags_err(reason: str) -> Caj2pdfError:
        return cursor.error_at(header.data.offset, invalid(reason))

    if (flags & 0xE000) != 0:
        raise flags_err("reserved dictionary flags")
    huffman = (flags & 1) != 0
    refinement = (flags & 2) != 0
    template = (flags >> 10) & 3
    refinement_template = (flags >> 12) & 1

    if not huffman and (flags & 0xFC) != 0:
        raise flags_err("arithmetic dictionary Huffman selection flags")
    if huffman:
        if ((flags >> 2) & 3) == 2 or ((flags >> 4) & 3) == 2:
            raise flags_err("reserved Huffman selector")
        if template != 0:
            raise flags_err("Huffman dictionary template")
        if not refinement and (flags & 0x380) != 0:
            raise flags_err("Huffman direct bitmap flags")
    if not refinement and refinement_template != 0:
        raise flags_err("unused refinement template")

    if not huffman and not refinement:
        mode = DictionaryMode.ARITHMETIC_DIRECT
    elif not huffman and refinement:
        mode = DictionaryMode.ARITHMETIC_REFINEMENT_AGGREGATE
    elif huffman and not refinement:
        mode = DictionaryMode.HUFFMAN_DIRECT
    else:
        mode = DictionaryMode.HUFFMAN_REFINEMENT_AGGREGATE

    at = [(0, 0)] * 4
    at_count = 0 if huffman else (4 if template == 0 else 1)
    for i in range(at_count):
        ax, ay = struct.unpack("bb", cursor.read(source, 2, "dictionary AT", cancellation))
        at[i] = (ax, ay)
    if not huffman and template == 2:
        ax, ay = at[0]
        if ay > 0 or (ay == 0 and ax >= 0):
            raise cursor.error_at(
                header.data.offset + 2, invalid("adaptive pixel references undecoded pixel")
            )

    ref_at = [(0, 0)] * 2
    ref_at_count = 2 if (refinement and refinement_template == 0) else 0
    for i in range(ref_at_count):
        rx, ry = struct.unpack(
            "bb", cursor.read(source, 2, "dictionary refinement AT", cancellation)
        )
        ref_at[i] = (rx, ry)

    exported_offset = cursor.fields.at
    (exported_symbols,) = struct.unpack(
        ">I", cursor.read(source, 4, "exported symbol count", cancellation)
    )
    new_offset = cursor.fields.at
    (new_symbols,) = struct.unpack(">I", cursor.read(source, 4, "new symbol count", cancellation))
    header_bytes = cursor.fields.at - header.data.offset

    if new_symbols > resolved.max_symbols:
        raise cursor.error_at(
            new_offset, limit("new symbols", resolved.max_symbols, new_symbols)
        )
    if exported_symbols > resolved.max_symbols:
        raise cursor.error_at(
            exported_offset, limit("exported symbols", resolved.max_symbols, exported_symbols)
        )
    body_length = end - cursor.fields.at
    if not huffman and body_length < 2:
        raise cursor.error(
            truncated(cursor.fields.at, 2, body_length).with_reason("MQ body terminal pair")
        )
    return DictionaryDataHeader(
        flags=flags,
        mode=mode,
        template=template,
        refinement_template=refinement_template,
        bitmap_context_used=(flags & 0x100) != 0,
        bitmap_context_retained=(flags & 0x200) != 0,
        at=tuple(at),
        at_count=at_count,
        refinement_at=tuple(ref_at),
        refinement_at_count=ref_at_count,
        exported_symbols=exported_symbols,
        new_symbols=new_symbols,
        header_bytes=header_bytes,
        body=SegmentSpan(offset=cursor.fields.at, length=body_length),
    )


def symbol_code_length(symbols: int) -> int:
    """Compute `SBSYMCODELEN` (IAID width) for `symbols` symbols (`dictionary.rs:354-360`)."""
    if symbols <= 1:
        return 0
    return (symbols - 1).bit_length()


def coding_unit_contexts(code_len: int) -> int | None:
    """Context bank size `IAID_BASE + 2^code_len`, or `None` on address-space overflow."""
    if code_len < 0 or code_len >= _USIZE_BITS:
        return None
    total = IAID_BASE + (1 << code_len)
    return None if total > _USIZE_MAX else total


def symbol_geometry(width: int, height: int, limits: Limits) -> tuple[int, int, int, int]:
    """Validate one decoded symbol size before bitmap work (`dictionary.rs:616-631`)."""
    if width < 0 or height < 0:
        raise invalid("negative symbol dimension")
    if width == 0 or height == 0:
        raise _unsupported("zero-dimension symbol bitmap")
    if width > U32_MAX:
        raise invalid("symbol width exceeds 32 bits")
    if height > U32_MAX:
        raise invalid("symbol height exceeds 32 bits")
    pixels = width * height
    _check_limit("symbol pixels", limits.max_image_pixels, pixels)
    packed = ((width + 7) // 8) * height
    return (width, height, pixels, packed)


def _validate_imported(
    site: Site,
    segment: SegmentHeader,
    imported: ImportedDictionary,
    store_size: int,
    store_base: int,
) -> None:
    imp_seg = imported.segment
    rep = imported.report
    if segment.referred_to != (imp_seg.number,):
        raise site.malformed("expected exactly the supplied dictionary reference")
    if (
        imp_seg.segment_type != 0
        or imp_seg.number >= segment.number
        or imp_seg.page_association != segment.page_association
        or len(imp_seg.referred_to) != 0
    ):
        raise site.malformed("imported dictionary segment metadata")

    expected_body_offset = imp_seg.data.offset + rep.header.header_bytes
    if expected_body_offset > U64_MAX:
        raise site.malformed("imported dictionary body offset overflow")
    imported_end = rep.header.body.offset + rep.header.body.length
    if imported_end > U64_MAX:
        raise site.malformed("imported dictionary body end overflow")
    segment_end = imp_seg.data.offset + imp_seg.data.length
    if segment_end > U64_MAX:
        raise site.malformed("imported segment data end overflow")

    if (
        rep.header.mode is not DictionaryMode.ARITHMETIC_DIRECT
        or rep.header.flags != 0x0800
        or rep.header.body.offset != expected_body_offset
        or imported_end != segment_end
        or rep.header.new_symbols != len(rep.catalog.new_symbols)
        or rep.header.exported_symbols != len(rep.catalog.exported_symbols)
        or rep.progress.completed_symbols != rep.header.new_symbols
        or rep.progress.mq is None
        or any(s.store is not SymbolStore.NEW for s in rep.catalog.exported_symbols)
    ):
        raise site.malformed("imported dictionary is not a complete direct report")
    if store_base < 0 or store_base > store_size:
        raise site.malformed("imported store base outside the store")

    next_new = 0
    new_syms = rep.catalog.new_symbols
    for exported in rep.catalog.exported_symbols:
        found = -1
        for i in range(next_new, len(new_syms)):
            if new_syms[i] == exported.symbol:
                found = i
                break
        if found < 0:
            raise site.malformed("imported exports do not follow new-symbol order")
        next_new = found + 1

    previous_end = 0
    for exported in rep.catalog.exported_symbols:
        desc = exported.symbol
        if desc.width == 0 or desc.height == 0:
            raise site.malformed("zero imported bitmap dimension")
        stride = (desc.width + 7) // 8
        byte_len = stride * desc.height
        if desc.row_stride != stride or desc.stored_bytes != byte_len:
            raise site.malformed("noncanonical imported bitmap descriptor")
        if desc.relative_store_offset < previous_end:
            raise site.malformed("overlapping or unordered imported descriptors")
        relative_end = desc.relative_store_offset + byte_len
        if relative_end > U64_MAX:
            raise site.malformed("imported descriptor end overflow")
        absolute_end = store_base + relative_end
        if absolute_end > U64_MAX:
            raise site.malformed("imported store absolute end overflow")
        if absolute_end > store_size:
            raise site.malformed("imported descriptor outside the store")
        previous_end = relative_end


def _check_header(
    segment: SegmentHeader,
    header: DictionaryDataHeader,
    imported: ImportedDictionary | None,
    imp_store: tuple[int, int],
    new_store: tuple[int, int],
    context_count: int,
    limits: Limits,
) -> _Plan:
    site = Site(segment.number, header.body.offset)
    if header.mode is DictionaryMode.ARITHMETIC_DIRECT:
        refine = False
    elif header.mode is DictionaryMode.ARITHMETIC_REFINEMENT_AGGREGATE:
        refine = True
    else:
        raise site.unsupported("Huffman symbol dictionary")

    if not refine and header.template != 2:
        raise site.unsupported("dictionary generic template")
    if header.bitmap_context_used or header.bitmap_context_retained:
        raise site.unsupported("bitmap context carry")
    if refine and (header.flags != 0x1802 or header.at[0] != (2, -1)):
        raise site.unsupported("second dictionary flags or adaptive template")
    if segment.page_association != 1:
        raise site.unsupported("dictionary page association")
    if new_store[1] != new_store[0]:
        raise site.malformed("new store base differs from the store length")

    if not refine:
        if len(segment.referred_to) != 0:
            raise site.unsupported("imported dictionary references")
        if header.at[0] != (2, -1):
            raise Site(segment.number, segment.data.offset + 2).unsupported("adaptive pixel")
        imported_exports = 0
    elif imported is None:
        raise site.malformed("expected exactly the supplied dictionary reference")
    else:
        _validate_imported(
            Site(segment.number, segment.data.offset),
            segment,
            imported,
            imp_store[0],
            imp_store[1],
        )
        imported_exports = len(imported.report.catalog.exported_symbols)

    total = imported_exports + header.new_symbols
    if refine:
        site.cap("total symbols", limits.max_symbols, total)
    if header.exported_symbols > total:
        raise site.malformed("exported count exceeds available symbols")

    code_len = symbol_code_length(total)
    expected_contexts = coding_unit_contexts(code_len) if refine else IAID_BASE
    if expected_contexts != context_count:
        raise site.malformed(
            "IAID width or GR context layout mismatch"
            if refine
            else "expected exactly 7680 integer and bitmap MQ contexts"
        )

    meta_bytes = (
        header.new_symbols * _SYMBOL_DESCRIPTOR_BYTES
        + header.exported_symbols * _STORED_SYMBOL_BYTES
    )
    site.cap("catalog allocation bytes", limits.max_allocation_bytes, meta_bytes)
    return _Plan(refine=refine, code_len=code_len)


class SymbolDictionaryDecoder:
    """Arithmetic T.88 §6.5.5 symbol dictionary decoder (`dictionary.rs:639-1205`)."""

    def __init__(
        self,
        payload: Payload,
        segment: SegmentHeader,
        imported: ImportedDictionary | None,
        stores: DictionaryStores,
        contexts: MqContextBank,
        limits: Limits | None = None,
        cancellation: Cancellation = NEVER_CANCEL,
        *,
        use_numba: bool = True,
    ) -> None:
        resolved = Limits() if limits is None else limits
        header = read_dictionary_data_header(payload, segment, resolved, cancellation)
        plan = _check_header(
            segment,
            header,
            imported,
            (len(stores.imported), stores.imported_base),
            (len(stores.new), stores.new_base),
            len(contexts),
            resolved,
        )
        site = Site(segment.number, header.body.offset)
        contexts.reset()
        span = CodedSpan(header.body.offset, header.body.length)
        try:
            mq = MqDecoder(payload, span, contexts, resolved)
        except Caj2pdfError as error:
            raise site.locate(error) from None

        self._mq = mq
        self._stores = stores
        self._imported: list[StoredSymbol] = (
            imported.report.catalog.exported_symbols
            if (imported is not None and plan.refine)
            else []
        )
        self._plan = plan
        self._header = header
        self._segment = segment.number
        self._limits = resolved
        self._cancellation = cancellation
        self._use_numba = use_numba
        self._finished = False
        self._progress = DictionaryProgress(
            header_bytes_fetched=header.header_bytes,
            mq=mq.snapshot(),
        )
        self._catalog = DictionaryCatalog()
        self._rows: list[bytearray] = [bytearray(), bytearray(), bytearray()]
        self._refinement_host: RefinementDecoder | None = None
        self._data_arr: Any | None = None
        self._state_arr: Any | None = None
        self._mps_arr: Any | None = None
        if use_numba and not plan.refine:
            import numpy as np

            self._data_arr = np.frombuffer(mq.data, dtype=np.uint8)
            self._state_arr = np.frombuffer(contexts.state_index, dtype=np.uint8)
            self._mps_arr = np.frombuffer(contexts.mps, dtype=np.uint8)

    def progress(self) -> DictionaryProgress:
        self._progress.mq = self._mq.snapshot()
        return self._progress

    def decode(self) -> DictionaryReport:
        """Decode using strict T.88 export-run rules (`dictionary.rs:733-735`)."""
        return self._decode_inner(allow_empty_body=False)

    def decode_hnc8(self) -> DictionaryReport:
        """Decode allowing HN/C8 2-byte (`FF AC`) empty dictionaries (`dictionary.rs:741-743`)."""
        return self._decode_inner(allow_empty_body=True)

    def _locate(self, snap: MqSnapshot | None, error: Caj2pdfError) -> Caj2pdfError:
        offset = self._header.body.offset if snap is None else snap.input_offset
        return error.or_at(offset, Jbig2Context(segment=self._segment))

    def _error(self, error: Caj2pdfError) -> Caj2pdfError:
        snap = (
            self._refinement_host.progress().mq
            if self._refinement_host is not None
            else self._mq.snapshot()
        )
        return self._locate(snap, error)

    def _malformed(self, reason: str) -> Caj2pdfError:
        return self._error(invalid(reason))

    def _cap(self, resource: str, maximum: int, attempted: int) -> None:
        if attempted > maximum:
            raise self._error(limit(resource, maximum, attempted))

    def _check_cancelled(self) -> None:
        if self._cancellation.is_cancelled():
            raise self._error(cancelled())

    def _next_count(self, value: int, field_name: str) -> int:
        if value >= U32_MAX:
            raise self._malformed(field_name)
        return value + 1

    def _integer(self, procedure: IntegerProcedure) -> IntegerValue:
        try:
            return decode_integer(self._mq, procedure)
        except Caj2pdfError as error:
            raise self._error(error) from None

    def _iaid(self) -> int:
        try:
            return decode_iaid(self._mq, self._plan.code_len)
        except Caj2pdfError as error:
            raise self._error(error) from None

    def _signed(self, value: IntegerValue, field_name: str) -> int:
        if value.value is None:
            raise self._malformed(field_name)
        return value.value

    def _stored(self, index: int) -> StoredSymbol:
        imp_len = len(self._imported)
        if index < imp_len:
            return StoredSymbol(
                store=SymbolStore.IMPORTED,
                store_base=self._stores.imported_base,
                symbol=self._imported[index].symbol,
            )
        return StoredSymbol(
            store=SymbolStore.NEW,
            store_base=self._stores.new_base,
            symbol=self._catalog.new_symbols[index - imp_len],
        )

    def _decode_inner(self, *, allow_empty_body: bool) -> DictionaryReport:
        site = Site(self._segment, self._mq.snapshot().input_offset)
        if self._finished:
            raise site.malformed("symbol dictionary decoder already finished")
        if self._plan.refine:
            try:
                self._refinement_host = RefinementDecoder(
                    self._mq,
                    self._stores.new,
                    self._limits,
                    self._cancellation,
                    use_numba=self._use_numba,
                )
            except Caj2pdfError as error:
                raise site.locate(error) from None

        empty_body = (
            allow_empty_body
            and len(self._imported) == 0
            and self._header.new_symbols == 0
            and self._header.exported_symbols == 0
            and self._header.body.length == 2
        )
        try:
            if empty_body:
                self._check_cancelled()
            else:
                self._decode_symbols()
                self._decode_exports()
                self._check_cancelled()
        finally:
            if self._refinement_host is not None:
                self._progress.refinement = self._refinement_host.progress()
                self._refinement_host = None

        snap_before = self._mq.snapshot()
        try:
            snapshot = self._mq.finish(snap_before.symbols_decoded)
        except Caj2pdfError as error:
            raise Site(self._segment, snap_before.input_offset).locate(error) from None
        self._finished = True
        self._progress.mq = snapshot
        return DictionaryReport(
            header=self._header,
            catalog=self._catalog,
            progress=self._progress,
        )

    def _decode_symbols(self) -> None:
        class_height = 0
        while self._progress.completed_symbols < self._header.new_symbols:
            self._check_cancelled()
            classes = self._next_count(
                self._progress.height_classes, "height class count overflow"
            )
            self._cap("height classes", self._limits.max_symbols, classes)
            self._progress.height_classes = classes

            delta_h = self._signed(self._integer(IntegerProcedure.IADH), "IADH out of band")
            class_height += delta_h
            if class_height < 0 or class_height > U32_MAX:
                raise self._malformed("height class dimension")

            class_width = 0
            while True:
                val = self._integer(IntegerProcedure.IADW)
                if val.value is None:
                    break
                if self._progress.completed_symbols == self._header.new_symbols:
                    raise self._malformed("symbol-count overrun before width OOB")
                class_width += val.value
                try:
                    width, height, pixels, packed = symbol_geometry(
                        class_width, class_height, self._limits
                    )
                except Caj2pdfError as error:
                    raise self._error(error) from None
                if not self._plan.refine:
                    scratch = ((width + 7) // 8) * 3
                    self._cap("row scratch bytes", self._limits.max_allocation_bytes, scratch)
                    desc = self._direct_bitmap(width, height, pixels, packed)
                else:
                    desc = self._refined_bitmap(width, height)
                self._catalog.new_symbols.append(desc)
                self._progress.completed_symbols += 1

    def _refined_bitmap(self, width: int, height: int) -> SymbolDescriptor:
        instances = self._signed(self._integer(IntegerProcedure.IAAI), "REFAGGNINST OOB")
        if instances == 0:
            self._progress.iaai.zero += 1
            raise self._malformed("REFAGGNINST zero")
        if instances < 0:
            raise self._malformed("REFAGGNINST negative")
        if instances > 1:
            self._progress.iaai.aggregation += 1
            raise self._error(_unsupported("REFAGGNINST aggregation"))
        self._progress.iaai.single_reference += 1

        raw_id = self._iaid()
        active = len(self._imported) + len(self._catalog.new_symbols)
        try:
            index = checked_symbol_index(raw_id, active, active)
        except Caj2pdfError:
            raise self._malformed("future, self, or absent symbol ID") from None
        reference = self._stored(index)

        dx_val = self._integer(IntegerProcedure.IARDX)
        dy_val = self._integer(IntegerProcedure.IARDY)
        dx = self._signed(dx_val, "IARDX out of band")
        dy = self._signed(dy_val, "IARDY out of band")
        if dx < _I32_MIN or dx > _I32_MAX:
            raise self._malformed("IARDX outside signed 32-bit range")
        if dy < _I32_MIN or dy > _I32_MAX:
            raise self._malformed("IARDY outside signed 32-bit range")

        request = RefinementRequest(
            width=width,
            height=height,
            template=1,
            typical_prediction=False,
            reference_dx=dx,
            reference_dy=dy,
            reference=RefinementReference(
                store_base=reference.store_base,
                symbol=reference.symbol,
            ),
        )
        store: ReferenceStore = (
            self._stores.imported if reference.store is SymbolStore.IMPORTED else REFERENCE_OUTPUT
        )
        assert self._refinement_host is not None
        try:
            report = self._refinement_host.decode_bitmap(store, request)
        except Caj2pdfError as error:
            raise self._error(error) from None
        return report.target

    def _direct_bitmap(
        self, width: int, height: int, pixels: int, packed: int
    ) -> SymbolDescriptor:
        store = self._stores.new
        rel_offset = self._progress.stored_bitmap_bytes
        attempted = min(U64_MAX, len(store) + packed)
        if attempted > self._limits.max_allocation_bytes:
            raise self._locate(
                self._mq.snapshot(),
                limit("symbol store bytes", self._limits.max_allocation_bytes, attempted),
            )
        stride = (width + 7) // 8
        zeros = bytes(stride)
        for i in range(3):
            if len(self._rows[i]) != stride:
                self._rows[i] = bytearray(stride)
            else:
                self._rows[i][:] = zeros
        p2, p1, curr = self._rows[0], self._rows[1], self._rows[2]

        for _ in range(height):
            if self._cancellation.is_cancelled():
                raise self._locate(self._mq.snapshot(), cancelled())
            try:
                decode_template2_row_mq(
                    self._mq,
                    BITMAP_BASE,
                    p2,
                    p1,
                    curr,
                    width,
                    use_numba=self._use_numba,
                    data_arr=self._data_arr,
                    state_arr=self._state_arr,
                    mps_arr=self._mps_arr,
                )
            except Caj2pdfError as error:
                raise self._locate(self._mq.snapshot(), error) from None
            store.extend(curr)
            self._progress.stored_bitmap_bytes += stride
            p2, p1, curr = p1, curr, p2
            curr[:] = zeros
        self._rows[0], self._rows[1], self._rows[2] = p2, p1, curr
        self._progress.decoded_pixels += pixels
        return SymbolDescriptor(
            width=width,
            height=height,
            row_stride=stride,
            relative_store_offset=rel_offset,
            stored_bytes=packed,
        )

    def _decode_exports(self) -> None:
        total = len(self._imported) + len(self._catalog.new_symbols)
        index = 0
        export = False
        while True:
            self._check_cancelled()
            runs = self._next_count(self._progress.export_runs, "export run count overflow")
            self._cap("export runs", self._limits.max_symbols, runs)
            self._progress.export_runs = runs

            length = self._signed(self._integer(IntegerProcedure.IAEX), "IAEX out of band")
            if length < 0:
                raise self._malformed("negative export run")
            end = index + length
            if end > total:
                raise self._malformed("export run overshoot")
            if export:
                next_len = len(self._catalog.exported_symbols) + (end - index)
                if next_len > self._header.exported_symbols:
                    raise self._malformed("exported symbol total")
                for sym_id in range(index, end):
                    self._catalog.exported_symbols.append(self._stored(sym_id))
            index = end
            export = not export
            if index == total:
                break
        if len(self._catalog.exported_symbols) != self._header.exported_symbols:
            raise self._malformed("exported symbol total")
