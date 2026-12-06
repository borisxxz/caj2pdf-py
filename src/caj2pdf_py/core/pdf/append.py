"""Bounded pass-through and append-only outline updates for inspected PDFs.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/pdf/append.rs` (MIT licence).

Never reserializes page contents. A clean PDF is copied byte-for-byte; any
validated repairs or appended bookmarks are written as an incremental revision
with a sparse classic xref table and an FNV-128 updated second `/ID`.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from ..bookmarks import Bookmark
from ..error import U32_MAX, U64_MAX, invalid, limit
from ..iosrc import (
    NEVER_CANCEL,
    ByteCounter,
    ByteSink,
    Cancellation,
    CountingSource,
    RangedSource,
    read_exact_at,
)
from ..limits import Limits
from .input import GapPatch, PdfIndex
from .outline import MAX_OUTLINE_DEPTH, OPEN_ITEM_REF_BYTES, BookmarkView, OutlineBuilder
from .types import MAX_PDF_OBJECTS, PdfRange, PdfRef
from .writer import _Output
from .xref import Trailer, write_xref

_FNV128_BASIS = 0x6C62272E07BB014262B821756295C58D
_FNV128_PRIME = 0x0000000001000000000000000000013B
_U128_MASK = (1 << 128) - 1

_OVERREAD = "PDF source reported more bytes than requested"
_XREF_ENTRY_BYTES = 16


@dataclass(frozen=True, slots=True)
class PdfCopySummary:
    """Counters produced by `copy_pdf`, `copy_pdf_range`, and `PdfOutlineAppender.finish`."""

    input_bytes_read: int
    output_bytes_written: int
    pages_converted: int
    bookmarks_written: int = 0


def copy_pdf(
    source: RangedSource,
    sink: ByteSink,
    limits: Limits | None = None,
    cancellation: Cancellation = NEVER_CANCEL,
) -> PdfCopySummary:
    """Copy a complete PDF after bounded structural inspection (`append.rs:42-58`)."""
    return copy_pdf_range(
        source,
        sink,
        PdfRange(offset=0, length=source.size()),
        limits=limits,
        cancellation=cancellation,
    )


def copy_pdf_range(
    source: RangedSource,
    sink: ByteSink,
    range: PdfRange,
    limits: Limits | None = None,
    cancellation: Cancellation = NEVER_CANCEL,
) -> PdfCopySummary:
    """Copy a PDF held in a bounded region of a random-access input (`append.rs:61-76`)."""
    resolved = Limits() if limits is None else limits
    counter = ByteCounter(0)
    counted = CountingSource(source, counter).rejecting_overread(_OVERREAD)
    index = PdfIndex.open(counted, range, resolved, cancellation)
    summary = PdfOutlineAppender.begin(
        counted, sink, index, resolved, cancellation
    ).finish()
    return PdfCopySummary(
        input_bytes_read=counter.value,
        output_bytes_written=summary.output_bytes_written,
        pages_converted=summary.pages_converted,
        bookmarks_written=summary.bookmarks_written,
    )


def _check_append_range(index: PdfIndex, limits: Limits, source_size: int) -> None:
    limits.validate()
    span = index.range
    if span.length > limits.max_input_bytes:
        raise (
            limit("input bytes", limits.max_input_bytes, span.length)
            .with_offset(span.offset)
            .in_pdf(index.catalog.number, index.catalog.generation)
        )
    range_end = span.end()
    if range_end is None:
        raise invalid("PDF source range end overflows")
    if range_end > source_size or index.logical_end > span.length:
        raise invalid("PDF index range exceeds source")
    if index.logical_end > limits.max_output_bytes:
        raise (
            limit("output bytes", limits.max_output_bytes, index.logical_end)
            .with_offset(min(span.offset + index.xref_offset, U64_MAX))
            .in_pdf(index.catalog.number, index.catalog.generation)
        )


class PdfOutlineAppender:
    """Append bookmarks and validated repairs to an inspected PDF (`append.rs:89-255`)."""

    def __init__(
        self,
        writer: _AppendWriter,
        index: PdfIndex,
        limits: Limits,
        input_bytes_read: int,
    ) -> None:
        self._writer = writer
        self._index = index
        self._limits = limits
        self._outline = OutlineBuilder(open_item_bytes=OPEN_ITEM_REF_BYTES)
        self._input_bytes_read = input_bytes_read

    @classmethod
    def begin(
        cls,
        source: RangedSource,
        sink: ByteSink,
        index: PdfIndex,
        limits: Limits | None = None,
        cancellation: Cancellation = NEVER_CANCEL,
    ) -> PdfOutlineAppender:
        """Copy the validated PDF prefix into `sink` and prepare for optional bookmarks."""
        resolved = Limits() if limits is None else limits
        _check_append_range(index, resolved, source.size())
        writer = _AppendWriter(sink, index, resolved, cancellation)
        _copy_prefix(
            source,
            writer,
            index.range.offset,
            index.logical_end,
            index,
            resolved,
            cancellation,
        )
        return cls(
            writer=writer,
            index=index,
            limits=resolved,
            input_bytes_read=index.logical_end,
        )

    def preserves_existing_outlines(self) -> bool:
        return self._index.has_outlines

    def add_bookmark(self, bookmark: Bookmark) -> None:
        """Accept one bookmark in depth-first document order (`append.rs:164-201`)."""
        if self._index.has_outlines:
            return
        self._writer.out.ensure_healthy()
        self._outline.ensure_intact()
        next_count = self._outline.written + 1
        if next_count > U32_MAX:
            raise invalid("PDF bookmark count overflows")
        self._limits.check_bookmarks(next_count)
        if not (0 <= bookmark.page_index < len(self._index.pages)):
            raise invalid("bookmark page is outside the PDF page tree")
        page = self._index.pages[bookmark.page_index]
        depth = bookmark.depth
        if depth >= MAX_OUTLINE_DEPTH:
            raise limit("PDF outline depth", MAX_OUTLINE_DEPTH, depth + 1)
        self._outline.check_depth(depth)
        if not bookmark.title:
            raise invalid("bookmark title is empty")
        self._outline.add(self._writer, bookmark, page, view=BookmarkView.FIT)

    def finish(self) -> PdfCopySummary:
        """Emit pending outlines/repairs, sparse xref if updated, and flush (`append.rs:207`)."""
        self._writer.out.ensure_healthy()
        self._outline.ensure_intact()
        outline_root: PdfRef | None = self._outline.finish(self._writer)
        for repair in self._index.repair_objects:
            self._writer.begin_object(repair.reference)
            self._writer.out.write(repair.body)
            self._writer.end_object()
        if outline_root is not None:
            self._write_catalog(outline_root)
        if not self._writer.entries:
            self._writer.finish_copy()
        else:
            self._writer.finish_update()
        return PdfCopySummary(
            input_bytes_read=self._input_bytes_read,
            output_bytes_written=self._writer.out.position,
            pages_converted=len(self._index.pages),
            bookmarks_written=self._outline.written,
        )

    def _write_catalog(self, outline_root: PdfRef) -> None:
        dictionary = self._index.catalog_dictionary()
        self._writer.begin_object(self._index.catalog)
        self._writer.out.write(b"<<")
        for entry in self._index.catalog_entries():
            if entry.name == b"Outlines":
                continue
            self._writer.out.write(b" ")
            self._writer.out.write(entry.raw_pair(dictionary))
        self._writer.out.write(
            f" /Outlines {outline_root.number} {outline_root.generation} R >>".encode("ascii")
        )
        self._writer.end_object()


def _copy_prefix(
    source: RangedSource,
    writer: _AppendWriter,
    offset: int,
    length: int,
    index: PdfIndex,
    limits: Limits,
    cancellation: Cancellation,
) -> None:
    chunk = min(length, limits.io_chunk_bytes)
    limits.check_allocation(chunk)
    patches = _CopyPatches(index)
    has_patches = patches.has_any
    done = 0
    while done < length:
        count = min(length - done, chunk)
        at = offset + done
        if at > U64_MAX:
            raise invalid("PDF copy offset overflows")
        data = read_exact_at(source, at, count, limits, cancellation)
        if has_patches:
            buf = bytearray(data)
            patches.apply(buf, done)
            writer.out.write_unbounded(buf)
        else:
            writer.out.write_unbounded(data)
        next_done = done + count
        if next_done > U64_MAX:
            raise invalid("PDF copied-byte count overflows")
        done = next_done
    patches.check_consumed()


class _CopyPatches:
    """Applies verified prefix checks/patches during chunked copy (`append.rs:291-365`)."""

    def __init__(self, index: PdfIndex) -> None:
        self._separators = index.stream_separator_patches
        self._gaps = index.gap_patches
        self._empty_forms = index.empty_form_checks
        self._next_separator = 0
        self._next_gap = 0
        self._next_empty_form = 0

    @property
    def has_any(self) -> bool:
        return bool(self._separators or self._gaps or self._empty_forms)

    def apply(self, buffer: bytearray, done: int) -> None:
        # Check nested empty Form frames before CR->LF separator normalization.
        self._next_empty_form = _apply_ranges(
            buffer,
            done,
            self._empty_forms,
            self._next_empty_form,
            blank=False,
            reason="PDF empty Form changed after inspection",
        )
        end = done + len(buffer)
        while self._next_separator < len(self._separators):
            patch_at = self._separators[self._next_separator]
            if patch_at >= end:
                break
            within = patch_at - done
            if within < 0:
                raise invalid("PDF stream separator patches are not sorted")
            if buffer[within] != 13:  # b'\r'
                raise invalid("PDF stream separator changed after inspection")
            buffer[within] = 10  # b'\n'
            self._next_separator += 1
        self._next_gap = _apply_ranges(
            buffer,
            done,
            self._gaps,
            self._next_gap,
            blank=True,
            reason="PDF orphan gap changed after inspection",
        )

    def check_consumed(self) -> None:
        if self._next_empty_form != len(self._empty_forms):
            raise invalid("PDF empty Form proof exceeds copied prefix")
        if self._next_separator != len(self._separators):
            raise invalid("PDF stream separator patch exceeds copied prefix")
        if self._next_gap != len(self._gaps):
            raise invalid("PDF orphan gap patch exceeds copied prefix")


def _apply_ranges(
    buffer: bytearray,
    done: int,
    ranges: Sequence[GapPatch],
    next_idx: int,
    *,
    blank: bool,
    reason: str,
) -> int:
    end = done + len(buffer)
    while next_idx < len(ranges):
        gap = ranges[next_idx]
        gap_end = gap.offset + len(gap.original)
        if gap_end > U64_MAX:
            raise invalid("PDF orphan gap patch overflows")
        if gap.offset >= end:
            break
        overlap_start = max(gap.offset, done)
        overlap_end = min(gap_end, end)
        if overlap_start < overlap_end:
            src_start = overlap_start - done
            src_end = overlap_end - done
            orig_start = overlap_start - gap.offset
            orig_end = overlap_end - gap.offset
            if buffer[src_start:src_end] != gap.original[orig_start:orig_end]:
                raise invalid(reason)
            if blank:
                buffer[src_start:src_end] = b" " * (src_end - src_start)
        if gap_end > end:
            break
        next_idx += 1
    return next_idx


class _AppendWriter:
    """Incremental object writer conforming to `OutlineSink` (`append.rs:408-570`)."""

    def __init__(
        self,
        sink: ByteSink,
        index: PdfIndex,
        limits: Limits,
        cancellation: Cancellation,
    ) -> None:
        self.out = _Output(sink, limits, cancellation)
        self._index = index
        self._next_number: int | None = None
        self.entries: list[tuple[PdfRef, int]] = []
        self._capacity = 0
        self._open = False

    @property
    def limits(self) -> Limits:
        return self.out.limits

    def ensure_idle(self) -> None:
        self.out.ensure_healthy()
        if self._open:
            raise invalid("PDF append object remains open")

    def prepare_objects(self, additional: int) -> None:
        if additional <= 0:
            return
        start = (
            self._next_number
            if self._next_number is not None
            else self._index.next_free_object_number()
        )
        if start == 0:
            raise limit("PDF object number", MAX_PDF_OBJECTS, 0)
        last = start + additional - 1
        if last > MAX_PDF_OBJECTS:
            raise limit("PDF object number", MAX_PDF_OBJECTS, last)

    def reserve_object(self) -> PdfRef:
        number = (
            self._next_number
            if self._next_number is not None
            else self._index.next_free_object_number()
        )
        if number == 0 or number > MAX_PDF_OBJECTS:
            raise limit("PDF object number", MAX_PDF_OBJECTS, number)
        if number + 1 > U32_MAX:
            raise invalid("PDF object number overflows")
        self._next_number = number + 1
        return PdfRef(number, 0)

    def _reserve_entry(self) -> None:
        next_len = len(self.entries) + 1
        if next_len > U64_MAX:
            raise invalid("PDF append xref entry count overflows")
        if next_len > self._capacity:
            cap = max(max(self._capacity, 4) * 2, next_len)
            needed = cap * _XREF_ENTRY_BYTES
            if needed > U64_MAX:
                raise invalid("PDF append xref allocation overflows")
            self.out.limits.check_allocation(needed)
            self._capacity = cap

    def begin_object(self, reference: PdfRef) -> None:
        self.out.ensure_healthy()
        if self._open or reference.number == 0:
            raise invalid("invalid PDF append object state or number")
        self._reserve_entry()
        self.out.write(b"\n")
        offset = self.out.position
        self.out.write(f"{reference.number} {reference.generation} obj\n".encode("ascii"))
        self.entries.append((reference, offset))
        self._open = True

    def write_bytes(self, data: bytes | bytearray | memoryview) -> None:
        self.out.write(data)

    def end_object(self) -> None:
        if not self._open:
            raise invalid("no PDF append object is open")
        self.out.write(b"\nendobj\n")
        self._open = False

    def write_object(self, obj_id: PdfRef, body: bytes | bytearray | memoryview) -> None:
        self.begin_object(obj_id)
        self.write_bytes(body)
        self.end_object()

    def _ensure_closed(self) -> None:
        if self._open:
            raise invalid("PDF append object remains open")

    def finish_copy(self) -> None:
        self._ensure_closed()
        self.out.flush()

    def finish_update(self) -> None:
        self._ensure_closed()
        self.out.ensure_healthy()
        self.entries.sort(key=lambda pair: pair[0].number)
        for pos in range(len(self.entries) - 1):
            if self.entries[pos][0].number == self.entries[pos + 1][0].number:
                raise invalid("PDF update defines an object twice")
        if not self.entries:
            raise invalid("PDF update has no xref entries")
        highest = self.entries[-1][0].number
        if highest + 1 > U32_MAX:
            raise invalid("PDF trailer Size overflows")
        size = max(self._index.trailer_size, highest + 1)
        start = self.out.position
        first_id = self._index.trailer_first_id()
        trailer_id: tuple[bytes, int] | None = None
        if first_id is not None:
            second = update_id(
                self._index.trailer_id or b"",
                self._index.logical_end,
                start,
            )
            trailer_id = (first_id, second)
        trailer = Trailer(
            size=size,
            root=self._index.catalog,
            prev=self._index.xref_offset,
            info=self._index.trailer_info,
            id=trailer_id,
        )
        write_xref(self.out.write, self.entries, trailer, start, dense=False)
        self.out.flush()


def update_id(old_id: bytes, prefix_length: int, xref_offset: int) -> int:
    """Compute FNV-128 second `/ID` string over old `/ID`, prefix length, and xref offset."""
    data = old_id + prefix_length.to_bytes(8, "little") + xref_offset.to_bytes(8, "little")
    h = _FNV128_BASIS
    for byte in data:
        h = ((h ^ byte) * _FNV128_PRIME) & _U128_MASK
    return h


__all__ = [
    "PdfCopySummary",
    "PdfOutlineAppender",
    "copy_pdf",
    "copy_pdf_range",
    "update_id",
]
