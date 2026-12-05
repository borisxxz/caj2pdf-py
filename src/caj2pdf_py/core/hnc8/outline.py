"""HN-A outline (bookmark) records: validation, repair and a bounded defect report.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/hnc8/outline.rs` (MIT
licence).  `Bookmark` and `BookmarkVisitor` port the definitions that
outline.rs uses from `crates/caj2pdf-core/src/operations.rs:187-200`.

Only the HN-A container has a validated outline layout: `count` records of
308 bytes each, directly before the page index.  A malformed record is a
bookmark defect, not a document defect: it is skipped (and its descendants
re-parented to the nearest written ancestor) or clamped to a shallower
level, and counted in the `OutlineReport`.  Errors that make the whole
table unreadable (reads, limits, cancellation) still fail the traversal.
C8 and HN-B return no count: their outline absence must not be inferred.

Titles are GB18030.  The Rust `gb18030::decode` (gb18030.rs:17-60) uses
tables that were generated from CPython's `gb18030` codec; the private
decoder below is that codec, whose output and error position were compared
with the tables for every two- and four-byte sequence.

The Rust reader methods become functions over the `Hnc8Reader`; the limits
and the cancellation signal are the ones the reader was opened with.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum, auto, unique
from typing import Protocol

from ..error import Caj2pdfError
from ..limits import Limits
from .container import OUTLINE_RECORD_BYTES, Header, Hnc8Reader, Location, Variant, read_fixed

MAX_RECORDED_OUTLINE_DEFECTS = 16
"""Defects whose location `OutlineReport` retains; later ones are only counted (outline.rs:10)."""

OUTLINE_COUNT_OFFSET = 0x158
"""The i32 outline record count of an HN-A container (hnc8.rs:514-535)."""

OUTLINE_FIRST_RECORD = 0x15C
"""The first outline record, where the HN-A page index starts when the count is zero."""

TITLE_BYTES = 256
"""The fixed-width title field at record offset 0; GB18030 text ended by NUL."""

PAGE_FIELD_OFFSET = 280
"""The 12-byte ASCII decimal destination page at record offset 280."""

LEVEL_OFFSET = 304
"""The u32 level at record offset 304; one-based in the source."""

MapPage = Callable[[int], "int | None"]
"""Maps a one-based source page to a zero-based emitted page, or `None` when omitted."""


@unique
class OutlineRepair(Enum):
    """How a defective HN-A outline entry was handled (outline.rs:13-21)."""

    SKIPPED = auto()
    """The entry was not written; its descendants are re-parented to the nearest
    written ancestor instead of being dropped."""

    CLAMPED = auto()
    """The entry was written at a shallower level."""


@dataclass(frozen=True)
class OutlineDefect:
    """One defective HN-A outline entry, located by an absolute source offset (outline.rs:24-30)."""

    offset: int = 0
    """Absolute byte offset of the defective field in the source."""

    reason: str = ""
    repair: OutlineRepair = OutlineRepair.SKIPPED

    def __str__(self) -> str:
        action = "skipped" if self.repair is OutlineRepair.SKIPPED else "re-parented"
        return f"{action} HN-A bookmark at byte {self.offset}: {self.reason}"


@dataclass
class OutlineReport:
    """Bounded result of an HN-A outline traversal (outline.rs:51-63).

    A malformed entry is a bookmark defect, not a document defect: it is
    skipped or clamped and counted here.  Errors that make the whole outline
    table unreadable still fail the traversal.
    """

    declared: int = 0
    """Records declared by the outline table."""

    written: int = 0
    """Entries passed to the visitor."""

    defects: int = 0
    """Defective entries, including those beyond the recorded locations."""

    unverified: bool = False
    """Bookmarks were requested for a C8 or HN-B source, whose outline layout is
    unverified, so none were written.  This is not a confirmed empty TOC."""

    _recorded: list[OutlineDefect] = field(
        default_factory=lambda: [OutlineDefect()] * MAX_RECORDED_OUTLINE_DEFECTS,
        repr=False,
    )

    def recorded_defects(self) -> list[OutlineDefect]:
        """The first `MAX_RECORDED_OUTLINE_DEFECTS` defects in source order."""
        return self._recorded[: min(self.defects, MAX_RECORDED_OUTLINE_DEFECTS)][:]

    def record(self, defect: OutlineDefect) -> None:
        """Count `defect`, retaining its location while a slot is free (outline.rs:71-77)."""
        if self.defects < MAX_RECORDED_OUTLINE_DEFECTS:
            self._recorded[self.defects] = defect
        # Bounded by the declared record count, itself at most u32::MAX.
        self.defects += 1


@dataclass(frozen=True)
class Bookmark:
    """One outline entry in document order (operations.rs:187-195)."""

    depth: int
    """Zero means a root entry; each child increments the depth by one."""

    title: str
    page_index: int
    """Zero-based page index."""


class BookmarkVisitor(Protocol):
    """A recipient for streamed bookmark entries, called once per entry (operations.rs:198-200).

    `visit` raises a `Caj2pdfError` to fail the traversal.
    """

    def visit(self, bookmark: Bookmark) -> None: ...


class _EntryDefect(Exception):
    """A record that is skipped as a bookmark defect, with its location."""

    def __init__(self, offset: int, reason: str) -> None:
        super().__init__(reason)
        self.offset = offset
        self.reason = reason


def _decode_gb18030(data: bytes) -> str | int:
    """`gb18030::decode` (gb18030.rs:17-60): the text, or the offset of the first bad byte.

    The Rust tables were generated by querying CPython's `gb18030` codec;
    the codec is used directly, and its error position is the start of the
    bad or truncated sequence, as the Rust decoder reports.
    """
    try:
        return data.decode("gb18030")
    except UnicodeDecodeError as error:
        return error.start


def declared_bookmark_count(reader: Hnc8Reader) -> int | None:
    """Declared outline record count for the validated HN-A container layout (outline.rs:84-87).

    Titles, levels and destinations still need `visit_bookmarks` validation.
    C8/HN-B return `None`: their outline absence must not be inferred.
    """
    if reader.header.variant is not Variant.HN_A:
        return None
    return (reader.header.page_index.offset - OUTLINE_FIRST_RECORD) // OUTLINE_RECORD_BYTES


def visit_bookmarks(
    reader: Hnc8Reader,
    max_depth: int,
    output_pages: int,
    map_page: MapPage,
    visitor: BookmarkVisitor,
) -> OutlineReport:
    """Visit HN-A bookmarks one record at a time, calling the visitor for each (outline.rs:103-257).

    `map_page` maps a one-based physical source page to a zero-based emitted
    page.  `None` marks an omitted destination; no neighboring-page fallback
    is applied.  Returned indexes must be below `output_pages`.  The caller
    owns any mapping storage.  This does not infer C8/HN-B outline absence.

    Depth is one-based in the source and zero-based in `Bookmark`; use 64
    for the initial validated profile.  An entry with an invalid title,
    page, destination or zero level is skipped; a level deeper than its
    written parent allows, or than `max_depth`, is clamped.  Both are
    counted in the returned report.  Read errors, limits and cancellation
    still fail.  After a visitor failure the caller must discard the
    partial output.  The page cursor is not used or moved.
    """
    header = reader.header
    limits: Limits = reader.limits
    cancellation = reader.cancellation
    loc = Location(header.variant, OUTLINE_COUNT_OFFSET, None, None)
    if cancellation.is_cancelled():
        raise loc.cancelled()
    count = declared_bookmark_count(reader)
    if count is None:
        raise loc.unsupported("outline variant")
    if max_depth == 0:
        raise loc.malformed("outline depth: depth limit must be positive")
    if output_pages > limits.max_pages:
        raise loc.limit("outline output pages", limits.max_pages, output_pages)
    # HN-A open already validated the record interval and format-specific count.
    if count > limits.max_bookmarks:
        raise loc.limit("bookmarks", limits.max_bookmarks, count)
    report = OutlineReport(declared=count)
    # The last written level bounds the next one.  The previous source
    # level tells a source level skip (a defect) from a child re-parented
    # below a skipped or clamped ancestor (not a further defect).  A zero
    # level hides its children's intended parent, so it becomes unknown.
    written_level = 0
    source_level: int | None = 0
    for ordinal in range(count):
        offset = OUTLINE_FIRST_RECORD + ordinal * OUTLINE_RECORD_BYTES
        at = loc.at(offset)
        record = read_fixed(
            reader.source,
            limits,
            cancellation,
            offset,
            OUTLINE_RECORD_BYTES,
            at,
            "outline record",
        )
        level = int.from_bytes(record[LEVEL_OFFSET : LEVEL_OFFSET + 4], "little")
        try:
            title, page_index = _entry(
                record, offset, level, header, map_page, output_pages, limits, at
            )
        except _EntryDefect as defect:
            source_level = level if level != 0 else None
            report.record(OutlineDefect(defect.offset, defect.reason, OutlineRepair.SKIPPED))
            continue
        source_parent = source_level
        source_level = level if level != 0 else None
        written = min(level, max_depth, written_level + 1)
        reason: str | None = None
        if level > max_depth:
            reason = "level exceeds the configured depth"
        elif source_parent is not None and level > source_parent + 1:
            reason = "level skips a parent"
        if reason is not None and written < level:
            report.record(OutlineDefect(offset + LEVEL_OFFSET, reason, OutlineRepair.CLAMPED))
        try:
            visitor.visit(Bookmark(written - 1, title, page_index))
        except Caj2pdfError as error:
            raise at.locate(error) from None
        report.written += 1
        written_level = written
    return report


def _entry(
    record: bytes,
    offset: int,
    level: int,
    header: Header,
    map_page: MapPage,
    output_pages: int,
    limits: Limits,
    at: Location,
) -> tuple[str, int]:
    """Validate one outline record (outline.rs:175-217); the title and emitted page of a
    valid entry.

    Raises `_EntryDefect` for a skipped record.  A title whose conservative
    UTF-8 capacity exceeds the allocation limit fails the whole traversal
    with a located limit error instead.
    """
    title_end = record.find(0, 0, TITLE_BYTES)
    if title_end < 0:
        raise _EntryDefect(offset, "title has no NUL terminator")
    # A conservative UTF-8 capacity bound for this fixed-width title.
    allocation = title_end * 4
    if allocation > limits.max_allocation_bytes:
        raise at.limit("outline title bytes", limits.max_allocation_bytes, allocation)
    title = _decode_gb18030(record[:title_end])
    if isinstance(title, int):
        raise _EntryDefect(offset + title, "title is not valid GB18030")
    page_at = offset + PAGE_FIELD_OFFSET
    page_field = record[PAGE_FIELD_OFFSET : PAGE_FIELD_OFFSET + 12]
    end = page_field.find(0)
    if end < 0:
        raise _EntryDefect(page_at, "page has no NUL terminator")
    if end == 0 or not all(0x30 <= byte <= 0x39 for byte in page_field[:end]):
        raise _EntryDefect(page_at, "page is not a decimal number")
    # At most eleven digits fit before NUL, so the value fits u64.
    page = 0
    for byte in page_field[:end]:
        page = page * 10 + (byte - 0x30)
    if page == 0 or page > header.page_count:
        raise _EntryDefect(page_at, "destination is outside source pages")
    page_index = map_page(page)
    if page_index is None or page_index >= output_pages:
        raise _EntryDefect(page_at, "destination page was not emitted")
    if level == 0:
        raise _EntryDefect(offset + LEVEL_OFFSET, "level is zero")
    return title, page_index


__all__ = [
    "MAX_RECORDED_OUTLINE_DEFECTS",
    "OUTLINE_COUNT_OFFSET",
    "OUTLINE_FIRST_RECORD",
    "Bookmark",
    "BookmarkVisitor",
    "MapPage",
    "OutlineDefect",
    "OutlineRepair",
    "OutlineReport",
    "declared_bookmark_count",
    "visit_bookmarks",
]
