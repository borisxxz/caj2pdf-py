"""HN-A outline reader: written hierarchy, defect records and located failures.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/hnc8/outline/tests.rs` and
`crates/caj2pdf-core/tests/hnc8_outlines.rs` (MIT licence).  Every test
states its outline records and the expected written entries, report counts
and defects, or the expected error.

The `source` fixture builds a three-page HN-A container whose outline holds
`(title, page, level)` records: the signature at 0, the page count 3 at
144, the outline count at 0x158, the records from 348 (0x15c) with the
title at +0, the ASCII destination page at +280 and the u32 level at +304,
then three zeroed 20-byte page-index rows.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from caj2pdf_py.core.error import (
    Caj2pdfError,
    ErrorKind,
    Hnc8Context,
    LimitExceededError,
    cancelled,
    invalid,
)
from caj2pdf_py.core.hnc8 import (
    MAX_RECORDED_OUTLINE_DEFECTS,
    Bookmark,
    Hnc8Reader,
    OutlineDefect,
    OutlineRepair,
    OutlineReport,
    declared_bookmark_count,
    visit_bookmarks,
)
from caj2pdf_py.core.iosrc import NEVER_CANCEL, BytesSource, Cancellation
from caj2pdf_py.core.limits import Limits

RECORDS = 0x15C

Record = tuple[bytes, bytes, int]
PageMap = Callable[[int], "int | None"]


def source(records: list[Record]) -> bytes:
    data = bytearray(RECORDS + len(records) * 308 + 3 * 20)
    data[0:8] = b"HN\0\0\x90\x01\0\0"
    data[144:148] = (3).to_bytes(4, "little", signed=True)
    data[0x158:0x15C] = len(records).to_bytes(4, "little", signed=True)
    for index, (title, page, level) in enumerate(records):
        start = RECORDS + index * 308
        data[start : start + len(title)] = title
        data[start + 280 : start + 280 + len(page)] = page
        data[start + 304 : start + 308] = level.to_bytes(4, "little")
    return bytes(data)


class Entries:
    """A visitor that keeps every bookmark it receives."""

    def __init__(self) -> None:
        self.items: list[Bookmark] = []

    def visit(self, bookmark: Bookmark) -> None:
        self.items.append(bookmark)

    def triples(self) -> list[tuple[int, str, int]]:
        return [(bookmark.depth, bookmark.title, bookmark.page_index) for bookmark in self.items]


def identity(page: int) -> int:
    return page - 1


def visit(
    data: bytes,
    depth: int,
    map_page: PageMap,
    limits: Limits | None = None,
    cancellation: Cancellation = NEVER_CANCEL,
) -> tuple[Entries, OutlineReport]:
    reader = Hnc8Reader.open(
        BytesSource(data), Limits() if limits is None else limits, cancellation
    )
    entries = Entries()
    return entries, visit_bookmarks(reader, depth, 3, map_page, entries)


def record_at(ordinal: int, field: int) -> int:
    return RECORDS + ordinal * 308 + field


def skipped(offset: int, reason: str) -> OutlineDefect:
    return OutlineDefect(offset, reason, OutlineRepair.SKIPPED)


def clamped(offset: int, reason: str) -> OutlineDefect:
    return OutlineDefect(offset, reason, OutlineRepair.CLAMPED)


def test_a_clean_outline_has_no_defects() -> None:
    """Records (Root, page 1, level 1), (Leaf, 2, 2), (Next, 3, 1) at depth 64.

    Expected: written as (depth, title, page index) (0, Root, 0),
    (1, Leaf, 1), (0, Next, 2); declared 3, written 3, defects 0 and no
    recorded defect.
    """
    entries, report = visit(
        source([(b"Root", b"1", 1), (b"Leaf", b"2", 2), (b"Next", b"3", 1)]), 64, identity
    )
    assert isinstance(report, OutlineReport)
    assert entries.triples() == [(0, "Root", 0), (1, "Leaf", 1), (0, "Next", 2)]
    assert (report.declared, report.written, report.defects) == (3, 3, 0)
    assert report.recorded_defects() == []
    assert report.unverified is False


def test_invalid_titles_are_skipped_and_their_children_re_parented() -> None:
    """Records (Root,1,1), (ok\\x81,1,2), (Orphan,2,3), (Sibling,2,2), (256 x's,3,1),
    (Second orphan,3,2) at depth 64.

    Expected: written (0, Root, 0), (1, Orphan, 1), (1, Sibling, 1),
    (1, Second orphan, 2); declared 6, written 4, defects 2: the invalid
    GB18030 title at record 1 byte 2 and the unterminated title at the
    start of record 4, both skipped.
    """
    unterminated = b"x" * 256
    data = source(
        [
            (b"Root", b"1", 1),
            (b"ok\x81", b"1", 2),
            (b"Orphan", b"2", 3),
            (b"Sibling", b"2", 2),
            (unterminated, b"3", 1),
            (b"Second orphan", b"3", 2),
        ]
    )
    entries, report = visit(data, 64, identity)
    assert entries.triples() == [
        (0, "Root", 0),
        (1, "Orphan", 1),
        (1, "Sibling", 1),
        (1, "Second orphan", 2),
    ]
    assert (report.declared, report.written, report.defects) == (6, 4, 2)
    assert report.recorded_defects() == [
        skipped(record_at(1, 2), "title is not valid GB18030"),
        skipped(record_at(4, 0), "title has no NUL terminator"),
    ]


@pytest.mark.parametrize(
    ("page", "reason"),
    [
        (b"", "page is not a decimal number"),
        (b"-1", "page is not a decimal number"),
        (b"000000000001", "page has no NUL terminator"),
        (b"0", "destination is outside source pages"),
        (b"4", "destination is outside source pages"),
        (b"999", "destination is outside source pages"),
        (b"3", "destination page was not emitted"),
    ],
)
def test_invalid_or_unmapped_pages_are_skipped_and_their_children_re_parented(
    page: bytes, reason: str
) -> None:
    """Records (Root,1,1), (Bad,page,2), (Child,2,3), (Grandchild,2,4), (Sibling,1,2)
    at depth 64; page 3 is omitted from the output.

    Expected: written (0, Root, 0), (1, Child, 1), (2, Grandchild, 1),
    (1, Sibling, 0) and one skipped defect at record 1 byte 280 with the
    reason of the page field.
    """
    data = source(
        [
            (b"Root", b"1", 1),
            (b"Bad", page, 2),
            (b"Child", b"2", 3),
            (b"Grandchild", b"2", 4),
            (b"Sibling", b"1", 2),
        ]
    )
    entries, report = visit(
        data, 64, lambda page_number: None if page_number == 3 else page_number - 1
    )
    assert entries.triples() == [
        (0, "Root", 0),
        (1, "Child", 1),
        (2, "Grandchild", 1),
        (1, "Sibling", 0),
    ], reason
    assert report.recorded_defects() == [skipped(record_at(1, 280), reason)]


def test_an_index_at_or_beyond_the_output_is_unmapped() -> None:
    """One record (Late, page 1, level 1) with a map returning 3 for every page.

    Expected: nothing written and one skipped defect at record 0 byte 280,
    `destination page was not emitted`.
    """
    entries, report = visit(source([(b"Late", b"1", 1)]), 64, lambda page_number: 3)
    assert entries.items == []
    assert report.recorded_defects() == [
        skipped(record_at(0, 280), "destination page was not emitted")
    ]


def test_zero_levels_are_skipped_without_reporting_their_children() -> None:
    """Records (Root,1,1), (Zero,1,0), (Child,2,3), (Grandchild,2,4), (Next,3,1)
    at depth 64.

    Expected: written (0, Root, 0), (1, Child, 1), (2, Grandchild, 1),
    (0, Next, 2); the level-3 and level-4 records after the zero level are
    not reported as skips; one skipped defect at record 1 byte 304.
    """
    data = source(
        [
            (b"Root", b"1", 1),
            (b"Zero", b"1", 0),
            (b"Child", b"2", 3),
            (b"Grandchild", b"2", 4),
            (b"Next", b"3", 1),
        ]
    )
    entries, report = visit(data, 64, identity)
    assert entries.triples() == [
        (0, "Root", 0),
        (1, "Child", 1),
        (2, "Grandchild", 1),
        (0, "Next", 2),
    ]
    assert report.recorded_defects() == [skipped(record_at(1, 304), "level is zero")]


def test_level_skips_are_clamped_below_the_previous_written_entry() -> None:
    """Records (Starts deep,1,2), (Child,1,3), (Gap,2,5), (Below gap,2,6), (Back,3,2)
    at depth 64.

    Expected: written (0, Starts deep, 0), (1, Child, 0), (2, Gap, 1),
    (3, Below gap, 1), (1, Back, 2); declared 5, written 5, defects 2:
    clamped at record 0 and record 2 byte 304, `level skips a parent`.
    """
    data = source(
        [
            (b"Starts deep", b"1", 2),
            (b"Child", b"1", 3),
            (b"Gap", b"2", 5),
            (b"Below gap", b"2", 6),
            (b"Back", b"3", 2),
        ]
    )
    entries, report = visit(data, 64, identity)
    assert entries.triples() == [
        (0, "Starts deep", 0),
        (1, "Child", 0),
        (2, "Gap", 1),
        (3, "Below gap", 1),
        (1, "Back", 2),
    ]
    assert (report.declared, report.written, report.defects) == (5, 5, 2)
    assert report.recorded_defects() == [
        clamped(record_at(0, 304), "level skips a parent"),
        clamped(record_at(2, 304), "level skips a parent"),
    ]


def test_levels_beyond_the_depth_limit_are_clamped() -> None:
    """Records (Root,1,1), (Child,1,2), (Deep,2,3), (Huge,2,u32 max), (Next,3,1)
    at depth 2.

    Expected: written (0, Root, 0), (1, Child, 0), (1, Deep, 1),
    (1, Huge, 1), (0, Next, 2); clamped defects at record 2 and record 3
    byte 304, `level exceeds the configured depth`.
    """
    data = source(
        [
            (b"Root", b"1", 1),
            (b"Child", b"1", 2),
            (b"Deep", b"2", 3),
            (b"Huge", b"2", 2**32 - 1),
            (b"Next", b"3", 1),
        ]
    )
    entries, report = visit(data, 2, identity)
    assert entries.triples() == [
        (0, "Root", 0),
        (1, "Child", 0),
        (1, "Deep", 1),
        (1, "Huge", 1),
        (0, "Next", 2),
    ]
    assert report.recorded_defects() == [
        clamped(record_at(2, 304), "level exceeds the configured depth"),
        clamped(record_at(3, 304), "level exceeds the configured depth"),
    ]


def test_a_skipped_entry_can_lower_the_source_parent_without_a_false_skip() -> None:
    """Records (Root,1,1), (Child,1,2), (Grandchild,1,3), (Skipped root,9,1),
    (Cousin,2,3) at depth 64.

    Expected: written (0, Root, 0), (1, Child, 0), (2, Grandchild, 0),
    (2, Cousin, 1): the level-3 Cousin follows a skipped level-1 record but
    its written parent allows it, so no clamped defect; one skipped defect
    at record 3 byte 280, `destination is outside source pages`.
    """
    data = source(
        [
            (b"Root", b"1", 1),
            (b"Child", b"1", 2),
            (b"Grandchild", b"1", 3),
            (b"Skipped root", b"9", 1),
            (b"Cousin", b"2", 3),
        ]
    )
    entries, report = visit(data, 64, identity)
    assert entries.triples() == [
        (0, "Root", 0),
        (1, "Child", 0),
        (2, "Grandchild", 0),
        (2, "Cousin", 1),
    ]
    assert report.recorded_defects() == [
        skipped(record_at(3, 280), "destination is outside source pages")
    ]


def test_defect_locations_are_bounded_but_every_defect_is_counted() -> None:
    """Records (Kept,1,1) then twenty times (Bad,0,1) at depth 64.

    Expected: one written entry (0, Kept, 0); declared 21, written 1,
    defects 20; sixteen recorded defects, the i-th (i = 1..16) skipped at
    record i byte 280 with `destination is outside source pages`.
    """
    records: list[Record] = [(b"Kept", b"1", 1)]
    records.extend([(b"Bad", b"0", 1)] * 20)
    entries, report = visit(source(records), 64, identity)
    assert entries.triples() == [(0, "Kept", 0)]
    assert (report.declared, report.written, report.defects) == (21, 1, 20)
    recorded = report.recorded_defects()
    assert len(recorded) == MAX_RECORDED_OUTLINE_DEFECTS == 16
    for ordinal, defect in enumerate(recorded, start=1):
        assert defect == skipped(record_at(ordinal, 280), "destination is outside source pages")


def test_defects_describe_their_repair_and_location() -> None:
    assert str(skipped(640, "level is zero")) == "skipped HN-A bookmark at byte 640: level is zero"
    assert (
        str(clamped(1260, "level skips a parent"))
        == "re-parented HN-A bookmark at byte 1260: level skips a parent"
    )


def test_ranged_outlines_preserve_empty_unicode_hierarchy_and_mapped_pages() -> None:
    """Records (b"Root\\0ignored", b"00000000003", 1), (b"\\xd6\\xd0\\x94\\x39\\xfc\\x36", b"2", 2)
    and (b"", b"2", 1) with one-byte I/O chunks, depth 64 and the map
    `3 - page`.

    Expected: titles Root, 中😀 and the empty title, all ending at the first
    NUL; (depth, page index) (0, 0), (1, 1), (0, 1); declared 3, written 3,
    defects 0.
    """
    data = source(
        [
            (b"Root\0ignored", b"00000000003", 1),
            (b"\xd6\xd0\x94\x39\xfc\x36", b"2", 2),
            (b"", b"2", 1),
        ]
    )
    entries, report = visit(data, 64, lambda page_number: 3 - page_number, Limits(io_chunk_bytes=1))
    assert [bookmark.title for bookmark in entries.items] == ["Root", "中😀", ""]
    assert [(bookmark.depth, bookmark.page_index) for bookmark in entries.items] == [
        (0, 0),
        (1, 1),
        (0, 1),
    ]
    assert (report.declared, report.written, report.defects) == (3, 3, 0)


@pytest.mark.parametrize(
    ("record", "relative", "repair"),
    [
        ((b"x" * 256, b"1", 1), 0, OutlineRepair.SKIPPED),
        ((b"\x81", b"1", 1), 0, OutlineRepair.SKIPPED),
        ((b"x", b"", 1), 280, OutlineRepair.SKIPPED),
        ((b"x", b"-1", 1), 280, OutlineRepair.SKIPPED),
        ((b"x", b"000000000001", 1), 280, OutlineRepair.SKIPPED),
        ((b"x", b"0", 1), 280, OutlineRepair.SKIPPED),
        ((b"x", b"4", 1), 280, OutlineRepair.SKIPPED),
        ((b"x", b"1", 0), 304, OutlineRepair.SKIPPED),
        ((b"x", b"1", 65), 304, OutlineRepair.CLAMPED),
        ((b"x", b"1", 2), 304, OutlineRepair.CLAMPED),
    ],
)
def test_malformed_entries_and_omitted_destinations_are_located_defects_not_errors(
    record: Record, relative: int, repair: OutlineRepair
) -> None:
    """One record at a time, default limits, depth 64 and the map `page - 1`.

    Expected: exactly one written entry at depth 0 when the repair is
    Clamped, none when it is Skipped, and exactly one defect at
    `348 + relative` with that repair.
    """
    entries, report = visit(source([record]), 64, identity)
    assert len(entries.items) == (1 if repair is OutlineRepair.CLAMPED else 0)
    assert all(bookmark.depth == 0 for bookmark in entries.items)
    [defect] = report.recorded_defects()
    assert (defect.offset, defect.repair) == (348 + relative, repair)


@pytest.mark.parametrize("missing", [None, 3])
def test_a_destination_the_map_omits_or_maps_too_high_is_a_defect(missing: int | None) -> None:
    """One record (x,1,1) whose map always returns `missing` (None or 3).

    Expected: nothing written and the defect at 628 (record 0 byte 280).
    """
    entries, report = visit(source([(b"x", b"1", 1)]), 64, lambda page_number: missing)
    assert entries.items == []
    assert report.recorded_defects()[0].offset == 628


def test_count_depth_and_title_budgets_are_checked_before_visiting() -> None:
    """One record (title,1,1) with `max_bookmarks = 0`, then with one-byte I/O
    chunks and `max_allocation_bytes = 19` (the title needs 20), then depth 0;
    finally an empty outline.

    Expected: the first two are LimitExceeded naming `bookmarks` and
    `outline title bytes`; depth 0 is a Malformed error naming the depth
    limit; the empty outline writes nothing without error.
    """
    data = source([(b"title", b"1", 1)])
    with pytest.raises(LimitExceededError) as raised:
        visit(data, 64, identity, Limits(max_bookmarks=0))
    assert raised.value.resource == "bookmarks"
    with pytest.raises(LimitExceededError) as raised:
        visit(data, 64, identity, Limits(io_chunk_bytes=1, max_allocation_bytes=19))
    assert raised.value.resource == "outline title bytes"
    with pytest.raises(Caj2pdfError) as raised:
        visit(data, 0, identity)
    assert raised.value.reason == "outline depth: depth limit must be positive"
    entries, report = visit(source([]), 64, lambda page_number: None)
    assert entries.items == [] and report.written == 0


class FailedVisitor:
    """A visitor that fails with the unlocated Cancelled or an injected invalid error."""

    def __init__(self, fail_with_cancellation: bool) -> None:
        self.fail_with_cancellation = fail_with_cancellation

    def visit(self, bookmark: Bookmark) -> None:
        if self.fail_with_cancellation:
            raise cancelled()
        raise invalid("injected visitor failure")


@pytest.mark.parametrize("cancelled", [False, True])
def test_visitor_failure_and_cancellation_are_located(cancelled: bool) -> None:
    """One record (x,1,1) and a visitor that raises the unlocated Cancelled error or
    the unlocated Malformed error `injected visitor failure`.

    Expected: the error is located at byte 348 in an HN/C8 context; its kind
    is Cancelled, or its reason is the injected one.
    """
    reader = Hnc8Reader.open(BytesSource(source([(b"x", b"1", 1)])), Limits())
    with pytest.raises(Caj2pdfError) as raised:
        visit_bookmarks(reader, 64, 3, identity, FailedVisitor(cancelled))
    error = raised.value
    assert error.offset == 348
    assert isinstance(error.context, Hnc8Context)
    if cancelled:
        assert error.kind.value == "cancelled"
    else:
        assert error.reason == "injected visitor failure"


def test_unsupported_outline_profiles_are_not_empty_successes() -> None:
    """An HN-B container (`HN\\0\\0\\xc8\\0\\0\\0`) with one page and no outline.

    Expected: UnsupportedFormat with the reason `outline variant`, and
    `declared_bookmark_count` is None.
    """
    data = bytearray(216 + 20)
    data[0:8] = b"HN\0\0\xc8\0\0\0"
    data[144:148] = (1).to_bytes(4, "little", signed=True)
    reader = Hnc8Reader.open(BytesSource(bytes(data)), Limits())
    assert declared_bookmark_count(reader) is None
    with pytest.raises(Caj2pdfError) as raised:
        visit_bookmarks(reader, 64, 3, identity, Entries())
    assert raised.value.kind.value == "unsupported"
    assert raised.value.reason == "outline variant"


def test_the_outline_variant_refusal_is_located_at_the_outline_count_field() -> None:
    """The refusal of a C8 or HN-B outline on a source shorter than the outline count.

    As in the reference (outline.rs:110-131), the refusal is located at the outline
    count field, 0x158, past the end of such a source: a 100-byte C8 container and a
    236-byte HN-B one both report it at 0x158, never at the end of the input.  The
    kind, the reason and the variant of the context are those of the reference.
    """
    c8 = bytearray(0x50 + 20)
    c8[0:4] = b"\xc8\0\0\0"
    c8[8:12] = (1).to_bytes(4, "little", signed=True)
    hnb = bytearray(216 + 20)
    hnb[0:8] = b"HN\0\0\xc8\0\0\0"
    hnb[144:148] = (1).to_bytes(4, "little", signed=True)
    for data, variant in ((c8, "C8"), (hnb, "HN-B")):
        reader = Hnc8Reader.open(BytesSource(bytes(data)), Limits())
        with pytest.raises(Caj2pdfError) as raised:
            visit_bookmarks(reader, 64, 1, identity, Entries())
        error = raised.value
        assert (error.kind, error.reason, error.offset) == (
            ErrorKind.UNSUPPORTED_FORMAT,
            "outline variant",
            0x158,
        )
        assert error.offset == 0x158 > len(data)
        assert error.context == Hnc8Context(variant=variant)


class TruncatedRecord:
    """The complete container bytes, but every read at or after 348 returns nothing."""

    def __init__(self, data: bytes) -> None:
        self.data = data

    def size(self) -> int:
        return len(self.data)

    def read_at(self, offset: int, length: int) -> bytes:
        if offset >= 348:
            return b""
        count = min(length, 348 - offset)
        return self.data[offset : offset + count]


def test_a_short_record_read_is_not_a_partial_bookmark() -> None:
    """The container of one record (x,1,1) behind a source that returns nothing
    from offset 348.

    Expected: a Truncated error at byte 348 and no entry visited.
    """
    reader = Hnc8Reader.open(TruncatedRecord(source([(b"x", b"1", 1)])), Limits())
    entries = Entries()
    with pytest.raises(Caj2pdfError) as raised:
        visit_bookmarks(reader, 64, 3, identity, entries)
    assert raised.value.offset == 348
    assert raised.value.kind.value == "truncated"
    assert entries.items == []


class Flag:
    """A cancellation flag the test sets explicitly."""

    def __init__(self) -> None:
        self.set = False

    def is_cancelled(self) -> bool:
        return self.set


def test_cancellation_and_output_page_limit_are_checked_even_before_records() -> None:
    """An empty outline with `max_pages = 3`: cancelled before the call, then
    called with `output_pages = 4`.

    Expected: Cancelled, then LimitExceeded naming `outline output pages`.
    """
    flag = Flag()
    limits = Limits(max_pages=3)
    reader = Hnc8Reader.open(BytesSource(source([])), limits, flag)
    flag.set = True
    with pytest.raises(Caj2pdfError) as raised:
        visit_bookmarks(reader, 64, 3, identity, Entries())
    assert raised.value.kind.value == "cancelled"
    flag.set = False
    reader = Hnc8Reader.open(BytesSource(source([])), limits, flag)
    with pytest.raises(LimitExceededError) as raised:
        visit_bookmarks(reader, 64, 4, identity, Entries())
    assert raised.value.resource == "outline output pages"


def test_a_title_may_fill_the_whole_256_byte_field() -> None:
    """outline.rs:174: the NUL is searched in record[..256], so byte 255 may be the
    terminator of a 255-byte title."""
    entries, report = visit(source([(b"T" * 255, b"1", 1)]), 64, identity)
    assert entries.triples() == [(0, "T" * 255, 0)]
    assert (report.written, report.defects) == (1, 0)


def test_limits_admit_a_count_and_an_output_size_equal_to_the_limit() -> None:
    """outline.rs:143-156: output_pages > max_pages and count > max_bookmarks refuse
    only what exceeds the limit."""
    data = source([(b"Root", b"1", 1), (b"Leaf", b"3", 2)])
    entries, report = visit(data, 64, identity, Limits(max_pages=3, max_bookmarks=2))
    assert entries.triples() == [(0, "Root", 0), (1, "Leaf", 2)]
    assert (report.written, report.defects) == (2, 0)
    with pytest.raises(LimitExceededError) as pages:
        visit(data, 64, identity, Limits(max_pages=3, max_bookmarks=1))
    assert (pages.value.resource, pages.value.attempted) == ("bookmarks", 2)
    reader = Hnc8Reader.open(BytesSource(data), Limits(max_pages=3))
    with pytest.raises(LimitExceededError) as outputs:
        visit_bookmarks(reader, 64, 4, identity, Entries())
    assert (outputs.value.resource, outputs.value.attempted) == ("outline output pages", 4)


def test_a_zero_depth_is_reported_before_an_output_page_limit() -> None:
    """outline.rs:140-148: the depth check precedes the output-page limit."""
    reader = Hnc8Reader.open(BytesSource(source([(b"Root", b"1", 1)])), Limits(max_pages=3))
    with pytest.raises(Caj2pdfError) as raised:
        visit_bookmarks(reader, 0, 4, identity, Entries())
    assert (raised.value.kind, raised.value.reason) == (
        ErrorKind.MALFORMED,
        "outline depth: depth limit must be positive",
    )


def test_a_level_equal_to_the_depth_limit_after_a_zero_level_is_no_defect() -> None:
    """outline.rs:226-240: level > max_depth is a depth defect, and the source parent
    is unknown after a zero level; a level-2 entry at depth limit 2 that follows a
    zero-level entry is therefore written at depth 0 without a clamped defect."""
    entries, report = visit(source([(b"Zero", b"1", 0), (b"Child", b"1", 2)]), 2, identity)
    assert entries.triples() == [(0, "Child", 0)]
    assert report.recorded_defects() == [skipped(record_at(0, 304), "level is zero")]
    assert report.defects == 1


def test_a_page_field_with_a_non_digit_is_not_a_decimal_number() -> None:
    """outline.rs:193-196: every byte before the NUL must be an ASCII digit."""
    entries, report = visit(source([(b"Root", b"1:", 1)]), 64, identity)
    assert entries.items == []
    assert report.recorded_defects() == [
        skipped(record_at(0, 280), "page is not a decimal number")
    ]
