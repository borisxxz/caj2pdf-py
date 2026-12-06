"""Unit tests for CAJ container metadata parsing.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/caj/mod.rs` tests (MIT licence).
"""

from __future__ import annotations

import struct

import pytest

from caj2pdf_py.core import (
    NEVER_CANCEL,
    CajContext,
    CancelAfter,
    LimitExceededError,
    Limits,
    MalformedError,
    OperationCancelledError,
    UnsupportedFormatError,
)
from caj2pdf_py.core.caj import (
    MAGIC,
    PAGE_COUNT_OFFSET,
    PAGE_ROW_BYTES,
    PAGE_TABLE_BATCH_BYTES,
    PAGE_TABLE_BATCH_ROWS,
    PAGE_TABLE_POINTER_OFFSET,
    TOC_COUNT_OFFSET,
    TOC_RECORD_BYTES,
    TOC_RECORDS_OFFSET,
    CajMetadata,
    parse_metadata,
)


class _RecordingSource:
    def __init__(self, data: bytearray, max_transfer: int | None = None) -> None:
        self.data = data
        self.largest_request = 0
        self.read_calls = 0
        self.max_transfer = max_transfer

    def size(self) -> int:
        return len(self.data)

    def read_at(self, offset: int, length: int) -> bytes:
        self.read_calls += 1
        self.largest_request = max(self.largest_request, length)
        cap = length if self.max_transfer is None else min(length, self.max_transfer)
        avail = max(0, len(self.data) - offset)
        take = min(cap, avail)
        if take == 0:
            return b""
        return bytes(self.data[offset : offset + take])


def _sample() -> _RecordingSource:
    first = b"1 0 obj\n<< /Type /Page >>\nendobj\n"
    second = b"2 0 obj\n<< /Type /Page >>\nendobj\n"
    table_start = 0x400
    body_start = table_start + 24
    buf = bytearray(body_start + len(first) + len(second))
    buf[0:4] = MAGIC
    struct.pack_into("<I", buf, PAGE_COUNT_OFFSET, 2)
    struct.pack_into("<I", buf, PAGE_TABLE_POINTER_OFFSET, table_start)
    struct.pack_into("<I", buf, TOC_COUNT_OFFSET, 2)
    buf[TOC_RECORDS_OFFSET : TOC_RECORDS_OFFSET + 5] = b"Intro"
    buf[TOC_RECORDS_OFFSET + 280] = ord("1")
    struct.pack_into("<I", buf, TOC_RECORDS_OFFSET + 304, 1)
    second_toc = TOC_RECORDS_OFFSET + TOC_RECORD_BYTES
    buf[second_toc : second_toc + 3] = b"Sub"
    buf[second_toc + 280] = ord("2")
    struct.pack_into("<I", buf, second_toc + 304, 2)
    struct.pack_into("<III", buf, table_start, body_start, len(first), 1)
    struct.pack_into("<III", buf, table_start + 12, body_start + len(first), len(second), 2)
    buf[body_start : body_start + len(first)] = first
    buf[body_start + len(first) :] = second
    return _RecordingSource(buf)


def _many_pages(page_count: int) -> _RecordingSource:
    table_start = 0x400
    body_start = table_start + page_count * PAGE_ROW_BYTES
    body_end = body_start + 1
    buf = bytearray(body_end)
    buf[0:4] = MAGIC
    struct.pack_into("<I", buf, PAGE_COUNT_OFFSET, page_count)
    struct.pack_into("<I", buf, PAGE_TABLE_POINTER_OFFSET, table_start)
    for index in range(page_count):
        row_start = table_start + index * PAGE_ROW_BYTES
        offset = body_start if index == 0 else body_end
        length = 1 if index == 0 else 0
        struct.pack_into("<III", buf, row_start, offset, length, index + 1)
    return _RecordingSource(buf)


def _parse(source: _RecordingSource, limits: Limits | None = None) -> CajMetadata:
    return parse_metadata(source, limits or Limits(), NEVER_CANCEL)


def test_parses_page_order_and_outline_with_one_byte_reads() -> None:
    source = _sample()
    limits = Limits(io_chunk_bytes=1)
    metadata = _parse(source, limits)
    assert metadata.page_count == 2
    assert metadata.body_start == 0x418
    assert metadata.body_end_hint == source.size()
    assert metadata.page_rows[0].page_object_id == 1
    assert metadata.page_rows[1].page_object_id == 2
    assert metadata.bookmarks[0].title == "Intro"
    assert metadata.bookmarks[1].depth == 1
    assert metadata.bookmarks[1].page_index == 1
    assert source.largest_request == 1


def test_page_table_batches_reduce_ranged_round_trips() -> None:
    page_count = PAGE_TABLE_BATCH_ROWS * 2 + 1
    source = _many_pages(page_count)
    metadata = _parse(source)
    assert metadata.page_count == page_count
    assert len(metadata.page_rows) == page_count
    assert metadata.page_rows[0].page_object_id == 1
    assert metadata.page_rows[-1].page_object_id == page_count
    assert metadata.body_end_hint == source.size()
    # Three fixed header reads and three bounded table batches.
    assert source.read_calls == 6
    assert source.largest_request == PAGE_TABLE_BATCH_BYTES


def test_page_table_batches_handle_short_reads_and_locate_boundary_errors() -> None:
    page_count = PAGE_TABLE_BATCH_ROWS + 1
    limits = Limits(io_chunk_bytes=17)
    source = _many_pages(page_count)
    source.max_transfer = 5
    metadata = _parse(source, limits)
    assert metadata.page_rows[-1].page_object_id == page_count
    assert source.largest_request == limits.io_chunk_bytes
    assert source.read_calls > page_count

    bad = _many_pages(page_count)
    bad.max_transfer = 5
    last_id_offset = 0x400 + (page_count - 1) * PAGE_ROW_BYTES + 8
    bad.data[last_id_offset : last_id_offset + 4] = b"\x00\x00\x00\x00"
    with pytest.raises(MalformedError) as exc_info:
        _parse(bad, limits)
    err = exc_info.value
    assert err.offset == last_id_offset
    assert err.context == CajContext(page_count)
    assert err.reason == "CAJ page object number must be positive"


def test_accepts_zero_length_page_row_and_unknown_header_flags() -> None:
    source = _sample()
    source.data[4:8] = bytes([0, 0, 2, 0])
    table_start = 0x400
    source_size = source.size()
    struct.pack_into("<I", source.data, table_start + 4, source_size - 0x418)
    struct.pack_into("<II", source.data, table_start + 12, source_size, 0)
    metadata = _parse(source)
    assert metadata.page_rows[1].length == 0


def test_decodes_two_and_four_byte_gb18030_titles() -> None:
    source = _sample()
    first = TOC_RECORDS_OFFSET
    source.data[first : first + 5] = bytes([0xD5, 0xAA, 0xD2, 0xAA, 0])
    second = first + TOC_RECORD_BYTES
    source.data[second : second + 5] = bytes([0x94, 0x39, 0xFC, 0x36, 0])
    metadata = _parse(source)
    assert metadata.bookmarks[0].title == "摘要"
    assert metadata.bookmarks[1].title == "😀"


def test_rejects_truncation_overlap_and_discontiguous_rows() -> None:
    short = _sample()
    del short.data[0x114 + 100 :]
    with pytest.raises(MalformedError) as exc_info:
        _parse(short)
    assert exc_info.value.context == CajContext(1)

    overlap = _sample()
    struct.pack_into("<I", overlap.data, 0x14, 0x150)
    with pytest.raises(MalformedError) as exc_info:
        _parse(overlap)
    assert exc_info.value.offset == 0x14
    assert isinstance(exc_info.value.context, CajContext)

    gap = _sample()
    struct.pack_into("<I", gap.data, 0x40C, 0x43A)
    with pytest.raises(MalformedError) as exc_info:
        _parse(gap)
    assert exc_info.value.context == CajContext(2)
    assert exc_info.value.reason == "CAJ page spans are not contiguous"


def test_rejects_duplicate_pages_bad_titles_and_invalid_destinations() -> None:
    duplicate = _sample()
    struct.pack_into("<I", duplicate.data, 0x414, 1)
    with pytest.raises(MalformedError) as exc_info:
        _parse(duplicate)
    assert exc_info.value.context == CajContext(2)
    assert exc_info.value.reason == "duplicate CAJ page object number"

    title = _sample()
    title.data[0x114] = 0x81
    title.data[0x115] = 0
    with pytest.raises(MalformedError) as exc_info:
        _parse(title)
    assert exc_info.value.offset == 0x114
    assert exc_info.value.context == CajContext(1)

    destination = _sample()
    destination.data[0x114 + 280] = ord("3")
    with pytest.raises(MalformedError) as exc_info:
        _parse(destination)
    assert exc_info.value.offset == 0x22C
    assert exc_info.value.context == CajContext(1)


def test_rejects_level_jumps_and_locates_limits() -> None:
    level = _sample()
    second_level = TOC_RECORDS_OFFSET + TOC_RECORD_BYTES + 304
    struct.pack_into("<I", level.data, second_level, 3)
    with pytest.raises(MalformedError) as exc_info:
        _parse(level)
    assert exc_info.value.context == CajContext(2)
    assert exc_info.value.reason == "CAJ TOC level skips a parent"

    pages = _sample()
    with pytest.raises(LimitExceededError) as limit_info:
        _parse(pages, Limits(max_pages=1))
    assert limit_info.value.attempted == 2
    assert limit_info.value.offset == 0x10
    assert isinstance(limit_info.value.context, CajContext)

    allocation = _sample()
    with pytest.raises(LimitExceededError) as limit_info:
        _parse(allocation, Limits(io_chunk_bytes=1, max_allocation_bytes=32))
    assert limit_info.value.resource == "CAJ page metadata"
    assert isinstance(limit_info.value.context, CajContext)


def test_malformed_header_and_page_table_report_the_field_location() -> None:
    wrong_magic = _sample()
    wrong_magic.data[0] = ord("X")
    with pytest.raises(UnsupportedFormatError):
        _parse(wrong_magic)

    for count in (0, -1):
        invalid_count = _sample()
        struct.pack_into("<i", invalid_count.data, 0x10, count)
        with pytest.raises(MalformedError) as exc_info:
            _parse(invalid_count)
        assert exc_info.value.offset == 0x10
        assert isinstance(exc_info.value.context, CajContext)
        assert exc_info.value.reason == "CAJ page count must be positive"

    truncated_table = _sample()
    struct.pack_into("<I", truncated_table.data, 0x14, 0x500)
    with pytest.raises(MalformedError) as exc_info:
        _parse(truncated_table)
    assert exc_info.value.offset == 0x14
    assert isinstance(exc_info.value.context, CajContext)
    assert exc_info.value.reason == "CAJ page table extends beyond source"

    zero_id = _sample()
    zero_id.data[0x408:0x40C] = b"\x00\x00\x00\x00"
    with pytest.raises(MalformedError) as exc_info:
        _parse(zero_id)
    assert exc_info.value.offset == 0x408
    assert exc_info.value.context == CajContext(1)

    overlapping_body = _sample()
    struct.pack_into("<I", overlapping_body.data, 0x400, 0x400)
    with pytest.raises(MalformedError) as exc_info:
        _parse(overlapping_body)
    assert exc_info.value.offset == 0x400
    assert exc_info.value.context == CajContext(1)
    assert exc_info.value.reason == "CAJ PDF body overlaps the page table"

    outside_body = _sample()
    struct.pack_into("<I", outside_body.data, 0x404, 0xFFFFFFFF)
    with pytest.raises(MalformedError) as exc_info:
        _parse(outside_body)
    assert exc_info.value.offset == 0x404
    assert exc_info.value.context == CajContext(1)
    assert exc_info.value.reason == "CAJ page span extends beyond source"

    empty_body = _sample()
    struct.pack_into("<I", empty_body.data, 0x404, 0)
    struct.pack_into("<II", empty_body.data, 0x40C, 0x418, 0)
    with pytest.raises(MalformedError) as exc_info:
        _parse(empty_body)
    assert exc_info.value.offset == 0x400
    assert isinstance(empty_body, _RecordingSource)
    assert isinstance(exc_info.value.context, CajContext)
    assert exc_info.value.reason == "CAJ PDF body is empty"


def test_malformed_toc_numbers_and_levels_report_the_record() -> None:
    negative_count = _sample()
    struct.pack_into("<i", negative_count.data, 0x110, -1)
    with pytest.raises(MalformedError) as exc_info:
        _parse(negative_count)
    assert exc_info.value.offset == 0x110
    assert isinstance(exc_info.value.context, CajContext)
    assert exc_info.value.reason == "CAJ TOC count is negative"

    empty_title = _sample()
    empty_title.data[0x114] = 0
    with pytest.raises(MalformedError) as exc_info:
        _parse(empty_title)
    assert exc_info.value.offset == 0x114
    assert exc_info.value.context == CajContext(1)
    assert exc_info.value.reason == "empty CAJ TOC title"

    empty_page = _sample()
    empty_page.data[0x22C] = ord(" ")
    with pytest.raises(MalformedError) as exc_info:
        _parse(empty_page)
    assert exc_info.value.offset == 0x22C
    assert exc_info.value.context == CajContext(1)
    assert exc_info.value.reason == "empty TOC page number"

    # Vertical tab (0x0B) is NOT Rust ASCII whitespace.
    vtab_page = _sample()
    vtab_page.data[0x22C:0x22E] = b"\x0b1"
    with pytest.raises(MalformedError) as exc_info:
        _parse(vtab_page)
    assert exc_info.value.offset == 0x22C
    assert exc_info.value.context == CajContext(1)
    assert exc_info.value.reason == "TOC page number is not ASCII decimal"

    invalid_digit = _sample()
    invalid_digit.data[0x22C] = ord("a")
    with pytest.raises(MalformedError) as exc_info:
        _parse(invalid_digit)
    assert exc_info.value.offset == 0x22C
    assert exc_info.value.context == CajContext(1)
    assert exc_info.value.reason == "TOC page number is not ASCII decimal"

    number_overflow = _sample()
    number_overflow.data[0x22C:0x238] = b"429496729599"
    with pytest.raises(MalformedError) as exc_info:
        _parse(number_overflow)
    assert exc_info.value.context == CajContext(1)
    assert exc_info.value.reason == "TOC page number overflows"

    zero_level = _sample()
    zero_level.data[0x244:0x248] = b"\x00\x00\x00\x00"
    with pytest.raises(MalformedError) as exc_info:
        _parse(zero_level)
    assert exc_info.value.offset == 0x244
    assert exc_info.value.context == CajContext(1)
    assert exc_info.value.reason == "CAJ TOC level must be positive"


def test_metadata_limits_cover_toc_count_body_length_and_title_expansion() -> None:
    toc_count = _sample()
    with pytest.raises(LimitExceededError) as limit_info:
        _parse(toc_count, Limits(max_bookmarks=1))
    assert limit_info.value.resource == "CAJ bookmarks"
    assert limit_info.value.attempted == 2
    assert limit_info.value.offset == 0x110
    assert isinstance(limit_info.value.context, CajContext)

    body = _sample()
    with pytest.raises(LimitExceededError) as limit_info:
        _parse(body, Limits(io_chunk_bytes=1, max_input_bytes=1))
    assert limit_info.value.resource == "CAJ PDF input bytes"
    assert limit_info.value.offset == 0x418
    assert isinstance(limit_info.value.context, CajContext)

    title = _sample()
    title.data[0x114 : 0x114 + 80] = b"A" * 80
    title.data[0x114 + 80] = 0
    with pytest.raises(LimitExceededError) as limit_info:
        _parse(title, Limits(io_chunk_bytes=1, max_allocation_bytes=100))
    assert limit_info.value.resource == "CAJ title allocation bytes"
    assert limit_info.value.offset == 0x114
    assert limit_info.value.context == CajContext(1)


def test_cancellation_stops_metadata_read() -> None:
    source = _sample()
    with pytest.raises(OperationCancelledError):
        parse_metadata(source, Limits(), CancelAfter.always())
