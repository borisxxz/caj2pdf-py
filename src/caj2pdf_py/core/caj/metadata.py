"""Checked metadata reader for the observed `CAJ\\0` container variant.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/caj/mod.rs` (MIT licence).

The public format observations identify the page count, outline records, and a
second-level pointer to the PDF body. The corpus also contains a twelve-byte
page table at that pointer. Its final offset is only a body *hint*: one
observed file understates the final stream by 25 bytes. Conversion must
validate the PDF objects before using that boundary.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TypeVar, cast

from ..bookmarks import BOOKMARK_RECORD_BYTES, Bookmark, decode_gb18030
from ..error import U32_MAX, Caj2pdfError, UnsupportedFormatError, limit, malformed
from ..iosrc import Cancellation, RangedSource, read_exact_at
from ..limits import Limits

MAGIC = b"CAJ\0"
PAGE_COUNT_OFFSET = 0x10
PAGE_TABLE_POINTER_OFFSET = 0x14
TOC_COUNT_OFFSET = 0x110
TOC_RECORDS_OFFSET = 0x114
TOC_RECORD_BYTES = 308
PAGE_ROW_BYTES = 12
PAGE_TABLE_BATCH_ROWS = 512
PAGE_TABLE_BATCH_BYTES = PAGE_TABLE_BATCH_ROWS * PAGE_ROW_BYTES

# 64-bit Rust `size_of` values used for bounded allocation checks (`caj/mod.rs:78`).
_CAJ_PAGE_ROW_BYTES = 24  # u64 offset + u64 length + u32 page_object_id + 4-byte padding
_PAGE_ORDER_PAIR_BYTES = 8  # (u32, u32)

# Rust `u8::is_ascii_whitespace`: space, tab, LF, FF, CR (excludes VT 0x0B).
_ASCII_WS = b" \t\n\x0c\r"

_T = TypeVar("_T")


@dataclass(frozen=True, slots=True)
class CajPageRow:
    """One page-table entry in the document's intended page order (`caj/mod.rs:34-39`).

    A zero-length entry is valid: its page object can reside in another row's
    bytes. Row boundaries need not coincide with PDF object boundaries.
    """

    offset: int
    length: int
    page_object_id: int


@dataclass(frozen=True, slots=True)
class CajMetadata:
    """Bounded CAJ metadata required to reconstruct the embedded PDF body (`caj/mod.rs:46-53`).

    Header bytes other than the magic and two documented fields, as well as the
    TOC record's two unknown fields, are intentionally left uninterpreted.
    `body_end_hint` comes from the page table and is not a validated PDF end.
    """

    page_count: int
    body_start: int
    body_end_hint: int
    page_rows: list[CajPageRow]
    bookmarks: list[Bookmark]


def _malformed(offset: int, record: int | None, reason: str) -> Caj2pdfError:
    return malformed(offset, reason).in_caj(record)


def _limit(
    offset: int,
    record: int | None,
    resource: str,
    maximum: int,
    attempted: int,
) -> Caj2pdfError:
    return limit(resource, maximum, attempted).with_offset(offset).in_caj(record)


def _check_allocation(
    limits: Limits,
    count: int,
    element_size: int,
    offset: int,
    resource: str,
) -> int:
    attempted = count * element_size
    if attempted > limits.max_allocation_bytes:
        raise _limit(offset, None, resource, limits.max_allocation_bytes, attempted)
    return count


def _reserve_list(count: int, refused: Caj2pdfError) -> list[_T]:
    if count == 0:
        return []
    try:
        reserved = cast("list[_T]", [None] * count)
    except MemoryError as exc:
        raise refused from exc
    reserved.clear()
    return reserved


def _read_field(
    source: RangedSource,
    offset: int,
    length: int,
    record: int | None,
    limits: Limits,
    cancellation: Cancellation,
) -> bytes:
    end = offset + length
    if end > source.size():
        raise _malformed(offset, record, "CAJ field extends beyond source")
    if length <= limits.io_chunk_bytes:
        return read_exact_at(source, offset, length, limits, cancellation)
    buf = bytearray()
    read = 0
    while read < length:
        chunk = min(length - read, limits.io_chunk_bytes)
        buf.extend(read_exact_at(source, offset + read, chunk, limits, cancellation))
        read += chunk
    return bytes(buf)


def _little_u32(data: bytes | memoryview, start: int = 0) -> int:
    return int.from_bytes(data[start : start + 4], "little")


def _little_i32(data: bytes | memoryview, start: int = 0) -> int:
    return int.from_bytes(data[start : start + 4], "little", signed=True)


def _parse_page_number(
    record_bytes: bytes,
    record_offset: int,
    record: int,
    pages: int,
) -> int:
    field = record_bytes[280:292]
    nul = field.find(0)
    raw = field if nul < 0 else field[:nul]
    first: int | None = None
    for idx, byte in enumerate(raw):
        if byte not in _ASCII_WS:
            first = idx
            break
    if first is None:
        raise _malformed(record_offset + 280, record, "empty TOC page number")
    trimmed = raw[first:].rstrip(_ASCII_WS)
    page = 0
    for idx, byte in enumerate(trimmed):
        if not (0x30 <= byte <= 0x39):
            raise _malformed(
                record_offset + 280 + first + idx,
                record,
                "TOC page number is not ASCII decimal",
            )
        page = page * 10 + (byte - 0x30)
        if page > U32_MAX:
            raise _malformed(
                record_offset + 280 + first + idx,
                record,
                "TOC page number overflows",
            )
    if page == 0 or page > pages:
        raise _malformed(
            record_offset + 280,
            record,
            "TOC page number is outside the document",
        )
    return page - 1


def parse_metadata(
    source: RangedSource,
    limits: Limits,
    cancellation: Cancellation,
) -> CajMetadata:
    """Read CAJ page and outline metadata from a seekable source (`caj/mod.rs:175-466`).

    The returned lists are bounded by `limits`; no PDF payload is copied or
    buffered. Unknown header flags are accepted because their meaning has not
    been established by the public format observations.
    """
    limits.validate()

    magic = _read_field(source, 0, 4, None, limits, cancellation)
    if magic != MAGIC:
        raise UnsupportedFormatError()

    page_header = _read_field(source, PAGE_COUNT_OFFSET, 8, None, limits, cancellation)
    raw_page_count = _little_i32(page_header, 0)
    if raw_page_count <= 0:
        raise _malformed(PAGE_COUNT_OFFSET, None, "CAJ page count must be positive")
    page_count = raw_page_count
    if page_count > limits.max_pages:
        raise _limit(
            PAGE_COUNT_OFFSET,
            None,
            "CAJ pages",
            limits.max_pages,
            page_count,
        )
    table_start = _little_u32(page_header, 4)

    toc_count_bytes = _read_field(source, TOC_COUNT_OFFSET, 4, None, limits, cancellation)
    raw_toc_count = _little_i32(toc_count_bytes, 0)
    if raw_toc_count < 0:
        raise _malformed(TOC_COUNT_OFFSET, None, "CAJ TOC count is negative")
    toc_count = raw_toc_count
    if toc_count > limits.max_bookmarks:
        raise _limit(
            TOC_COUNT_OFFSET,
            None,
            "CAJ bookmarks",
            limits.max_bookmarks,
            toc_count,
        )

    toc_end = TOC_RECORDS_OFFSET + toc_count * TOC_RECORD_BYTES
    if toc_end > source.size():
        current_size = source.size()
        avail = max(0, current_size - TOC_RECORDS_OFFSET)
        record = min(avail // TOC_RECORD_BYTES, max(0, toc_count - 1)) + 1
        raise _malformed(current_size, record, "CAJ TOC record is truncated")
    if table_start < toc_end:
        raise _malformed(
            PAGE_TABLE_POINTER_OFFSET,
            None,
            "CAJ page table overlaps the header or TOC",
        )
    table_end = table_start + page_count * PAGE_ROW_BYTES
    if table_end > source.size():
        raise _malformed(
            PAGE_TABLE_POINTER_OFFSET,
            None,
            "CAJ page table extends beyond source",
        )

    page_capacity = _check_allocation(
        limits,
        page_count,
        _CAJ_PAGE_ROW_BYTES,
        PAGE_COUNT_OFFSET,
        "CAJ page metadata",
    )
    page_rows: list[CajPageRow] = _reserve_list(
        page_capacity,
        _malformed(PAGE_COUNT_OFFSET, None, "CAJ page metadata allocation failed"),
    )

    previous_end: int | None = None
    for batch_start in range(0, page_count, PAGE_TABLE_BATCH_ROWS):
        batch_count = min(page_count - batch_start, PAGE_TABLE_BATCH_ROWS)
        batch_offset = table_start + batch_start * PAGE_ROW_BYTES
        batch = _read_field(
            source,
            batch_offset,
            batch_count * PAGE_ROW_BYTES,
            batch_start + 1,
            limits,
            cancellation,
        )
        batch_view = memoryview(batch)
        for local_index in range(batch_count):
            index = batch_start + local_index
            row_offset = table_start + index * PAGE_ROW_BYTES
            record = index + 1
            row_start = local_index * PAGE_ROW_BYTES
            offset = _little_u32(batch_view, row_start)
            length = _little_u32(batch_view, row_start + 4)
            page_object_id = _little_u32(batch_view, row_start + 8)
            if page_object_id == 0:
                raise _malformed(
                    row_offset + 8,
                    record,
                    "CAJ page object number must be positive",
                )
            if previous_end is not None:
                if offset != previous_end:
                    raise _malformed(
                        row_offset,
                        record,
                        "CAJ page spans are not contiguous",
                    )
            elif offset < table_end:
                raise _malformed(
                    row_offset,
                    record,
                    "CAJ PDF body overlaps the page table",
                )
            end = offset + length
            if end > source.size():
                raise _malformed(
                    row_offset + 4,
                    record,
                    "CAJ page span extends beyond source",
                )
            previous_end = end
            page_rows.append(
                CajPageRow(
                    offset=offset,
                    length=length,
                    page_object_id=page_object_id,
                )
            )

    body_start = page_rows[0].offset
    assert previous_end is not None
    body_end_hint = previous_end
    if body_end_hint == body_start:
        raise _malformed(table_start, None, "CAJ PDF body is empty")
    body_length = body_end_hint - body_start
    if body_length > limits.max_input_bytes:
        raise _limit(
            body_start,
            None,
            "CAJ PDF input bytes",
            limits.max_input_bytes,
            body_length,
        )

    order_capacity = _check_allocation(
        limits,
        page_count,
        _PAGE_ORDER_PAIR_BYTES,
        PAGE_COUNT_OFFSET,
        "CAJ page order",
    )
    ordered_ids: list[tuple[int, int]] = _reserve_list(
        order_capacity,
        _malformed(PAGE_COUNT_OFFSET, None, "CAJ page order allocation failed"),
    )
    for index, row in enumerate(page_rows):
        ordered_ids.append((row.page_object_id, index))
    ordered_ids.sort(key=lambda entry: entry[0])
    for i in range(1, len(ordered_ids)):
        if ordered_ids[i - 1][0] == ordered_ids[i][0]:
            duplicate_index = ordered_ids[i][1]
            record = duplicate_index + 1
            raise _malformed(
                table_start + duplicate_index * PAGE_ROW_BYTES + 8,
                record,
                "duplicate CAJ page object number",
            )

    bookmark_capacity = _check_allocation(
        limits,
        toc_count,
        BOOKMARK_RECORD_BYTES,
        TOC_COUNT_OFFSET,
        "CAJ bookmarks",
    )
    bookmarks: list[Bookmark] = _reserve_list(
        bookmark_capacity,
        _malformed(TOC_COUNT_OFFSET, None, "CAJ bookmark allocation failed"),
    )
    previous_level = 0
    for index in range(toc_count):
        record = index + 1
        record_offset = TOC_RECORDS_OFFSET + index * TOC_RECORD_BYTES
        record_bytes = _read_field(
            source,
            record_offset,
            TOC_RECORD_BYTES,
            record,
            limits,
            cancellation,
        )
        nul = record_bytes.find(0, 0, 256)
        title_end = 256 if nul < 0 else nul
        if title_end == 0:
            raise _malformed(record_offset, record, "empty CAJ TOC title")
        title_budget = title_end * 2
        if title_budget > limits.max_allocation_bytes:
            raise _limit(
                record_offset,
                record,
                "CAJ title allocation bytes",
                limits.max_allocation_bytes,
                title_budget,
            )
        decoded = decode_gb18030(record_bytes[:title_end])
        if isinstance(decoded, int):
            raise _malformed(
                record_offset + decoded,
                record,
                "CAJ TOC title is not valid GB18030",
            )
        page_index = _parse_page_number(record_bytes, record_offset, record, page_count)
        raw_level = _little_i32(record_bytes, 304)
        if raw_level <= 0:
            raise _malformed(record_offset + 304, record, "CAJ TOC level must be positive")
        level = raw_level
        if level > previous_level + 1:
            raise _malformed(record_offset + 304, record, "CAJ TOC level skips a parent")
        previous_level = level
        bookmarks.append(Bookmark(depth=level - 1, title=decoded, page_index=page_index))

    return CajMetadata(
        page_count=page_count,
        body_start=body_start,
        body_end_hint=body_end_hint,
        page_rows=page_rows,
        bookmarks=bookmarks,
    )
