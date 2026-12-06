"""Bounded T.88 JBIG2 segment header framing and shared site-location helpers.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/jbig2/mod.rs` (MIT licence).
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

from ..error import (
    U32_MAX,
    U64_MAX,
    Caj2pdfError,
    Jbig2Context,
    UnsupportedFormatError,
    cancelled,
    invalid,
    limit,
    malformed,
    truncated,
)
from ..iosrc import NEVER_CANCEL, Cancellation, RangedSource
from ..limits import Limits
from .cursor import FieldCursor, FieldFault

_ALLOWED_SEGMENT_TYPES: frozenset[int] = frozenset(
    {
        0,
        4,
        6,
        7,
        16,
        20,
        22,
        23,
        36,
        38,
        39,
        40,
        42,
        43,
        48,
        49,
        50,
        51,
        52,
        53,
        62,
    }
)
_ZERO_REF_TYPES: frozenset[int] = frozenset({16, 36, 38, 39, 48, 49, 50, 51, 52, 53})
_ONE_REF_TYPES: frozenset[int] = frozenset({20, 22, 23, 40})
_AT_MOST_ONE_REF_TYPES: frozenset[int] = frozenset({42, 43})
_NONZERO_PAGE_TYPES: frozenset[int] = frozenset(
    {4, 6, 7, 20, 22, 23, 36, 38, 39, 40, 42, 43, 48, 49, 50}
)


def _unlocated_unsupported(reason: str) -> UnsupportedFormatError:
    return UnsupportedFormatError(reason=reason)


@dataclass(frozen=True)
class SegmentSpan:
    """Exact byte range in the supplied `RangedSource` (`mod.rs:32-35`)."""

    offset: int
    length: int


@dataclass(frozen=True)
class SymbolDescriptor:
    """Packed symbol bitmap dimensions and offset inside a store (`dictionary.rs`)."""

    width: int
    height: int
    row_stride: int
    relative_store_offset: int
    stored_bytes: int


@dataclass(frozen=True)
class SegmentHeader:
    """Validated metadata for one JBIG2 segment (`mod.rs:39-75`)."""

    number: int
    segment_type: int
    deferred_non_retain: bool
    page_association: int
    referred_to: tuple[int, ...]
    data: SegmentSpan
    header_length: int
    _retention: bytes

    def retain_current(self) -> bool:
        return self._retained_bit(0)

    def retain_reference(self, index: int) -> bool | None:
        if index < 0 or index >= len(self.referred_to):
            return None
        return self._retained_bit(index + 1)

    def _retained_bit(self, bit: int) -> bool:
        return ((self._retention[bit // 8] >> (bit % 8)) & 1) != 0

    def metadata_bytes(self) -> int | None:
        total = len(self.referred_to) * 4 + len(self._retention)
        return None if total > U64_MAX else total

    def header_offset(self) -> int:
        return self.data.offset - self.header_length


@dataclass(frozen=True)
class Site:
    """Where in a segment a pre-decode check failed (`mod.rs:176-213`)."""

    segment: int
    offset: int

    def context(self) -> Jbig2Context:
        return Jbig2Context(segment=self.segment)

    def locate(self, error: Caj2pdfError) -> Caj2pdfError:
        return error.or_at(self.offset, self.context())

    def malformed(self, reason: str) -> Caj2pdfError:
        return self.locate(invalid(reason))

    def unsupported(self, reason: str) -> Caj2pdfError:
        return self.locate(_unlocated_unsupported(reason))

    def limit(self, resource: str, maximum: int, attempted: int) -> Caj2pdfError:
        return self.locate(limit(resource, maximum, attempted))

    def cap(self, resource: str, maximum: int, attempted: int) -> None:
        if attempted > maximum:
            raise self.limit(resource, maximum, attempted)


class _HeaderCursor:
    __slots__ = ("fields", "segment")

    def __init__(self, start: int, end: int, request_bytes: int) -> None:
        self.fields = FieldCursor(start, end, request_bytes)
        self.segment: int | None = None

    def locate(self, error: Caj2pdfError) -> Caj2pdfError:
        return error.or_at(self.fields.at, Jbig2Context(segment=self.segment))

    def malformed(self, reason: str) -> Caj2pdfError:
        return self.locate(malformed(self.fields.at, reason))

    def unsupported(self, reason: str) -> Caj2pdfError:
        return self.locate(_unlocated_unsupported(reason))

    def check_cancelled(self, cancellation: Cancellation) -> None:
        if cancellation.is_cancelled():
            raise self.locate(cancelled())

    def fault(self, fault: FieldFault, field: str) -> Caj2pdfError:
        if fault.kind == "overflow":
            return self.malformed("header end overflows")
        if fault.kind == "past_end":
            return self.locate(
                truncated(self.fields.end, fault.expected, fault.available).with_reason(
                    "segment header"
                )
            )
        return self.locate(fault.to_error(self.fields.at, field))

    def check_future_header(self, additional: int) -> None:
        try:
            self.fields.check_room(additional)
        except FieldFault as fault:
            raise self.fault(fault, "segment header") from None

    def read(
        self,
        source: RangedSource,
        count: int,
        field: str,
        cancellation: Cancellation,
    ) -> bytes:
        try:
            return self.fields.read_exact(source, cancellation, count)
        except FieldFault as fault:
            raise self.fault(fault, field) from None


def _valid_reference_count(kind: int, count: int) -> bool:
    if kind in _ZERO_REF_TYPES:
        return count == 0
    if kind in _ONE_REF_TYPES:
        return count == 1
    if kind in _AT_MOST_ONE_REF_TYPES:
        return count <= 1
    return True


def _valid_page_association(kind: int, page: int) -> bool:
    if kind in _NONZERO_PAGE_TYPES:
        return page != 0
    if kind == 51:
        return page == 0
    return True


def validate_enclosing_span(source: RangedSource, span: SegmentSpan, limits: Limits) -> int:
    """Validate `span` against `limits` and `source.size()`, returning `end` (`mod.rs:258-275`)."""
    safe_offset = max(0, span.offset)
    cursor = _HeaderCursor(safe_offset, safe_offset, limits.io_chunk_bytes)
    if span.offset < 0 or span.length < 0:
        raise cursor.malformed("segment span end overflows 64 bits")
    try:
        limits.check_input_size(span.length)
    except Caj2pdfError as error:
        raise cursor.locate(error) from None
    end = span.offset + span.length
    if end > U64_MAX:
        raise cursor.malformed("segment span end overflows 64 bits")
    if end > source.size():
        raise cursor.malformed("segment span extends beyond source size")
    return end


def read_header_prefix(
    source: RangedSource,
    start: int,
    end: int,
    limits: Limits,
    cancellation: Cancellation,
) -> tuple[SegmentHeader, int]:
    """Read one JBIG2 segment header from `start..end`, returning `(header, data_end)`."""
    cursor = _HeaderCursor(start, end, limits.io_chunk_bytes)
    cursor.check_cancelled(cancellation)

    (number,) = struct.unpack(">I", cursor.read(source, 4, "segment number", cancellation))
    cursor.segment = number
    flags = cursor.read(source, 1, "segment flags", cancellation)[0]
    segment_type = flags & 0x3F
    if segment_type not in _ALLOWED_SEGMENT_TYPES:
        raise cursor.unsupported("reserved segment type")

    first = cursor.read(source, 1, "reference count and retention", cancellation)[0]
    count_tag = first >> 5
    short_retention: int | None
    if count_tag <= 4:
        reference_count = count_tag
        retention_bytes = 1
        short_retention = first & 0x1F
    elif count_tag == 7:
        tail = cursor.read(source, 3, "long reference count", cancellation)
        raw_count = (first << 24) | (tail[0] << 16) | (tail[1] << 8) | tail[2]
        reference_count = raw_count & 0x1FFF_FFFF
        if reference_count <= 4:
            raise cursor.malformed("noncanonical long reference count")
        retention_bytes = (reference_count + 1 + 7) // 8
        short_retention = None
    else:
        raise cursor.unsupported("reserved reference-count form")

    if not _valid_reference_count(segment_type, reference_count):
        raise cursor.malformed("reference count for segment type")

    if number <= 256:
        reference_width = 1
    elif number <= 65_536:
        reference_width = 2
    else:
        reference_width = 4
    association_width = 1 if (flags & 0x40) == 0 else 4

    reference_bytes = reference_count * reference_width
    if reference_bytes > U64_MAX:
        raise cursor.malformed("reference size overflows")
    remaining_header = (
        retention_bytes - (1 if short_retention is not None else 0)
        + reference_bytes
        + association_width
        + 4
    )
    if remaining_header > U64_MAX:
        raise cursor.malformed("header size overflows")
    cursor.check_future_header(remaining_header)

    allocation_bytes = reference_count * 4 + retention_bytes
    if allocation_bytes > U64_MAX:
        raise cursor.malformed("allocation size overflows")
    if allocation_bytes > limits.max_allocation_bytes:
        raise cursor.locate(
            limit("JBIG2 header metadata bytes", limits.max_allocation_bytes, allocation_bytes)
        )

    if short_retention is not None:
        used_mask = (1 << (reference_count + 1)) - 1
        if (short_retention & (~used_mask & 0xFF)) != 0:
            raise cursor.malformed("unused short retention bits")
        retention = bytes([short_retention])
    else:
        retention = cursor.read(source, retention_bytes, "long retention flags", cancellation)
        used_bits = (reference_count + 1) % 8
        if used_bits != 0 and (retention[-1] & (~((1 << used_bits) - 1) & 0xFF)) != 0:
            raise cursor.malformed("unused long retention bits")

    referred: list[int] = []
    for _ in range(reference_count):
        raw_ref = cursor.read(source, reference_width, "reference number", cancellation)
        if reference_width == 1:
            reference = raw_ref[0]
        elif reference_width == 2:
            reference = (raw_ref[0] << 8) | raw_ref[1]
        else:
            (reference,) = struct.unpack(">I", raw_ref)
        if reference >= number:
            raise cursor.malformed("reference is not lower than segment number")
        referred.append(reference)

    raw_page = cursor.read(source, association_width, "page association", cancellation)
    if association_width == 1:
        page_association = raw_page[0]
    else:
        (page_association,) = struct.unpack(">I", raw_page)
    if not _valid_page_association(segment_type, page_association):
        raise cursor.malformed("page association for segment type")

    (data_length,) = struct.unpack(
        ">I", cursor.read(source, 4, "segment data length", cancellation)
    )
    if data_length == U32_MAX:
        raise cursor.unsupported("unknown segment data length")

    data_end = cursor.fields.at + data_length
    if data_end > U64_MAX:
        raise cursor.malformed("data end overflows")
    if data_end > cursor.fields.end:
        raise cursor.locate(
            truncated(
                cursor.fields.at,
                data_length,
                cursor.fields.end - cursor.fields.at,
            ).with_reason("segment data")
        )
    cursor.check_cancelled(cancellation)
    header = SegmentHeader(
        number=number,
        segment_type=segment_type,
        deferred_non_retain=(flags & 0x80) != 0,
        page_association=page_association,
        referred_to=tuple(referred),
        data=SegmentSpan(offset=cursor.fields.at, length=data_length),
        header_length=cursor.fields.at - cursor.fields.start,
        _retention=retention,
    )
    return header, data_end


def read_segment_header(
    source: RangedSource,
    span: SegmentSpan,
    limits: Limits | None = None,
    cancellation: Cancellation = NEVER_CANCEL,
) -> SegmentHeader:
    """Read the header of one exact contiguous header-plus-data span (`mod.rs:435-450`)."""
    resolved_limits = Limits() if limits is None else limits
    end = validate_enclosing_span(source, span, resolved_limits)
    header, next_offset = read_header_prefix(
        source, span.offset, end, resolved_limits, cancellation
    )
    if next_offset != end:
        raise malformed(header.data.offset, "bytes follow declared segment data").within(
            Jbig2Context(segment=header.number)
        )
    return header
