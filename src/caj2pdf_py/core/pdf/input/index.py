"""Checked, ranged PDF input for classic tables and bounded xref streams.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/pdf/input/mod.rs` (L1-2955,
L3002-3069; MIT licence).

All offsets stored in `PdfIndex` are relative to `PdfRange`; diagnostics carry
absolute source offsets.
"""

from __future__ import annotations

import zlib
from bisect import bisect_left
from collections.abc import Callable
from dataclasses import dataclass

from ...error import (
    U16_MAX,
    U32_MAX,
    U64_MAX,
    Caj2pdfError,
    ErrorKind,
    LimitExceededError,
    PdfContext,
    cancelled,
    invalid,
    limit,
    truncated,
)
from ...iosrc import Cancellation, RangedSource, read_exact_at
from ...limits import Limits
from ..page_walk import PAGE_STEP_BYTES, CountMismatch, PageStep, PageWalk
from ..types import (
    MAX_PDF_OBJECTS,
    BoundedCapacity,
    PdfRange,
    PdfRef,
    ambiguous_repair,
    is_malformed_pdf,
    pdf_error,
)
from . import empty_form, footer, named_destinations, object_stream, resource_repair
from .named_destinations import NamedDestination
from .object_stream import _OBJ_STREAM_LINK_BYTES, CompressedObject, ObjectStreamLink
from .parser import (
    DICT_ENTRY_BYTES,
    PDF_REF_BYTES,
    DictEntry,
    Dictionary,
    EndObjectTail,
    ObjectHead,
    ParseError,
    ParseIssue,
    StreamTail,
    Syntax,
    destination_page,
    exact_name,
    exact_reference,
    exact_unsigned,
    first_id_string,
    goto_destination,
    is_space,
    media_box,
    parse_object_head,
    parse_resource_repair_candidate,
    reference_array,
    unsigned_array,
    valid_text_string,
)

WINDOW_BYTES = 8 * 1024
MAX_TAIL_SEARCH = 64 * 1024
MAX_OBJECT_SYNTAX = 4 * 1024 * 1024
MAX_STREAM_TAIL_SPACE = 64
MAX_XREF_SECTIONS = 64
MAX_XREF_INDEX_VALUES = 8192
MAX_XREF_STREAM_BYTES = 4 * 1024 * 1024
MAX_ORPHAN_GAP_BYTES = 64
MAX_LIVE_PREFIX_GAP_BYTES = 128
MAX_ORPHAN_GAP_TOTAL = 64 * 1024

# 64-bit Rust `size_of::<T>()` constants for allocation accounting.
_OBJECT_LOCATION_SLOT_BYTES = 32
_XREF_SLOT_BYTES = 24
_XREF_RECORD_BYTES = 32
_SPAN_ENTRY_BYTES = 24
_OUTLINE_STEP_BYTES = 36
_REPAIR_OBJECT_BYTES = 32
_GAP_PATCH_BYTES = 32
_PAGE_TARGET_BYTES = 4
_STALE_PARENT_BYTES = 16
_USIZE_BYTES = 8
_U64_BYTES = 8

_PDF_WS = frozenset((0, 9, 10, 12, 13, 32))
_TAIL_WS = frozenset((9, 10, 13, 32))
_WORD_STOP = frozenset((0, 9, 10, 12, 13, 32, 60, 62, 91, 93, 47, 37))
_ASCII_WS_BYTES = b" \t\n\x0c\r"
_ASCII_WS_SET = frozenset(_ASCII_WS_BYTES)


def _sat_add_u64(left: int, right: int) -> int:
    total = left + right
    return U64_MAX if total > U64_MAX else total


@dataclass(frozen=True, slots=True)
class ObjectLocation:
    """Complete indirect object span relative to `PdfRange` (`mod.rs:59-62`)."""

    offset: int
    length: int


@dataclass(slots=True)
class RepairObject:
    """Structural object body replacing a known malformed original (`mod.rs:66-70`)."""

    reference: PdfRef
    body: bytes


@dataclass(frozen=True, slots=True)
class GapPatch:
    """Short original source span retained for stability checking (`mod.rs:74-77`)."""

    offset: int
    original: bytes


@dataclass(frozen=True, slots=True)
class FreeSlot:
    """Free xref slot (`XrefKind::Free`)."""


@dataclass(frozen=True, slots=True)
class InUseSlot:
    """Standalone indirect object slot (`XrefKind::InUse`)."""

    offset: int


@dataclass(frozen=True, slots=True)
class CompressedSlot:
    """Object stream member slot (`XrefKind::Compressed`)."""

    stream: int
    index: int


XrefKind = FreeSlot | InUseSlot | CompressedSlot
_FREE_SLOT = FreeSlot()


@dataclass(frozen=True, slots=True)
class XrefSlot:
    """Resolved cross-reference slot (`mod.rs:322-325`)."""

    generation: int
    kind: XrefKind


@dataclass(frozen=True, slots=True)
class XrefRecord:
    """One raw entry parsed from an xref table or stream (`mod.rs:328-331`)."""

    number: int
    slot: XrefSlot


@dataclass(slots=True)
class TrailerDict:
    """Parsed trailer dictionary fields (`Trailer`, `mod.rs:350-357`)."""

    size: int
    root: PdfRef | None
    info: PdfRef | None
    id: bytes | None
    prev: int | None
    encrypt: PdfRef | None


@dataclass(frozen=True, slots=True)
class _OutlineVisit:
    reference: PdfRef
    parent: PdfRef
    previous: PdfRef | None


@dataclass(frozen=True, slots=True)
class _OutlineFinish:
    reference: PdfRef
    missing_previous: PdfRef | None
    expected_last: PdfRef | None


_OutlineStep = _OutlineVisit | _OutlineFinish


class PdfIndex:
    """Validated metadata retained from a PDF input (`mod.rs:80-312`)."""

    def __init__(
        self,
        *,
        range: PdfRange,
        logical_end: int,
        xref_offset: int,
        trailer_size: int,
        trailer_info: PdfRef | None,
        trailer_id: bytes | None,
        catalog: PdfRef,
        object_locations: list[tuple[int, ObjectLocation] | None],
    ) -> None:
        self.range = range
        self.logical_end = logical_end
        self.xref_offset = xref_offset
        self.trailer_size = trailer_size
        self.trailer_info = trailer_info
        self.trailer_id = trailer_id
        self.catalog = catalog
        self.catalog_dict = Dictionary(raw=b"", entries=[])
        self.pages: list[PdfRef] = []
        self.has_outlines = False
        self.object_locations = object_locations
        self.compressed_objects: list[CompressedObject] = []
        self._compressed_numbers: list[int] = []
        self.repair_objects: list[RepairObject] = []
        self._repair_cap = BoundedCapacity(_REPAIR_OBJECT_BYTES)
        self.retained_repair_bytes = 0
        self.stale_page_parents: list[tuple[PdfRef, PdfRef]] = []
        self._stale_parent_cap = BoundedCapacity(_STALE_PARENT_BYTES)
        self.stream_separator_patches: list[int] = []
        self._sep_cap = BoundedCapacity(_U64_BYTES)
        self.gap_patches: list[GapPatch] = []
        self._gap_cap = BoundedCapacity(_GAP_PATCH_BYTES)
        self.retained_gap_bytes = 0
        self.empty_form_checks: list[GapPatch] = []
        self._empty_form_cap = BoundedCapacity(_GAP_PATCH_BYTES)
        self.retained_empty_form_bytes = 0
        self.max_referenced_object = 0

    def rebuild_compressed_numbers(self) -> None:
        self._compressed_numbers = [obj.reference.number for obj in self.compressed_objects]

    def compressed_object(self, reference: PdfRef) -> CompressedObject | None:
        return object_stream.find_compressed_object(
            self.compressed_objects, self._compressed_numbers, reference
        )

    def metadata_location(self, reference: PdfRef) -> ObjectLocation:
        compressed = self.compressed_object(reference)
        if compressed is not None:
            return compressed.container
        return self.object_location(reference)

    def push_repair_entry(
        self,
        obj: RepairObject,
        cap: int,
        locate: Callable[[Caj2pdfError], Caj2pdfError],
    ) -> None:
        try:
            self._repair_cap.push(self.repair_objects, obj, cap, "PDF repair index")
        except Caj2pdfError as exc:
            raise locate(exc) from None

    def push_empty_form_check(
        self,
        patch: GapPatch,
        cap: int,
        locate: Callable[[Caj2pdfError], Caj2pdfError],
    ) -> None:
        try:
            self._empty_form_cap.push(
                self.empty_form_checks, patch, cap, "PDF empty Form proof index"
            )
        except Caj2pdfError as exc:
            raise locate(exc) from None

    def trailer_first_id(self) -> bytes | None:
        if self.trailer_id is None:
            return None
        return first_id_string(self.trailer_id)

    def catalog_dictionary(self) -> bytes:
        return self.catalog_dict.raw

    def catalog_entries(self) -> list[DictEntry]:
        return self.catalog_dict.entries

    def next_free_object_number(self) -> int:
        next_num = max(self.trailer_size, min(self.max_referenced_object + 1, U32_MAX))
        if next_num > MAX_PDF_OBJECTS:
            raise (
                limit("PDF object number", MAX_PDF_OBJECTS, next_num)
                .with_offset(_sat_add_u64(self.range.offset, self.xref_offset))
                .in_pdf(None)
            )
        return next_num

    def object_location(self, reference: PdfRef) -> ObjectLocation:
        slot = (
            self.object_locations[reference.number]
            if reference.number < len(self.object_locations)
            else None
        )
        if slot is not None and slot[0] == reference.generation:
            return slot[1]
        if self.compressed_object(reference) is not None:
            raise pdf_error(
                ErrorKind.UNSUPPORTED_FORMAT,
                self.range.offset,
                (reference.number, reference.generation),
                "compressed PDF object has no standalone source span",
            )
        raise pdf_error(
            ErrorKind.MALFORMED,
            self.range.offset,
            (reference.number, reference.generation),
            "PDF reference does not resolve to a live object",
        )

    @classmethod
    def open(
        cls,
        source: RangedSource,
        range: PdfRange,
        limits: Limits,
        cancellation: Cancellation,
    ) -> PdfIndex:
        """Open, validate, and index a PDF without retaining content streams (`mod.rs:200-311`)."""
        limits.validate()
        try:
            limits.check_input_size(range.length)
        except Caj2pdfError as exc:
            raise exc.with_offset(range.offset).in_pdf(None) from None
        end = range.end()
        if end is None:
            raise invalid("PDF source range overflows")
        source_size = source.size()
        if end > source_size:
            raise truncated(range.offset, range.length, max(0, source_size - range.offset))

        reader = Reader(source, range, limits, cancellation)
        reader.check_header()
        xref_offset, logical_end = reader.find_tail()
        slots, trailer = reader.read_xref_chain(xref_offset)
        if trailer.root is None:
            raise reader.malformed(xref_offset, None, "PDF trailer lacks Root")
        catalog = trailer.root
        location_bytes = len(slots) * _OBJECT_LOCATION_SLOT_BYTES
        if location_bytes > U64_MAX:
            raise invalid("PDF object location index size overflows")
        total_index_bytes = location_bytes + len(slots) * _XREF_SLOT_BYTES
        if total_index_bytes > U64_MAX:
            raise invalid("PDF combined object index size overflows")
        try:
            limits.check_allocation(total_index_bytes)
        except Caj2pdfError as exc:
            raise reader.locate_limit(xref_offset, None, exc) from None

        object_locations: list[tuple[int, ObjectLocation] | None] = [None] * len(slots)
        index = cls(
            range=range,
            logical_end=logical_end,
            xref_offset=xref_offset,
            trailer_size=trailer.size,
            trailer_info=trailer.info,
            trailer_id=trailer.id,
            catalog=catalog,
            object_locations=object_locations,
        )
        object_stream.read_compressed_objects(reader, slots, index)
        reader.validate_objects(slots, index)
        index.stream_separator_patches.sort()
        index.empty_form_checks.sort(key=lambda check: check.offset)
        reader.read_structure(slots, index)
        if trailer.prev is not None and trailer.prev > xref_offset and not index.repair_objects:
            catalog_at = index.metadata_location(index.catalog).offset
            reader.push_repair_body(
                index.catalog_dict,
                index.catalog,
                catalog_at,
                lambda _pos, _entry: True,
                b"",
                index,
            )
        if index.stale_page_parents:
            stale_ref = index.stale_page_parents[0][0]
            location = index.metadata_location(stale_ref)
            raise reader.malformed(
                location.offset,
                stale_ref,
                "stale page Parent is not reachable through validated Kids",
            )
        reader.validate_live_object_spans(index, slots, check_gaps=(trailer.prev is None))
        return index


class Reader:
    """Bounded PDF range reader used by `PdfIndex.open` and TTKN (`mod.rs:359-2701`)."""

    def __init__(
        self,
        source: RangedSource,
        range: PdfRange,
        limits: Limits,
        cancellation: Cancellation,
    ) -> None:
        size = min(WINDOW_BYTES, limits.io_chunk_bytes)
        limits.check_allocation(size)
        self.source = source
        self.range = range
        self.limits = limits
        self.cancellation = cancellation
        self._window_size = size
        self._window = b""
        self._window_offset = 0
        self.allow_encrypted = False

    def syntax_limit(self) -> int:
        return max(1, min(MAX_OBJECT_SYNTAX, self.limits.max_allocation_bytes // 32))

    def absolute(self, relative: int) -> int:
        return _sat_add_u64(self.range.offset, relative)

    def problem(
        self,
        relative: int,
        obj: PdfRef | None,
        kind: ErrorKind,
        reason: str,
    ) -> Caj2pdfError:
        return located_problem(self.range, relative, obj, kind, reason)

    def malformed(self, relative: int, obj: PdfRef | None, reason: str) -> Caj2pdfError:
        return self.problem(relative, obj, ErrorKind.MALFORMED, reason)

    def locate_limit(
        self,
        relative: int,
        obj: PdfRef | None,
        error: Caj2pdfError,
    ) -> Caj2pdfError:
        if not isinstance(error, LimitExceededError):
            return error
        target = None if obj is None else (obj.number, obj.generation)
        return error.or_at(self.absolute(relative), PdfContext(target, repair=False))

    def parse_issue(
        self,
        relative: int,
        obj: PdfRef | None,
        issue: ParseIssue,
    ) -> Caj2pdfError:
        if issue.limit is not None:
            resource, lim, attempted = issue.limit
            err = limit(resource, lim, attempted).with_offset(self.absolute(relative + issue.at))
            if obj is None:
                return err.in_pdf(None)
            return err.in_pdf(obj.number, obj.generation)
        err_m = self.malformed(relative + issue.at, obj, issue.reason)
        return ambiguous_repair(err_m) if issue.ambiguous else err_m

    def byte(self, position: int) -> int | None:
        if position >= self.range.length:
            return None
        wlen = len(self._window)
        if wlen != 0 and self._window_offset <= position < self._window_offset + wlen:
            return self._window[position - self._window_offset]
        amount = min(self._window_size, self.range.length - position)
        data = read_exact_at(
            self.source,
            self.absolute(position),
            amount,
            self.limits,
            self.cancellation,
        )
        self._window = data
        self._window_offset = position
        return data[0]

    def read_bytes(self, position: int, length: int) -> bytes:
        end = position + length
        if end > U64_MAX or end > self.range.length:
            raise self.malformed(position, None, "PDF range ends inside required syntax")
        try:
            self.limits.check_allocation(length)
        except Caj2pdfError as exc:
            raise self.locate_limit(position, None, exc) from None
        if length == 0:
            return b""
        chunk_max = self.limits.io_chunk_bytes
        if length <= chunk_max:
            return read_exact_at(
                self.source,
                self.absolute(position),
                length,
                self.limits,
                self.cancellation,
            )
        parts: list[bytes] = []
        done = 0
        while done < length:
            count = min(length - done, chunk_max)
            parts.append(
                read_exact_at(
                    self.source,
                    self.absolute(position + done),
                    count,
                    self.limits,
                    self.cancellation,
                )
            )
            done += count
        return b"".join(parts)

    def check_header(self) -> None:
        if self.range.length < 8:
            raise self.malformed(0, None, "PDF header is truncated")
        header = self.read_bytes(0, 8)
        if header.startswith(b"%PDF-2.") and 48 <= header[7] <= 57:
            raise self.problem(
                0,
                None,
                ErrorKind.UNSUPPORTED_FORMAT,
                "PDF 2.x is outside the supported input profile",
            )
        if not header.startswith(b"%PDF-1.") or not (48 <= header[7] <= 55):
            raise self.malformed(0, None, "PDF 1.0 through 1.7 header is required")

    def find_tail(self) -> tuple[int, int]:
        take = min(self.range.length, MAX_TAIL_SEARCH)
        start = self.range.length - take
        tail = self.read_bytes(start, take)
        search_end = len(tail)
        while search_end >= 5:
            eof_at = tail.rfind(b"%%EOF", 0, search_end)
            if eof_at < 0:
                break
            search_end = eof_at + 4
            if eof_at > 0 and tail[eof_at - 1] not in (13, 10):
                continue
            lookback = max(0, eof_at - 128)
            marker_at = tail.rfind(b"startxref", lookback, eof_at)
            if marker_at < 0:
                continue
            cursor = marker_at + 9
            while cursor < eof_at and tail[cursor] in _TAIL_WS:
                cursor += 1
            first = cursor
            offset = 0
            while cursor < eof_at and 48 <= tail[cursor] <= 57:
                offset = offset * 10 + (tail[cursor] - 48)
                if offset > U64_MAX:
                    raise self.malformed(start + cursor, None, "startxref offset overflows")
                cursor += 1
            if cursor == first or offset >= start + eof_at:
                continue
            if not all(byte in _TAIL_WS for byte in tail[cursor:eof_at]):
                continue
            logical_end = start + eof_at + 5
            while logical_end < self.range.length:
                ch = self.byte(logical_end)
                if ch is None or ch not in _PDF_WS:
                    break
                logical_end += 1
            if logical_end < self.range.length:
                suffix = tail[logical_end - start :]
                if not footer.block_padding(suffix, self.range.length) and not footer.recognized(
                    suffix, self.absolute(logical_end), self.cancellation
                ):
                    raise ambiguous_repair(
                        self.problem(
                            logical_end,
                            None,
                            ErrorKind.MALFORMED,
                            "bytes after PDF EOF are not a recognized CAJ footer",
                        )
                    )
            return (offset, logical_end)
        raise self.malformed(
            max(0, self.range.length - take),
            None,
            "PDF startxref and EOF were not found in bounded tail",
        )

    def skip_space(self, cursor: int) -> int:
        while True:
            ch = self.byte(cursor)
            if ch is None:
                break
            if ch in _PDF_WS:
                cursor += 1
            elif ch == 37:  # b'%'
                while True:
                    c2 = self.byte(cursor)
                    if c2 is None:
                        break
                    cursor += 1
                    if c2 in (13, 10):
                        break
            else:
                break
        return cursor

    def word(self, cursor: int, maximum: int) -> tuple[bytes, int]:
        cursor = self.skip_space(cursor)
        start = cursor
        result = bytearray()
        while True:
            ch = self.byte(cursor)
            if ch is None or ch in _WORD_STOP:
                break
            if len(result) == maximum:
                raise self.malformed(start, None, "PDF token is too long")
            result.append(ch)
            cursor += 1
        if not result:
            raise self.malformed(start, None, "expected PDF token")
        return (bytes(result), cursor)

    def unsigned(self, cursor: int) -> tuple[int, int]:
        start = cursor
        token, cursor = self.word(cursor, 20)
        if not all(48 <= b <= 57 for b in token):
            raise self.malformed(start, None, "expected nonnegative PDF integer")
        value = 0
        for digit in token:
            value = value * 10 + (digit - 48)
            if value > U64_MAX:
                raise self.malformed(start, None, "PDF integer overflows")
        return (value, cursor)

    def dictionary_at(self, at: int, maximum: int) -> tuple[Dictionary, int]:
        avail = max(0, self.range.length - at)
        amount = min(512, min(maximum, avail))
        if amount == 0:
            raise self.malformed(at, None, "PDF dictionary is truncated")
        while True:
            raw = self.read_bytes(at, amount)
            parser = Syntax(raw)
            parser.skip_space()
            start = parser.pos
            try:
                entries = parser.dictionary(0)
            except ParseError as exc:
                issue = exc.issue
                if issue.incomplete and amount < maximum and at + amount < self.range.length:
                    amount = min(amount * 2, min(maximum, self.range.length - at))
                    continue
                if issue.incomplete and maximum == self.syntax_limit():
                    raise self.locate_limit(
                        at,
                        None,
                        limit("PDF dictionary syntax bytes", maximum, _sat_add_u64(maximum, 1)),
                    ) from None
                raise self.parse_issue(at, None, issue) from None
            end = parser.pos
            for entry in entries:
                entry.pair_start -= start
                entry.pair_end -= start
                entry.value_start -= start
                entry.value_end -= start
            try:
                self.limits.check_allocation((end - start) + len(entries) * DICT_ENTRY_BYTES)
            except Caj2pdfError as exc:
                raise self.locate_limit(at, None, exc) from None
            return (Dictionary(raw=raw[start:end], entries=entries), at + end)

    def read_xref_chain(self, latest: int) -> tuple[list[XrefSlot | None], TrailerDict]:
        cursor = latest
        slots: list[XrefSlot | None] = []
        latest_trailer: TrailerDict | None = None
        visited: list[int] = []
        for _depth in range(MAX_XREF_SECTIONS):
            if cursor in visited:
                raise self.malformed(cursor, None, "PDF xref chain contains a cycle")
            visited.append(cursor)
            records, trailer = self.read_xref_section(cursor)
            if not slots:
                slots_len = trailer.size
                needed = slots_len * _XREF_SLOT_BYTES
                if needed > U64_MAX:
                    raise invalid("PDF xref index size overflows")
                try:
                    self.limits.check_allocation(needed)
                except Caj2pdfError as exc:
                    raise self.locate_limit(cursor, None, exc) from None
                slots = [None] * slots_len
                latest_trailer = TrailerDict(
                    size=trailer.size,
                    root=trailer.root,
                    info=trailer.info,
                    id=trailer.id,
                    prev=trailer.prev,
                    encrypt=trailer.encrypt,
                )
            for record in records:
                if record.number >= len(slots):
                    raise self.malformed(cursor, None, "xref object exceeds trailer Size")
                if slots[record.number] is None:
                    slots[record.number] = record.slot
            if trailer.prev is not None:
                if trailer.prev >= self.range.length:
                    raise self.malformed(trailer.prev, None, "xref Prev exceeds PDF range")
                cursor = trailer.prev
            else:
                if latest_trailer is None:
                    raise self.malformed(cursor, None, "PDF xref has no trailer")
                return (slots, latest_trailer)
        raise self.malformed(cursor, None, "PDF xref revision limit exceeded")

    def read_xref_section(self, at: int) -> tuple[list[XrefRecord], TrailerDict]:
        cursor = at
        if self.read_bytes(cursor, 4) != b"xref":
            return self.read_xref_stream(at)
        cursor += 4
        records: list[XrefRecord] = []
        records_cap = BoundedCapacity(_XREF_RECORD_BYTES)
        while True:
            cursor = self.skip_space(cursor)
            if self.read_bytes(cursor, 7) == b"trailer":
                cursor += 7
                cursor = self.skip_space(cursor)
                dictionary, _ = self.dictionary_at(cursor, self.syntax_limit())
                trailer = self.parse_trailer(dictionary, cursor)
                records.sort(key=lambda rec: rec.number)
                for idx in range(len(records) - 1):
                    if records[idx].number == records[idx + 1].number:
                        raise self.malformed(at, None, "duplicate xref entry in one revision")
                return (records, trailer)
            subsection_at = cursor
            start, cursor = self.unsigned(cursor)
            count, cursor = self.unsigned(cursor)
            if count == 0 or start + count > U64_MAX:
                raise self.malformed(subsection_at, None, "invalid PDF xref subsection range")
            if start + count > MAX_PDF_OBJECTS + 1:
                raise self.locate_limit(
                    subsection_at,
                    None,
                    limit("PDF object index", MAX_PDF_OBJECTS + 1, start + count),
                )
            cursor = self.skip_space(cursor)
            for step in range(count):
                number = start + step
                line = self.read_bytes(cursor, 20)
                if number == 0 and line == b"0000000000 65536 f \n":
                    slot: XrefSlot | None = XrefSlot(generation=U16_MAX, kind=_FREE_SLOT)
                else:
                    slot = parse_xref_entry(line)
                if slot is None:
                    raise self.malformed(cursor, None, "invalid fixed-width xref entry")
                if isinstance(slot.kind, InUseSlot) and slot.kind.offset >= self.range.length:
                    raise self.malformed(
                        cursor,
                        PdfRef(number, slot.generation),
                        "xref object offset exceeds PDF range",
                    )
                try:
                    records_cap.push(
                        records,
                        XrefRecord(number=number, slot=slot),
                        self.limits.max_allocation_bytes,
                        "PDF xref records",
                    )
                except Caj2pdfError as exc:
                    raise self.locate_limit(cursor, None, exc) from None
                cursor += 20

    def read_xref_stream(self, at: int) -> tuple[list[XrefRecord], TrailerDict]:
        head = self.load_head(at, None)
        reference = head.reference
        dictionary = head.dictionary
        if dictionary is None:
            raise self.malformed(at, reference, "xref stream lacks a dictionary")
        type_raw = dictionary.value(b"Type")
        if reference.generation != 0 or type_raw is None or exact_name(type_raw) != b"XRef":
            raise self.malformed(
                at,
                reference,
                "startxref does not point to an xref table or stream",
            )
        if not isinstance(head.tail, StreamTail):
            raise self.malformed(at, reference, "xref object is not a stream")
        data_start = head.tail.data_start
        trailer = self.parse_trailer(dictionary, at)
        w_raw = dictionary.value(b"W")
        widths = None if w_raw is None else unsigned_array(w_raw, 3)
        if widths is None or len(widths) != 3 or any(w > 8 for w in widths):
            raise self.malformed(at, reference, "xref stream has invalid W")
        row_width = sum(widths)
        if row_width == 0:
            raise self.malformed(at, reference, "xref stream has empty W")
        idx_raw = dictionary.value(b"Index")
        indices = (
            [0, trailer.size]
            if idx_raw is None
            else unsigned_array(idx_raw, MAX_XREF_INDEX_VALUES)
        )
        if not indices or len(indices) % 2 != 0:
            raise self.malformed(at, reference, "xref stream has invalid Index")
        rows = 0
        previous_end = 0
        for pos in range(0, len(indices), 2):
            sub_start = indices[pos]
            sub_count = indices[pos + 1]
            sub_end = sub_start + sub_count
            if sub_end > U64_MAX:
                raise self.malformed(at, reference, "xref Index range overflows")
            if sub_count == 0 or sub_start < previous_end or sub_end > trailer.size:
                raise self.malformed(
                    at, reference, "xref Index ranges overlap or exceed Size"
                )
            previous_end = sub_end
            rows += sub_count
            if rows > U64_MAX:
                raise self.malformed(at, reference, "xref Index row count overflows")

        filter_raw = dictionary.value(b"Filter")
        filter_name: bytes | None = None
        if filter_raw is not None:
            parsed_filter = exact_name(filter_raw)
            if parsed_filter is None or parsed_filter != b"FlateDecode":
                raise self.problem(
                    at,
                    reference,
                    ErrorKind.UNSUPPORTED_FORMAT,
                    "xref stream filter is unsupported",
                )
            filter_name = parsed_filter

        parms_raw = dictionary.value(b"DecodeParms")
        if parms_raw is None:
            predictor = False
        elif filter_name is not None and xref_up_parameters(parms_raw, row_width):
            predictor = True
        else:
            raise self.problem(
                at,
                reference,
                ErrorKind.UNSUPPORTED_FORMAT,
                "xref stream decode parameters are unsupported",
            )
        if dictionary.value(b"F") is not None:
            raise self.problem(
                at,
                reference,
                ErrorKind.UNSUPPORTED_FORMAT,
                "xref stream external data is unsupported",
            )
        decoded_len = rows * (row_width + (1 if predictor else 0))
        if decoded_len > U64_MAX:
            raise self.malformed(at, reference, "xref stream decoded size overflows")
        cap = min(MAX_XREF_STREAM_BYTES, self.limits.max_allocation_bytes // 8)
        attempted_dec = _sat_add_u64(decoded_len, 1)
        if attempted_dec > cap:
            raise self.locate_limit(
                at, reference, limit("PDF xref decoded bytes", cap, attempted_dec)
            )
        len_raw = dictionary.value(b"Length")
        length = None if len_raw is None else exact_unsigned(len_raw)
        if length is None:
            raise self.problem(
                at,
                reference,
                ErrorKind.UNSUPPORTED_FORMAT,
                "xref stream requires a direct Length",
            )
        if length > cap:
            raise self.locate_limit(at, reference, limit("PDF xref encoded bytes", cap, length))
        data_at = at + data_start
        if data_at > U64_MAX:
            raise self.malformed(at, reference, "xref stream offset overflows")
        after_data = data_at + length
        if after_data > U64_MAX:
            raise self.malformed(data_at, reference, "xref stream length overflows")
        self.check_stream_tail(after_data, reference)
        encoded = self.read_bytes(data_at, length)
        if filter_name is not None:
            try:
                decoded = bytearray(
                    inflate_pdf_stream(
                        encoded,
                        decoded_len,
                        exact=True,
                        chunk_bytes=self.limits.io_chunk_bytes,
                        cancellation=self.cancellation,
                    )
                )
            except Caj2pdfError as exc:
                if exc.kind is ErrorKind.MALFORMED:
                    raise self.malformed(data_at, reference, exc.reason) from None
                raise self.locate_limit(data_at, reference, exc) from None
        else:
            if len(encoded) != decoded_len:
                raise self.malformed(
                    data_at,
                    reference,
                    "xref stream length disagrees with W and Index",
                )
            decoded = bytearray(encoded)

        records: list[XrefRecord] = []
        records_cap = BoundedCapacity(_XREF_RECORD_BYTES)
        position = 0
        previous_row = bytearray(24)
        w0, w1, w2 = widths
        dec_len = len(decoded)
        for pair_idx in range(0, len(indices), 2):
            sub_start = indices[pair_idx]
            sub_count = indices[pair_idx + 1]
            for number in range(sub_start, sub_start + sub_count):
                if len(records) % 1024 == 0 and self.cancellation.is_cancelled():
                    raise cancelled()
                if predictor:
                    algorithm = decoded[position]
                    if algorithm != 2:
                        raise self.problem(
                            data_at,
                            reference,
                            ErrorKind.UNSUPPORTED_FORMAT
                            if algorithm <= 4
                            else ErrorKind.MALFORMED,
                            "xref stream PNG row algorithm is not Up",
                        )
                    position += 1
                    for col in range(row_width):
                        val = (decoded[position + col] + previous_row[col]) & 0xFF
                        decoded[position + col] = val
                        previous_row[col] = val
                if position + row_width > dec_len:
                    raise self.malformed(data_at, reference, "xref stream row is truncated")
                if w0 == 0:
                    entry_type = 1
                else:
                    entry_type = int.from_bytes(decoded[position : position + w0], "big")
                    position += w0
                field2 = int.from_bytes(decoded[position : position + w1], "big") if w1 else 0
                position += w1
                field3 = int.from_bytes(decoded[position : position + w2], "big") if w2 else 0
                position += w2
                if entry_type == 0:
                    slot_kind: XrefKind = _FREE_SLOT
                    gen_raw = field3
                elif entry_type == 1:
                    if field2 >= self.range.length:
                        raise self.malformed(
                            data_at, reference, "xref object offset exceeds PDF range"
                        )
                    slot_kind = InUseSlot(field2)
                    gen_raw = field3
                elif entry_type == 2:
                    if field2 == 0 or field2 >= trailer.size or field3 >= MAX_PDF_OBJECTS:
                        raise self.malformed(
                            data_at,
                            reference,
                            "xref compressed object stream or index is invalid",
                        )
                    slot_kind = CompressedSlot(stream=field2, index=field3)
                    gen_raw = 0
                else:
                    raise self.problem(
                        data_at,
                        reference,
                        ErrorKind.UNSUPPORTED_FORMAT,
                        "xref entry type is unsupported",
                    )
                if gen_raw > U16_MAX:
                    raise self.malformed(data_at, reference, "xref generation exceeds 16 bits")
                try:
                    records_cap.push(
                        records,
                        XrefRecord(
                            number=number,
                            slot=XrefSlot(generation=gen_raw, kind=slot_kind),
                        ),
                        self.limits.max_allocation_bytes,
                        "PDF xref records",
                    )
                except Caj2pdfError as exc:
                    raise self.locate_limit(data_at, reference, exc) from None

        self_valid = False
        for rec in records:
            if rec.number == reference.number:
                self_valid = (
                    rec.slot.generation == 0
                    and isinstance(rec.slot.kind, InUseSlot)
                    and rec.slot.kind.offset == at
                )
                break
        if not self_valid:
            raise self.malformed(at, reference, "xref stream has no valid self entry")
        return (records, trailer)

    def parse_trailer(self, dictionary: Dictionary, at: int) -> TrailerDict:
        self.reject_duplicate_names(dictionary, at, None)
        if dictionary.value(b"Encrypt") is not None and not self.allow_encrypted:
            raise self.problem(at, None, ErrorKind.ENCRYPTED, "encrypted PDFs are unsupported")
        if dictionary.value(b"XRefStm") is not None:
            raise self.problem(
                at,
                None,
                ErrorKind.UNSUPPORTED_FORMAT,
                "hybrid xref streams are unsupported",
            )
        size_val = dictionary.value(b"Size")
        if size_val is None:
            raise self.malformed(at, None, "PDF trailer lacks Size")
        size_raw = exact_unsigned(size_val)
        if size_raw is None or size_raw == 0:
            raise self.malformed(at, None, "invalid PDF trailer Size")
        if size_raw > MAX_PDF_OBJECTS + 1:
            raise self.locate_limit(
                at, None, limit("PDF object index", MAX_PDF_OBJECTS + 1, size_raw)
            )
        root_val = dictionary.value(b"Root")
        root: PdfRef | None = None
        if root_val is not None:
            root = exact_reference(root_val)
            if root is None:
                raise self.malformed(at, None, "invalid PDF trailer Root")
        info_val = dictionary.value(b"Info")
        info: PdfRef | None = None
        if info_val is not None:
            info = exact_reference(info_val)
            if info is None:
                raise self.malformed(at, None, "invalid PDF trailer Info")
        id_val = dictionary.value(b"ID")
        if id_val is not None and first_id_string(id_val) is None:
            raise self.malformed(at, None, "PDF trailer ID must be an array of two strings")
        prev_val = dictionary.value(b"Prev")
        prev: int | None = None
        if prev_val is not None:
            prev = exact_unsigned(prev_val)
            if prev is None:
                raise self.malformed(at, None, "invalid PDF trailer Prev")
        enc_val = dictionary.value(b"Encrypt")
        encrypt: PdfRef | None = None
        if enc_val is not None:
            encrypt = exact_reference(enc_val)
            if encrypt is None:
                raise self.malformed(at, None, "invalid PDF trailer Encrypt")
        return TrailerDict(
            size=size_raw,
            root=root,
            info=info,
            id=id_val,
            prev=prev,
            encrypt=encrypt,
        )

    def reject_duplicate_names(
        self,
        dictionary: Dictionary,
        at: int,
        obj: PdfRef | None,
    ) -> None:
        reject_duplicate_names(dictionary, self.range, at, obj, self.limits)

    def load_head(self, at: int, expected: PdfRef | None) -> ObjectHead:
        return self.load_head_mode(at, expected, resource_repair=False)

    def load_head_mode(
        self,
        at: int,
        expected: PdfRef | None,
        *,
        resource_repair: bool,
    ) -> ObjectHead:
        maximum = min(self.syntax_limit(), max(0, self.range.length - at))
        amount = first_head_read(self.range, at, expected, maximum)
        while True:
            raw = self.read_bytes(at, amount)
            try:
                head = (
                    parse_resource_repair_candidate(raw)
                    if resource_repair
                    else parse_object_head(raw)
                )
            except ParseError as exc:
                issue = exc.issue
                if (issue.incomplete or issue.at >= max(0, amount - 32)) and amount < maximum:
                    amount = min(amount * 2, maximum)
                    continue
                if issue.incomplete and maximum == self.syntax_limit():
                    raise self.locate_limit(
                        at,
                        expected,
                        limit("PDF object syntax bytes", maximum, _sat_add_u64(maximum, 1)),
                    ) from None
                raise self.parse_issue(at, expected, issue) from None
            if expected is not None and expected != head.reference:
                raise self.malformed(at, expected, "xref points to a different object header")
            overhead = 0
            if head.dictionary is not None:
                overhead = (
                    len(head.dictionary.raw)
                    + len(head.dictionary.entries) * DICT_ENTRY_BYTES
                )
            try:
                self.limits.check_allocation(
                    amount + overhead + len(head.references) * PDF_REF_BYTES
                )
            except Caj2pdfError as exc:
                raise self.locate_limit(at, expected, exc) from None
            return head

    def load_object(
        self,
        at: int,
        expected: PdfRef,
        slots: list[XrefSlot | None],
    ) -> tuple[ObjectHead, ObjectLocation]:
        try:
            head = self.load_head(at, expected)
        except Caj2pdfError as exc:
            if exc.reason == "duplicate nested PDF dictionary keys have undefined value":
                head = resource_repair.repair_resource_duplicate(self, at, expected, slots)
            else:
                raise
        if isinstance(head.tail, EndObjectTail):
            end = at + head.tail.end
        else:
            data_start = head.tail.data_start
            dictionary = head.dictionary
            if dictionary is None:
                raise self.malformed(at, expected, "stream has no dictionary")
            length_value = dictionary.value(b"Length")
            if length_value is None:
                raise self.malformed(at, expected, "stream lacks Length")
            direct_len = exact_unsigned(length_value)
            if direct_len is not None:
                length = direct_len
            else:
                len_ref = exact_reference(length_value)
                if len_ref is None:
                    raise self.malformed(at, expected, "invalid stream Length")
                length = self.resolve_length(len_ref, slots)
            data_at = at + data_start
            after_data = data_at + length
            if after_data > U64_MAX:
                raise self.malformed(data_at, expected, "stream extent overflows")
            end = self.check_stream_tail(after_data, expected)
        return (head, ObjectLocation(offset=at, length=end - at))

    def load_indexed_object(
        self,
        at: int,
        reference: PdfRef,
        slots: list[XrefSlot | None],
        index: PdfIndex,
    ) -> tuple[ObjectHead, ObjectLocation]:
        return object_stream.load_indexed_object(self, at, reference, slots, index)

    def resolve_length(self, reference: PdfRef, slots: list[XrefSlot | None]) -> int:
        slot = slots[reference.number] if reference.number < len(slots) else None
        if slot is not None and slot.generation == reference.generation:
            if isinstance(slot.kind, InUseSlot):
                offset = slot.kind.offset
            elif isinstance(slot.kind, CompressedSlot):
                raise self.problem(
                    0,
                    reference,
                    ErrorKind.UNSUPPORTED_FORMAT,
                    "compressed indirect stream Length is unsupported",
                )
            else:
                raise self.malformed(0, reference, "indirect stream Length does not resolve")
        else:
            raise self.malformed(0, reference, "indirect stream Length does not resolve")
        head = self.load_head(offset, reference)
        if not isinstance(head.tail, EndObjectTail):
            raise self.malformed(
                offset, reference, "indirect stream Length is not an integer object"
            )
        if head.scalar is None:
            raise self.malformed(offset, reference, "indirect stream Length is not an integer")
        s0, s1 = head.scalar
        value = exact_unsigned(head.bytes[s0:s1])
        if value is None:
            raise self.malformed(offset, reference, "invalid indirect stream Length")
        return value

    def check_stream_tail(self, after_data: int, obj: PdfRef | None) -> int:
        cursor = after_data
        while True:
            ch = self.byte(cursor)
            if ch is None or ch not in _PDF_WS:
                break
            cursor += 1
            if cursor - after_data > MAX_STREAM_TAIL_SPACE:
                raise self.malformed(
                    cursor - 1,
                    obj,
                    "stream tail whitespace exceeds bounded profile",
                )
        if self.read_bytes(cursor, 9) != b"endstream":
            raise self.malformed(cursor, obj, "stream Length does not end at endstream")
        cursor += 9
        cursor = self.skip_space(cursor)
        if self.read_bytes(cursor, 6) != b"endobj":
            raise self.malformed(cursor, obj, "stream lacks endobj")
        return cursor + 6

    def validate_objects(self, slots: list[XrefSlot | None], index: PdfIndex) -> None:
        object_stream_links: list[ObjectStreamLink] = []
        links_cap = BoundedCapacity(_OBJ_STREAM_LINK_BYTES)
        for number in range(1, len(slots)):
            slot = slots[number]
            if slot is None:
                continue
            generation = slot.generation
            reference = PdfRef(number, generation)
            if isinstance(slot.kind, FreeSlot):
                continue
            if isinstance(slot.kind, InUseSlot):
                offset = slot.kind.offset
            else:
                offset = index.metadata_location(reference).offset
            if offset >= index.logical_end:
                raise self.malformed(
                    offset, reference, "live PDF object begins after logical EOF"
                )
            try:
                head, location = self.load_indexed_object(offset, reference, slots, index)
            except Caj2pdfError as exc:
                if (
                    is_malformed_pdf(exc)
                    and exc.reason == "stream Length does not end at endstream"
                    and isinstance(slot.kind, InUseSlot)
                ):
                    recovered = empty_form.recover_indexed_empty_form(
                        self, offset, reference, slots, index
                    )
                    if recovered is None:
                        raise
                    head, location = recovered
                else:
                    raise
            check_live_object_end(self.range, offset, reference, location, index.logical_end)
            if (
                isinstance(head.tail, StreamTail)
                and head.tail.data_start > 0
                and head.bytes[head.tail.data_start - 1] == 13
            ):
                patch_at = offset + head.tail.data_start - 1
                if patch_at > U64_MAX:
                    raise self.malformed(offset, reference, "stream separator offset overflows")
                try:
                    index._sep_cap.push(
                        index.stream_separator_patches,
                        patch_at,
                        self.limits.max_allocation_bytes // 8,
                        "PDF stream separator patches",
                    )
                except Caj2pdfError as exc:
                    raise self.locate_limit(patch_at, reference, exc) from None
            if head.dictionary is not None:
                if head.resource_duplicate is not None:
                    self.push_repair_body(
                        head.dictionary,
                        reference,
                        offset,
                        lambda _pos, _entry: True,
                        b"",
                        index,
                    )
                type_raw = head.dictionary.value(b"Type")
                kind_name = (exact_name(type_raw) if type_raw is not None else None) or b""
                self.check_dictionary_duplicates(
                    head.dictionary, reference, offset, kind_name, index
                )
            object_stream.record_object_stream_link(
                self, head, reference, offset, object_stream_links, links_cap
            )
            stale_parent: PdfRef | None = None
            if head.dictionary is not None and isinstance(head.tail, EndObjectTail):
                t_raw = head.dictionary.value(b"Type")
                if t_raw is not None and exact_name(t_raw) == b"Page":
                    p_raw = head.dictionary.value(b"Parent")
                    if p_raw is not None:
                        stale_parent = exact_reference(p_raw)
            for target in head.references:
                live = slots[target.number] if target.number < len(slots) else None
                is_live = (
                    live is not None
                    and isinstance(live.kind, (InUseSlot, CompressedSlot))
                    and live.generation == target.generation
                )
                if not is_live:
                    if (
                        live is not None
                        and isinstance(live.kind, FreeSlot)
                        and stale_parent == target
                        and head.references.count(target) == 1
                    ):
                        try:
                            index._stale_parent_cap.push(
                                index.stale_page_parents,
                                (reference, target),
                                self.limits.max_allocation_bytes // 8,
                                "PDF stale page parent candidates",
                            )
                        except Caj2pdfError as exc:
                            raise self.locate_limit(offset, reference, exc) from None
                        continue
                    raise self.malformed(
                        offset,
                        reference,
                        "PDF object contains a dangling indirect reference",
                    )
            if head.max_reference > index.max_referenced_object:
                index.max_referenced_object = head.max_reference
            if number > index.max_referenced_object:
                index.max_referenced_object = number
            if isinstance(slot.kind, InUseSlot):
                index.object_locations[number] = (generation, location)
        object_stream.validate_object_stream_collections(self, object_stream_links)

    def read_structure(self, slots: list[XrefSlot | None], index: PdfIndex) -> None:
        if index.trailer_info is not None:
            info_ref = index.trailer_info
            try:
                info_loc = index.metadata_location(info_ref)
            except Caj2pdfError:
                raise self.malformed(
                    index.xref_offset,
                    info_ref,
                    "trailer Info does not resolve to a live object",
                ) from None
            info_head, _ = self.load_indexed_object(info_loc.offset, info_ref, slots, index)
            if info_head.dictionary is None:
                raise self.malformed(info_loc.offset, info_ref, "trailer Info is not a dictionary")
            if info_head.dictionary.value(b"Type") is not None:
                raise self.malformed(
                    info_loc.offset,
                    info_ref,
                    "trailer Info references a typed non-information dictionary",
                )

        catalog_loc = index.metadata_location(index.catalog)
        catalog_head, _ = self.load_indexed_object(
            catalog_loc.offset, index.catalog, slots, index
        )
        catalog = catalog_head.dictionary
        if catalog is None:
            raise self.malformed(catalog_loc.offset, index.catalog, "Catalog is not a dictionary")
        cat_type = catalog.value(b"Type")
        if cat_type is None or exact_name(cat_type) != b"Catalog":
            raise self.malformed(catalog_loc.offset, index.catalog, "trailer Root is not a Catalog")
        if catalog.value(b"Perms") is not None:
            raise self.problem(
                catalog_loc.offset,
                index.catalog,
                ErrorKind.UNSUPPORTED_FORMAT,
                "signed PDF edits are unsupported",
            )
        acro_val = catalog.value(b"AcroForm")
        if acro_val is not None:
            form_ref = exact_reference(acro_val)
            if form_ref is None:
                raise self.problem(
                    catalog_loc.offset,
                    index.catalog,
                    ErrorKind.UNSUPPORTED_FORMAT,
                    "direct or malformed AcroForm dictionaries are unsupported",
                )
            form_loc = index.metadata_location(form_ref)
            form_head, _ = self.load_indexed_object(form_loc.offset, form_ref, slots, index)
            if form_head.dictionary is None:
                raise self.malformed(form_loc.offset, form_ref, "AcroForm is not a dictionary")
            flags_raw = form_head.dictionary.value(b"SigFlags")
            if flags_raw is not None:
                flags = exact_unsigned(flags_raw)
                if flags is None:
                    raise self.malformed(form_loc.offset, form_ref, "AcroForm SigFlags is invalid")
                if flags != 0:
                    raise self.problem(
                        form_loc.offset,
                        form_ref,
                        ErrorKind.UNSUPPORTED_FORMAT,
                        "AcroForm signature indicators are unsupported",
                    )

        pages_raw = catalog.value(b"Pages")
        pages_root = None if pages_raw is None else exact_reference(pages_raw)
        if pages_root is None:
            raise self.malformed(
                catalog_loc.offset, index.catalog, "Catalog lacks Pages reference"
            )

        pages: list[PdfRef] = []
        pages_cap = BoundedCapacity(PDF_REF_BYTES)
        walk_cap = BoundedCapacity(PAGE_STEP_BYTES)
        max_stack_bytes = self.limits.max_allocation_bytes

        def _push_walk(stack: list[PageStep], step: PageStep) -> None:
            walk_cap.push(stack, step, max_stack_bytes, "PDF page tree stack")

        try:
            walk = PageWalk.start(pages_root, _push_walk)
        except Caj2pdfError as exc:
            raise self.locate_limit(catalog_loc.offset, index.catalog, exc) from None

        visited = [False] * len(slots)
        contents_validated = [False] * len(slots)
        while True:
            visit = walk.next(len(pages))
            if visit is None:
                break
            if isinstance(visit, CountMismatch):
                loc = index.metadata_location(visit.reference)
                raise self.malformed(
                    loc.offset,
                    visit.reference,
                    "Pages Count does not equal leaf descendants",
                )
            reference = visit.reference
            parent = visit.parent
            location = index.metadata_location(reference)
            if visited[reference.number]:
                raise self.malformed(
                    0, reference, "page tree contains a cycle or duplicate child"
                )
            visited[reference.number] = True
            head, _ = self.load_indexed_object(location.offset, reference, slots, index)
            dictionary = head.dictionary
            if dictionary is None:
                raise self.malformed(
                    location.offset, reference, "page tree object is not a dictionary"
                )
            type_raw = dictionary.value(b"Type")
            kind = None if type_raw is None else exact_name(type_raw)
            if kind is None:
                raise self.malformed(location.offset, reference, "page tree object lacks Type")
            parent_raw = dictionary.value(b"Parent")
            actual_parent: PdfRef | None = None
            if parent_raw is not None:
                actual_parent = exact_reference(parent_raw)
                if actual_parent is None:
                    raise self.malformed(
                        location.offset, reference, "page tree Parent is not a reference"
                    )
            if actual_parent != parent:
                if kind == b"Page" and parent is not None and actual_parent is not None:
                    pair = (reference, actual_parent)
                    if pair in index.stale_page_parents:
                        pos = index.stale_page_parents.index(pair)
                        self.repair_page_parent(
                            dictionary, reference, parent, location.offset, index
                        )
                        last_item = index.stale_page_parents.pop()
                        if pos < len(index.stale_page_parents):
                            index.stale_page_parents[pos] = last_item
                    else:
                        raise self.malformed(
                            location.offset,
                            reference,
                            "page tree Parent link disagrees with Kids",
                        )
                else:
                    raise self.malformed(
                        location.offset,
                        reference,
                        "page tree Parent link disagrees with Kids",
                    )
            mb_raw = dictionary.value(b"MediaBox")
            if mb_raw is not None:
                self.validate_media_box(mb_raw, reference, location.offset, slots, index)
                has_media_box = True
            else:
                has_media_box = visit.inherited_media_box
            if kind == b"Pages":
                cnt_raw = dictionary.value(b"Count")
                cnt = None if cnt_raw is None else exact_unsigned(cnt_raw)
                if cnt is None or cnt > U32_MAX:
                    raise self.malformed(
                        location.offset, reference, "Pages node lacks valid Count"
                    )
                try:
                    self.limits.check_pages(cnt)
                except Caj2pdfError as exc:
                    raise self.locate_limit(location.offset, reference, exc) from None
                kids_raw = dictionary.value(b"Kids")
                kids = (
                    None
                    if kids_raw is None
                    else reference_array(kids_raw, self.limits.max_pages)
                )
                if kids is None:
                    raise self.malformed(
                        location.offset, reference, "Pages node lacks valid Kids"
                    )
                if not kids or len(kids) > cnt:
                    raise self.malformed(
                        location.offset, reference, "Pages Count/Kids are inconsistent"
                    )
                try:
                    walk.push_kids(reference, cnt, kids, has_media_box, len(pages), _push_walk)
                except Caj2pdfError as exc:
                    raise self.locate_limit(location.offset, reference, exc) from None
            elif kind == b"Page":
                if not has_media_box:
                    raise self.malformed(
                        location.offset, reference, "Page lacks inherited MediaBox"
                    )
                contents_raw = dictionary.value(b"Contents")
                if contents_raw is not None:
                    self.validate_page_contents(
                        contents_raw, reference, location.offset, slots, index, contents_validated
                    )
                try:
                    pages_cap.push(
                        pages, reference, self.limits.max_allocation_bytes, "PDF page index"
                    )
                    self.limits.check_pages(len(pages))
                except Caj2pdfError as exc:
                    raise self.locate_limit(location.offset, reference, exc) from None
            else:
                raise self.malformed(
                    location.offset, reference, "Kids entry is not Page or Pages"
                )

        index.pages = pages
        index.catalog_dict = catalog
        outline_val = index.catalog_dict.value(b"Outlines")
        if outline_val is not None:
            outline_ref = exact_reference(outline_val)
            if outline_ref is None:
                raise self.malformed(
                    catalog_loc.offset, index.catalog, "invalid Catalog Outlines reference"
                )
            outline_loc = index.metadata_location(outline_ref)
            out_head, _ = self.load_indexed_object(outline_loc.offset, outline_ref, slots, index)
            if out_head.dictionary is None:
                raise self.malformed(
                    outline_loc.offset, outline_ref, "Outlines root is not a dictionary"
                )
            index.has_outlines = self.validate_outline_tree(
                out_head.dictionary, outline_ref, outline_loc.offset, slots, index
            )

    def validate_media_box(
        self,
        value: bytes,
        owner: PdfRef,
        owner_offset: int,
        slots: list[XrefSlot | None],
        index: PdfIndex,
    ) -> None:
        if media_box(value) is not None:
            return
        ref = exact_reference(value)
        if ref is not None:
            location = index.metadata_location(ref)
            head, _ = self.load_indexed_object(location.offset, ref, slots, index)
            if head.scalar is not None:
                s0, s1 = head.scalar
                if media_box(head.bytes[s0:s1]) is not None:
                    return
            raise self.malformed(
                location.offset, ref, "indirect MediaBox is not a valid rectangle array"
            )
        raise self.malformed(owner_offset, owner, "page tree MediaBox is invalid")

    def validate_page_contents(
        self,
        value: bytes,
        page: PdfRef,
        page_offset: int,
        slots: list[XrefSlot | None],
        index: PdfIndex,
        contents_validated: list[bool],
    ) -> None:
        ref = exact_reference(value)
        if ref is not None:
            if ref.number < len(contents_validated) and contents_validated[ref.number]:
                return
            location = index.metadata_location(ref)
            head, _ = self.load_indexed_object(location.offset, ref, slots, index)
            if isinstance(head.tail, StreamTail):
                contents_validated[ref.number] = True
                return
            refs: list[PdfRef] | None = None
            if head.scalar is not None:
                s0, s1 = head.scalar
                refs = reference_array(head.bytes[s0:s1], len(slots))
            if refs is None:
                raise self.malformed(
                    page_offset, page, "Page Contents is not a stream or stream array"
                )
            for stream_ref in refs:
                self.validate_content_stream(stream_ref, slots, index)
            contents_validated[ref.number] = True
            return
        refs_direct = reference_array(value, len(slots))
        if refs_direct is None:
            raise self.malformed(
                page_offset, page, "Page Contents must be a stream reference or reference array"
            )
        for stream_ref in refs_direct:
            self.validate_content_stream(stream_ref, slots, index)

    def validate_content_stream(
        self,
        reference: PdfRef,
        slots: list[XrefSlot | None],
        index: PdfIndex,
    ) -> None:
        location = index.metadata_location(reference)
        head, _ = self.load_indexed_object(location.offset, reference, slots, index)
        if not isinstance(head.tail, StreamTail):
            raise self.malformed(
                location.offset, reference, "Page Contents array member is not a stream"
            )

    def validate_outline_tree(
        self,
        root: Dictionary,
        root_ref: PdfRef,
        root_offset: int,
        slots: list[XrefSlot | None],
        index: PdfIndex,
    ) -> bool:
        root_type = root.value(b"Type")
        if root_type is not None and exact_name(root_type) != b"Outlines":
            raise self.malformed(root_offset, root_ref, "outline root Type is invalid")
        first_raw = root.value(b"First")
        last_raw = root.value(b"Last")
        first = None if first_raw is None else exact_reference(first_raw)
        last = None if last_raw is None else exact_reference(last_raw)
        count_raw = root.value(b"Count")
        root_count: int | None = None
        if count_raw is not None:
            root_count = exact_unsigned(count_raw)
            if root_count is None:
                raise self.malformed(root_offset, root_ref, "outline root Count is invalid")
        if first is None or last is None:
            if first_raw is None and last_raw is None:
                if (root_count or 0) != 0:
                    raise self.malformed(
                        root_offset, root_ref, "empty outline root has nonzero Count"
                    )
                return False
            raise self.malformed(
                root_offset, root_ref, "outline root First and Last must be valid references"
            )
        if root_count == 0:
            raise self.malformed(
                root_offset, root_ref, "nonempty outline root has zero Count"
            )

        visited = [False] * len(slots)
        target_bytes = len(slots) * _PAGE_TARGET_BYTES
        if target_bytes > U64_MAX:
            raise invalid("PDF outline destination index size overflows")
        try:
            self.limits.check_allocation(target_bytes)
        except Caj2pdfError as exc:
            raise self.locate_limit(root_offset, root_ref, exc) from None
        page_targets: list[int | None] = [None] * len(slots)
        for page in index.pages:
            page_targets[page.number] = page.generation

        loaded_dests: list[NamedDestination] | None = None
        loaded_dest_names: list[bytes] = []
        stack: list[_OutlineStep] = []
        stack_cap = BoundedCapacity(_OUTLINE_STEP_BYTES)

        def _push(step: _OutlineStep, loc_at: int, loc_obj: PdfRef) -> None:
            try:
                stack_cap.push(stack, step, self.limits.max_allocation_bytes, "PDF outline stack")
            except Caj2pdfError as exc:
                raise self.locate_limit(loc_at, loc_obj, exc) from None

        _push(_OutlineVisit(first, root_ref, None), root_offset, root_ref)
        item_count = 0
        completed = root_ref
        last_visited = root_ref
        while stack:
            step = stack.pop()
            if isinstance(step, _OutlineFinish):
                loc = index.metadata_location(step.reference)
                replacement_last = self.outline_last_repair(
                    step.expected_last, completed, last_visited, loc.offset, step.reference
                )
                if step.missing_previous is not None or replacement_last is not None:
                    fin_head, _ = self.load_indexed_object(
                        loc.offset, step.reference, slots, index
                    )
                    if fin_head.dictionary is None:
                        raise self.malformed(
                            loc.offset, step.reference, "outline item is not a dictionary"
                        )
                    self.repair_outline_links(
                        fin_head.dictionary,
                        step.reference,
                        loc.offset,
                        step.missing_previous,
                        replacement_last,
                        index,
                    )
                completed = step.reference
                continue

            location = index.metadata_location(step.reference)
            if visited[step.reference.number]:
                raise self.malformed(
                    location.offset,
                    step.reference,
                    "outline tree contains a cycle or repeated item",
                )
            visited[step.reference.number] = True
            last_visited = step.reference
            item_count += 1
            if item_count > U32_MAX:
                raise limit("PDF outline items", self.limits.max_bookmarks, U64_MAX)
            try:
                self.limits.check_bookmarks(item_count)
            except Caj2pdfError as exc:
                raise self.locate_limit(location.offset, step.reference, exc) from None
            head, _ = self.load_indexed_object(location.offset, step.reference, slots, index)
            item = head.dictionary
            if item is None:
                raise self.malformed(
                    location.offset, step.reference, "outline item is not a dictionary"
                )
            item_type = item.value(b"Type")
            if item_type is not None and exact_name(item_type) in (b"Page", b"Pages"):
                raise self.malformed(
                    location.offset,
                    step.reference,
                    "page-tree dictionary cannot be an outline item",
                )
            title_raw = item.value(b"Title")
            if title_raw is None or not valid_text_string(title_raw):
                raise self.malformed(
                    location.offset, step.reference, "outline item lacks a valid text Title"
                )
            parent_raw = item.value(b"Parent")
            if parent_raw is None or exact_reference(parent_raw) != step.parent:
                raise self.malformed(
                    location.offset, step.reference, "outline item Parent link is invalid"
                )
            prev_raw = item.value(b"Prev")
            if prev_raw is not None:
                prev_ref = exact_reference(prev_raw)
                if prev_ref is None or prev_ref != step.previous:
                    raise self.malformed(
                        location.offset, step.reference, "outline item Prev link is invalid"
                    )
            a_raw = item.value(b"A")
            action_bytes: bytes | None = None
            if a_raw is not None:
                a_ref = exact_reference(a_raw)
                if a_ref is not None:
                    a_loc = index.metadata_location(a_ref)
                    a_head, _ = self.load_indexed_object(a_loc.offset, a_ref, slots, index)
                    if not isinstance(a_head.tail, EndObjectTail) or a_head.dictionary is None:
                        raise self.malformed(
                            a_loc.offset, a_ref, "outline action is not a dictionary object"
                        )
                    action_bytes = a_head.dictionary.raw
                else:
                    action_bytes = a_raw
            dest_raw = item.value(b"Dest")
            if dest_raw is not None and action_bytes is not None:
                raise self.malformed(
                    location.offset, step.reference, "outline item has both Dest and A"
                )
            if action_bytes is not None:
                dest_value = goto_destination(action_bytes)
                if dest_value is None:
                    raise self.problem(
                        location.offset,
                        step.reference,
                        ErrorKind.UNSUPPORTED_FORMAT,
                        "outline action must be a local GoTo without chained actions",
                    )
            else:
                dest_value = dest_raw
            if dest_value is not None:
                target_page = destination_page(dest_value)
                if target_page is None:
                    try:
                        dest_name = named_destinations.name_bytes(
                            dest_value, self.limits.max_allocation_bytes // 8
                        )
                    except Caj2pdfError as exc:
                        raise self.locate_limit(location.offset, step.reference, exc) from None
                    if dest_name is not None:
                        if loaded_dests is None:
                            loaded_dests = named_destinations.read_named_destinations(
                                self, slots, index, page_targets
                            )
                            loaded_dest_names = [entry.name for entry in loaded_dests]
                        pos = bisect_left(loaded_dest_names, dest_name)
                        if pos >= len(loaded_dests) or loaded_dests[pos].name != dest_name:
                            raise self.malformed(
                                location.offset,
                                step.reference,
                                "outline destination name is absent from Dests",
                            )
                        target_page = loaded_dests[pos].page
                    else:
                        raise self.problem(
                            location.offset,
                            step.reference,
                            ErrorKind.UNSUPPORTED_FORMAT,
                            "outline destination must be a direct page array",
                        )
                if (
                    target_page.number >= len(page_targets)
                    or page_targets[target_page.number] != target_page.generation
                ):
                    raise self.malformed(
                        location.offset,
                        step.reference,
                        "outline destination does not target a page",
                    )

            next_raw = item.value(b"Next")
            if next_raw is not None:
                next_ref = exact_reference(next_raw)
                if next_ref is None:
                    raise self.malformed(
                        location.offset, step.reference, "outline Next reference is invalid"
                    )
                _push(
                    _OutlineVisit(next_ref, step.parent, step.reference),
                    location.offset,
                    step.reference,
                )
            cf_raw = item.value(b"First")
            cl_raw = item.value(b"Last")
            cf_ref = None if cf_raw is None else exact_reference(cf_raw)
            cl_ref = None if cl_raw is None else exact_reference(cl_raw)
            _push(
                _OutlineFinish(
                    reference=step.reference,
                    missing_previous=step.previous if prev_raw is None else None,
                    expected_last=cl_ref,
                ),
                location.offset,
                step.reference,
            )
            if cf_raw is None and cl_raw is None:
                pass
            elif cf_ref is not None and cl_ref is not None:
                _push(
                    _OutlineVisit(cf_ref, step.reference, None),
                    location.offset,
                    step.reference,
                )
            else:
                raise self.malformed(
                    location.offset,
                    step.reference,
                    "outline child First and Last must be valid references",
                )

        rep_last = self.outline_last_repair(last, completed, last_visited, root_offset, root_ref)
        if rep_last is not None:
            self.repair_outline_links(root, root_ref, root_offset, None, rep_last, index)
        return True

    def outline_last_repair(
        self,
        expected: PdfRef | None,
        last_child: PdfRef,
        last_descendant: PdfRef,
        at: int,
        owner: PdfRef,
    ) -> PdfRef | None:
        if expected is None or expected == last_child:
            return None
        if expected == last_descendant:
            return last_child
        raise self.malformed(at, owner, "outline Last link disagrees with sibling chain")

    def repair_outline_links(
        self,
        dictionary: Dictionary,
        reference: PdfRef,
        at: int,
        previous: PdfRef | None,
        last: PdfRef | None,
        index: PdfIndex,
    ) -> None:
        appended = bytearray()
        if previous is not None:
            appended.extend(f"/Prev {previous.number} {previous.generation} R\n".encode("ascii"))
        if last is not None:
            appended.extend(f"/Last {last.number} {last.generation} R\n".encode("ascii"))
        self.push_repair_body(
            dictionary,
            reference,
            at,
            lambda _pos, entry: last is None or entry.name != b"Last",
            bytes(appended),
            index,
        )

    def check_dictionary_duplicates(
        self,
        dictionary: Dictionary,
        reference: PdfRef,
        at: int,
        kind: bytes,
        index: PdfIndex,
    ) -> None:
        order_bytes = len(dictionary.entries) * _USIZE_BYTES
        try:
            self.limits.check_allocation(order_bytes)
        except Caj2pdfError as exc:
            raise self.locate_limit(at, reference, exc) from None
        order = sorted(
            range(len(dictionary.entries)), key=lambda idx: dictionary.entries[idx].name
        )
        duplicate_media_box = False
        for pos in range(len(order) - 1):
            left = dictionary.entries[order[pos]]
            right = dictionary.entries[order[pos + 1]]
            if left.name == right.name:
                left_box = media_box(left.value(dictionary.raw))
                if (
                    kind == b"Pages"
                    and left.name == b"MediaBox"
                    and left_box is not None
                    and left_box == media_box(right.value(dictionary.raw))
                    and sum(1 for _ in dictionary.entries_named(b"MediaBox")) == 2
                ):
                    duplicate_media_box = True
                    continue
                raise ambiguous_repair(
                    self.problem(
                        at,
                        reference,
                        ErrorKind.MALFORMED,
                        "duplicate PDF dictionary keys have conflicting or unsupported values",
                    )
                )
        if duplicate_media_box:
            first_mb = next(
                (i for i, e in enumerate(dictionary.entries) if e.name == b"MediaBox"),
                None,
            )
            self.push_repair_body(
                dictionary,
                reference,
                at,
                lambda pos, entry: entry.name != b"MediaBox" or pos == first_mb,
                b"",
                index,
            )

    def repair_page_parent(
        self,
        dictionary: Dictionary,
        reference: PdfRef,
        parent: PdfRef,
        at: int,
        index: PdfIndex,
    ) -> None:
        replacement = f"/Parent {parent.number} {parent.generation} R\n".encode("ascii")
        self.push_repair_body(
            dictionary,
            reference,
            at,
            lambda _pos, entry: entry.name != b"Parent",
            replacement,
            index,
        )

    def push_repair_body(
        self,
        dictionary: Dictionary,
        reference: PdfRef,
        at: int,
        keep: Callable[[int, DictEntry], bool],
        appended: bytes,
        index: PdfIndex,
    ) -> None:
        kept_pairs = [
            entry.raw_pair(dictionary.raw)
            for pos, entry in enumerate(dictionary.entries)
            if keep(pos, entry)
        ]
        needed = 5 + len(appended) + sum(len(pair) + 1 for pair in kept_pairs)
        existing = next(
            (i for i, obj in enumerate(index.repair_objects) if obj.reference == reference),
            None,
        )
        replaced = 0 if existing is None else len(index.repair_objects[existing].body)
        next_retained = max(0, index.retained_repair_bytes - replaced) + needed
        cap = self.limits.max_allocation_bytes // 2
        if next_retained > cap:
            raise self.locate_limit(
                at, reference, limit("PDF repair object bytes", cap, next_retained)
            )
        body = bytearray(b"<<\n")
        for pair in kept_pairs:
            body.extend(pair)
            body.append(10)
        body.extend(appended)
        body.extend(b">>")
        repair = RepairObject(reference=reference, body=bytes(body))
        if existing is not None:
            index.repair_objects[existing] = repair
        else:
            index.push_repair_entry(
                repair, cap, lambda exc: self.locate_limit(at, reference, exc)
            )
        index.retained_repair_bytes = next_retained

    def validate_live_object_spans(
        self,
        index: PdfIndex,
        slots: list[XrefSlot | None],
        *,
        check_gaps: bool,
    ) -> None:
        object_count = sum(1 for entry in index.object_locations if entry is not None)
        needed = object_count * _SPAN_ENTRY_BYTES
        if needed > U64_MAX:
            raise invalid("PDF object span index size overflows")
        try:
            self.limits.check_allocation(needed)
        except Caj2pdfError as exc:
            raise self.locate_limit(index.xref_offset, None, exc) from None
        locations = [
            (number, entry[1])
            for number, entry in enumerate(index.object_locations)
            if entry is not None
        ]
        locations.sort(key=lambda pair: pair[1].offset)
        previous_end = 0
        for number, location in locations:
            if location.offset < previous_end:
                raise self.malformed(location.offset, None, "PDF objects overlap")
            if check_gaps and previous_end != 0:
                self.validate_gap(previous_end, location.offset, number, slots, index)
            previous_end = location.offset + location.length
        if check_gaps and previous_end < index.xref_offset:
            self.validate_gap(previous_end, index.xref_offset, None, slots, index)

    def validate_gap(
        self,
        start: int,
        end: int,
        next_live: int | None,
        slots: list[XrefSlot | None],
        index: PdfIndex,
    ) -> None:
        cursor = start
        while cursor < end:
            ch = self.byte(cursor)
            if ch is not None and ch in _PDF_WS:
                cursor += 1
            elif ch == 37:  # b'%'
                while cursor < end:
                    c2 = self.byte(cursor)
                    cursor += 1
                    if c2 in (13, 10):
                        break
            else:
                length = end - start
                if length <= MAX_LIVE_PREFIX_GAP_BYTES:
                    original = self.read_bytes(start, length)
                    orphan = False
                    if length <= MAX_ORPHAN_GAP_BYTES:
                        orphan_num = parse_orphan_gap(original)
                        if orphan_num is not None:
                            orphan_slot = (
                                slots[orphan_num] if orphan_num < len(slots) else None
                            )
                            orphan = (
                                orphan_slot is not None
                                and isinstance(orphan_slot.kind, FreeSlot)
                            ) or next_live == orphan_num
                    if orphan or self.matches_live_object_prefix(original, slots, index):
                        retained = index.retained_gap_bytes + length
                        if retained > U64_MAX:
                            raise self.malformed(
                                start, None, "orphan gap repair size overflows"
                            )
                        cap = min(MAX_ORPHAN_GAP_TOTAL, self.limits.max_allocation_bytes // 8)
                        if retained > cap:
                            raise self.locate_limit(
                                start,
                                None,
                                limit("PDF orphan gap repair bytes", cap, retained),
                            )
                        try:
                            index._gap_cap.push(
                                index.gap_patches,
                                GapPatch(offset=start, original=original),
                                cap,
                                "PDF orphan gap repair index",
                            )
                        except Caj2pdfError as exc:
                            raise self.locate_limit(start, None, exc) from None
                        index.retained_gap_bytes = retained
                        return
                raise self.malformed(cursor, None, "unindexed bytes between PDF objects")

    def matches_live_object_prefix(
        self,
        raw: bytes,
        slots: list[XrefSlot | None],
        index: PdfIndex,
    ) -> bool:
        start = 0
        end = len(raw)
        while start < end and is_space(raw[start]):
            start += 1
        while end > start and is_space(raw[end - 1]):
            end -= 1
        prefix = raw[start:end]
        syntax = Syntax(prefix)
        try:
            number = syntax.unsigned()
            gen = syntax.unsigned()
        except ParseError:
            return False
        if number == 0 or number > MAX_PDF_OBJECTS or gen != 0:
            return False
        loc_entry = (
            index.object_locations[number] if number < len(index.object_locations) else None
        )
        if loc_entry is None or loc_entry[0] != 0:
            return False
        location = loc_entry[1]
        if len(prefix) >= location.length:
            return False
        head, _ = self.load_object(location.offset, PdfRef(number, 0), slots)
        if not isinstance(head.tail, EndObjectTail):
            return False
        supported = head.dictionary is not None or (
            head.scalar is not None
            and exact_unsigned(head.bytes[head.scalar[0] : head.scalar[1]]) is not None
        )
        return (
            supported
            and len(prefix) < head.tail.end
            and self.read_bytes(location.offset, len(prefix)) == prefix
        )


def parse_xref_entry(line: bytes) -> XrefSlot | None:
    """Parse one 20-byte fixed-width classic xref entry (`mod.rs:2703-2721`)."""
    if len(line) != 20 or line[10] != 32 or line[16] != 32:
        return None
    if not all(48 <= b <= 57 for b in line[:10]) or not all(48 <= b <= 57 for b in line[11:16]):
        return None
    if (line[18], line[19]) not in ((32, 13), (32, 10), (13, 10)):
        return None
    offset = int(line[:10].decode("ascii"), 10)
    generation = int(line[11:16].decode("ascii"), 10)
    if generation > U16_MAX:
        return None
    state = line[17]
    if state == 110:  # b'n'
        return XrefSlot(generation=generation, kind=InUseSlot(offset))
    if state == 102:  # b'f'
        return XrefSlot(generation=generation, kind=_FREE_SLOT)
    return None


def parse_orphan_gap(data: bytes) -> int | None:
    """Recognize a short interrupted orphan object stub (`mod.rs:2733-2773`)."""
    value = data.lstrip(_ASCII_WS_BYTES)
    digits = 0
    while digits < len(value) and 48 <= value[digits] <= 57:
        digits += 1
    if digits == 0 or digits > 10 or digits >= len(value) or value[digits] not in _ASCII_WS_SET:
        return None
    number = int(value[:digits].decode("ascii"), 10)
    if number == 0 or number > MAX_PDF_OBJECTS:
        return None
    value = value[digits:].lstrip(_ASCII_WS_BYTES)
    if not value.startswith(b"0") or (len(value) > 1 and value[1] not in _ASCII_WS_SET):
        return None
    value = value[1:].lstrip(_ASCII_WS_BYTES)
    if not value:
        return number
    if not value.startswith(b"obj") or (len(value) > 3 and value[3] not in _ASCII_WS_SET):
        return None
    value = value[3:].strip(_ASCII_WS_BYTES)
    if not value or value == b"<":
        return number
    scalar_digits = 0
    while scalar_digits < len(value) and 48 <= value[scalar_digits] <= 57:
        scalar_digits += 1
    if scalar_digits == 0:
        return None
    rest = value[scalar_digits:].strip(_ASCII_WS_BYTES)
    return number if (not rest or rest == b"e") else None


def xref_up_parameters(value: bytes, row_width: int) -> bool:
    """Admit only the byte-per-component, 1-color PNG Up xref profile (`mod.rs:2778-2801`)."""
    syntax = Syntax(value)
    try:
        entries = syntax.dictionary(1)
    except ParseError:
        return False
    if len(entries) > 4 or not syntax.at_end():
        return False
    params = [1, 1, 8, 1]
    slot_map = {
        b"Predictor": 0,
        b"Colors": 1,
        b"BitsPerComponent": 2,
        b"Columns": 3,
    }
    for entry in entries:
        slot = slot_map.get(entry.name)
        if slot is None:
            return False
        number = exact_unsigned(entry.value(value))
        if number is None:
            return False
        params[slot] = number
    return params == [12, 1, 8, row_width]


def inflate_pdf_stream(
    encoded: bytes,
    expected: int,
    *,
    exact: bool,
    chunk_bytes: int,
    cancellation: Cancellation,
) -> bytes:
    """Inflate a zlib-framed PDF metadata stream with strict upper bound (`mod.rs:2814-2880`)."""
    resource = "PDF xref decoded bytes" if exact else "PDF object stream decoded bytes"
    bad_reason = (
        "xref stream Flate data is invalid" if exact else "object stream Flate data is invalid"
    )

    def _too_long() -> Caj2pdfError:
        return limit(resource, expected, _sat_add_u64(expected, 1))

    if expected >= U64_MAX:
        raise _too_long()
    inflater = zlib.decompressobj(wbits=15)
    out_parts: list[bytes] = []
    in_pos = 0
    enc_len = len(encoded)
    total_out = 0
    pending = b""
    step = max(1, chunk_bytes)
    while True:
        if cancellation.is_cancelled():
            raise cancelled()
        if pending:
            src = pending
            fed = False
        else:
            src = encoded[in_pos : in_pos + step]
            in_pos += len(src)
            fed = len(src) > 0
        out_cap = min(step, expected + 1 - total_out)
        try:
            chunk = inflater.decompress(src, out_cap)
        except zlib.error:
            raise invalid(bad_reason) from None
        if chunk:
            total_out += len(chunk)
            if total_out > expected:
                raise _too_long()
            out_parts.append(chunk)
        pending = inflater.unconsumed_tail
        if inflater.eof:
            consumed_all = in_pos == enc_len and not pending and not inflater.unused_data
            if not consumed_all or (exact and total_out != expected):
                raise invalid(bad_reason)
            return b"".join(out_parts)
        if not chunk and not pending and not fed:
            raise invalid(bad_reason)


def located_problem(
    range: PdfRange,
    relative: int,
    obj: PdfRef | None,
    kind: ErrorKind,
    reason: str,
) -> Caj2pdfError:
    """Build a PDF error located at `relative` inside `range` (`mod.rs:2883-2896`)."""
    target = None if obj is None else (obj.number, obj.generation)
    return pdf_error(kind, _sat_add_u64(range.offset, relative), target, reason)


def first_head_read(
    range: PdfRange,
    at: int,
    expected: PdfRef | None,
    maximum: int,
) -> int:
    if maximum == 0:
        raise located_problem(
            range, at, expected, ErrorKind.MALFORMED, "indirect object is truncated"
        )
    return min(512, maximum)


def check_live_object_end(
    range: PdfRange,
    offset: int,
    reference: PdfRef,
    location: ObjectLocation,
    logical_end: int,
) -> None:
    end = location.offset + location.length
    if end > U64_MAX or end > logical_end:
        raise located_problem(
            range,
            offset,
            reference,
            ErrorKind.MALFORMED,
            "live PDF object extends past logical EOF",
        )


def reject_duplicate_names(
    dictionary: Dictionary,
    range: PdfRange,
    at: int,
    obj: PdfRef | None,
    limits: Limits,
) -> None:
    duplicate_name_repair(dictionary, range, at, obj, limits, repair_page_box=False)


def duplicate_name_repair(
    dictionary: Dictionary,
    pdf_span: PdfRange,
    at: int,
    obj: PdfRef | None,
    limits: Limits,
    *,
    repair_page_box: bool,
) -> tuple[int, int] | None:
    """Reject duplicate dictionary keys, optionally repairing one identical page `/MediaBox`."""
    needed = len(dictionary.entries) * _USIZE_BYTES
    try:
        limits.check_allocation(needed)
    except Caj2pdfError as exc:
        located = exc.with_offset(_sat_add_u64(pdf_span.offset, at))
        raise (
            located.in_pdf(None) if obj is None else located.in_pdf(obj.number, obj.generation)
        ) from None
    keys = sorted(range(len(dictionary.entries)), key=lambda idx: dictionary.entries[idx].name)
    type_raw = dictionary.value(b"Type") if repair_page_box else None
    page_tree = type_raw is not None and exact_name(type_raw) in (b"Page", b"Pages")
    redundant: tuple[int, int] | None = None
    for pos in range(len(keys) - 1):
        i0 = keys[pos]
        i1 = keys[pos + 1]
        left = dictionary.entries[i0]
        right = dictionary.entries[i1]
        if left.name != right.name:
            continue
        left_box = media_box(left.value(dictionary.raw))
        if (
            page_tree
            and left.name == b"MediaBox"
            and sum(1 for _ in dictionary.entries_named(b"MediaBox")) == 2
            and left_box is not None
            and left_box == media_box(right.value(dictionary.raw))
        ):
            second = dictionary.entries[max(i0, i1)]
            redundant = (second.pair_start, second.pair_end)
            continue
        raise ambiguous_repair(
            located_problem(
                pdf_span,
                at,
                obj,
                ErrorKind.MALFORMED,
                "duplicate PDF dictionary keys have undefined value",
            )
        )
    return redundant


__all__ = [
    "CompressedSlot",
    "FreeSlot",
    "GapPatch",
    "InUseSlot",
    "ObjectLocation",
    "PdfIndex",
    "Reader",
    "RepairObject",
    "TrailerDict",
    "XrefKind",
    "XrefRecord",
    "XrefSlot",
    "check_live_object_end",
    "duplicate_name_repair",
    "first_head_read",
    "inflate_pdf_stream",
    "located_problem",
    "parse_orphan_gap",
    "parse_xref_entry",
    "reject_duplicate_names",
    "xref_up_parameters",
]
