"""Bounded index of contiguous embedded JBIG2 segments.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/jbig2/directory.rs` (MIT licence).
"""

from __future__ import annotations

from dataclasses import dataclass

from ..error import U64_MAX, Caj2pdfError, Jbig2Context, cancelled, invalid, limit
from ..iosrc import NEVER_CANCEL, Cancellation, RangedSource
from ..limits import Limits
from .framing import SegmentHeader, SegmentSpan, read_header_prefix, validate_enclosing_span

_SEGMENT_HEADER_BYTES = 88
"""64-bit Rust `size_of::<SegmentHeader>()`."""

_INDEX_ENTRY_BYTES = 16
"""64-bit Rust `size_of::<IndexEntry>()`."""

_INTERMEDIATE_TYPES: frozenset[int] = frozenset({4, 20, 36, 40})


@dataclass(frozen=True)
class SegmentDirectory:
    """Validated segment headers in physical source order (`directory.rs:12-15`)."""

    span: SegmentSpan
    segments: tuple[SegmentHeader, ...]


@dataclass
class _IndexEntry:
    number: int
    position: int
    non_extension_uses: int = 0
    expired: bool = False


def _at(header: SegmentHeader, error: Caj2pdfError) -> Caj2pdfError:
    return error.or_at(header.header_offset(), Jbig2Context(segment=header.number))


def _malformed(header: SegmentHeader, reason: str) -> Caj2pdfError:
    return _at(header, invalid(reason))


def _unassigned(offset: int, error: Caj2pdfError) -> Caj2pdfError:
    return error.or_at(offset, Jbig2Context(segment=None))


def _check_cancelled(cancellation: Cancellation, offset: int) -> None:
    if cancellation.is_cancelled():
        raise _unassigned(offset, cancelled())


def _checked_total(current: int, additional: int, offset: int) -> int:
    total = current + additional
    if total > U64_MAX:
        raise _unassigned(offset, invalid("metadata total overflows"))
    return total


def _allowed_target(source_type: int, target_type: int) -> bool:
    if source_type in (0, 4, 6, 7):
        return target_type in (0, 53)
    if source_type in (20, 22, 23):
        return target_type == 16
    if source_type in (40, 42, 43):
        return target_type in _INTERMEDIATE_TYPES
    return source_type == 62


def _validate_graph(
    segments: list[SegmentHeader],
    metadata_bytes: int,
    limits: Limits,
    cancellation: Cancellation,
) -> None:
    index: list[_IndexEntry] = []
    for position, segment in enumerate(segments):
        _check_cancelled(cancellation, segment.header_offset())
        index.append(_IndexEntry(number=segment.number, position=position))
    index.sort(key=lambda entry: entry.number)

    for i in range(len(index) - 1):
        a, b = index[i], index[i + 1]
        later = segments[max(a.position, b.position)]
        _check_cancelled(cancellation, later.header_offset())
        if a.number == b.number:
            raise _malformed(later, "duplicate segment number")

    by_number = {entry.number: entry for entry in index}

    for entry in index:
        source = segments[entry.position]
        _check_cancelled(cancellation, source.header_offset())
        if len(source.referred_to) > 1:
            scratch_bytes = len(source.referred_to) * 4
            if scratch_bytes > U64_MAX:
                raise _malformed(source, "scratch size overflows")
            attempted = _checked_total(metadata_bytes, scratch_bytes, source.header_offset())
            if attempted > limits.max_allocation_bytes:
                raise _at(
                    source,
                    limit("JBIG2 directory metadata bytes", limits.max_allocation_bytes, attempted),
                )
            sorted_refs = sorted(source.referred_to)
            for j in range(len(sorted_refs) - 1):
                _check_cancelled(cancellation, source.header_offset())
                if sorted_refs[j] == sorted_refs[j + 1]:
                    raise _malformed(source, "duplicate reference to a segment")

        tables = 0
        for ref_pos, reference in enumerate(source.referred_to):
            _check_cancelled(cancellation, source.header_offset())
            target_entry = by_number.get(reference)
            if target_entry is None:
                raise _malformed(source, "reference to a missing segment")
            target = segments[target_entry.position]
            if target.page_association != 0 and target.page_association != source.page_association:
                raise _malformed(source, "reference to a segment on a disallowed page")
            if not _allowed_target(source.segment_type, target.segment_type):
                raise _malformed(source, "reference to a segment of a disallowed type")
            if target.segment_type == 53:
                tables += 1
                if tables > 255:
                    raise _malformed(source, "table count overflows")
                table_limit = 4 if source.segment_type == 0 else 8
                if tables > table_limit:
                    raise _at(source, limit("JBIG2 table references", table_limit, tables))
            if target.segment_type in _INTERMEDIATE_TYPES and source.segment_type != 62:
                if target_entry.non_extension_uses != 0:
                    raise _malformed(
                        source, "intermediate segment has multiple non-extension users"
                    )
                target_entry.non_extension_uses = 1
            if not target.retain_current() or target_entry.expired:
                raise _malformed(source, "segment was referenced after non-retention")
            if source.retain_reference(ref_pos) is False:
                target_entry.expired = True


def read_embedded_directory(
    source: RangedSource,
    span: SegmentSpan,
    limits: Limits | None = None,
    cancellation: Cancellation = NEVER_CANCEL,
) -> SegmentDirectory:
    """Index one contiguous embedded JBIG2 segment span (`directory.rs:209-262`)."""
    resolved_limits = Limits() if limits is None else limits
    end = validate_enclosing_span(source, span, resolved_limits)
    entry_bytes = _SEGMENT_HEADER_BYTES + _INDEX_ENTRY_BYTES

    def check_meta(attempted: int, offset: int) -> None:
        if attempted > resolved_limits.max_allocation_bytes:
            raise _unassigned(
                offset,
                limit(
                    "JBIG2 directory metadata bytes",
                    resolved_limits.max_allocation_bytes,
                    attempted,
                ),
            )

    segments: list[SegmentHeader] = []
    next_offset = span.offset
    metadata_used = 0
    while next_offset < end:
        _check_cancelled(cancellation, next_offset)
        entry_total = _checked_total(metadata_used, entry_bytes, next_offset)
        check_meta(entry_total, next_offset)
        header, after = read_header_prefix(source, next_offset, end, resolved_limits, cancellation)
        header_meta = header.metadata_bytes()
        if header_meta is None:
            raise _malformed(header, "metadata size overflows")
        metadata_used = _checked_total(entry_total, header_meta, next_offset)
        check_meta(metadata_used, next_offset)
        segments.append(header)
        next_offset = after
        _check_cancelled(cancellation, next_offset)

    _validate_graph(segments, metadata_used, resolved_limits, cancellation)
    _check_cancelled(cancellation, end)
    return SegmentDirectory(span=span, segments=tuple(segments))
