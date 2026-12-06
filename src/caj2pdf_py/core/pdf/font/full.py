"""Complete TrueType program embedding via bounded ranged reads.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/pdf/font/full.rs` (MIT licence).
"""

from __future__ import annotations

import hashlib
import struct
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ...error import U32_MAX, invalid
from ...iosrc import Cancellation
from ...limits import Limits
from .subset import Measure, SubsetOutput, next_multiple_of_4, too_long

if TYPE_CHECKING:
    from . import OpenTypeFont

# Rust `size_of::<FullTable>()`: `entry: [u8; 16]` + `checksum: u32` + `digest: [u8; 32]`.
_SIZE_OF_FULL_TABLE = 52
_CHECKSUM_MAGIC = 0xB1B0AFBA


@dataclass(frozen=True, slots=True)
class _FullTable:
    entry: bytes
    checksum: int
    digest: bytes


class FullFont:
    """Planned complete TrueType program (standalone bytes or repacked TTC face)."""

    __slots__ = ("_length", "standalone_digest", "tables")

    def __init__(
        self,
        length: int,
        *,
        standalone_digest: bytes | None = None,
        tables: list[_FullTable] | None = None,
    ) -> None:
        self._length = length
        self.standalone_digest = standalone_digest
        self.tables = tables

    def length(self) -> int:
        return self._length


def _same_overlap(at: int, data: bytes, expected_at: int, expected: bytes) -> None:
    from . import CHANGED

    start = max(at, expected_at)
    end = min(at + len(data), expected_at + len(expected))
    if (
        start < end
        and data[start - at : end - at] != expected[start - expected_at : end - expected_at]
    ):
        raise invalid(CHANGED)


def _full_snapshot(font: OpenTypeFont, at: int, data: bytes) -> None:
    from . import METADATA_TAGS, table_span

    _same_overlap(at, data, font.face_base, font.header)
    for index, entry in enumerate(font.directory):
        _same_overlap(at, data, font.face_base + 12 + index * 16, entry)
        tag = entry[:4]
        if tag in METADATA_TAGS:
            slot = METADATA_TAGS.index(tag)
            _same_overlap(at, data, table_span(entry)[0], font.tables[slot])


def _full_copy(
    font: OpenTypeFont,
    offset: int,
    length: int,
    head_adjustment: int | None,
    output: SubsetOutput,
    limits: Limits,
    cancellation: Cancellation,
) -> bytes:
    capacity = min(length, limits.io_chunk_bytes)
    if capacity > 0:
        limits.check_allocation(capacity)
    digest = hashlib.sha256()
    done = 0
    adj_bytes = struct.pack(">I", head_adjustment) if head_adjustment is not None else None
    while done < length:
        count = min(length - done, capacity)
        raw = font.fetch(offset + done, count, limits, cancellation)
        _full_snapshot(font, offset + done, raw)
        digest.update(raw)
        if adj_bytes is not None and done < 12 and done + count > 8:
            patched = bytearray(raw)
            for i, b in enumerate(adj_bytes):
                at = 8 + i
                if done <= at < done + count:
                    patched[at - done] = b
            output.put(bytes(patched))
        else:
            output.put(raw)
        done += count
    return digest.digest()


def plan_full(
    font: OpenTypeFont,
    max_length: int,
    limits: Limits,
    cancellation: Cancellation,
) -> FullFont:
    """Measure and hash a standalone font or collection face without retaining outlines."""
    from . import table_span

    if font.is_cff():
        raise invalid("complete font embedding requires TrueType outlines")
    if not font.collection:
        length = font.source.size()
        too_long(length, max_length)
        digest = _full_copy(font, 0, length, None, Measure(), limits, cancellation)
        return FullFont(length, standalone_digest=digest)

    entries = [entry for entry in font.directory if entry[:4] != b"DSIG"]
    count = len(entries)
    total_length = 12 + 16 * count + sum(next_multiple_of_4(table_span(e)[1]) for e in entries)
    too_long(total_length, min(max_length, U32_MAX))
    limits.check_allocation(count * _SIZE_OF_FULL_TABLE)
    tables: list[_FullTable] = []
    for entry in entries:
        offset, length = table_span(entry)
        measure = Measure()
        head_adj = 0 if entry[:4] == b"head" else None
        digest = _full_copy(font, offset, length, head_adj, measure, limits, cancellation)
        tables.append(_FullTable(entry=entry, checksum=measure.sum, digest=digest))
    return FullFont(total_length, tables=tables)


def write_full(
    font: OpenTypeFont,
    plan: FullFont,
    output: SubsetOutput,
    limits: Limits,
    cancellation: Cancellation,
) -> None:
    """Stream the planned complete font program, verifying source integrity."""
    from . import CHANGED, table_span

    if plan.standalone_digest is not None:
        digest = _full_copy(font, 0, plan.length(), None, output, limits, cancellation)
        if digest != plan.standalone_digest:
            raise invalid(CHANGED)
        return

    assert plan.tables is not None
    tables = plan.tables
    count = len(tables)
    selector = count.bit_length() - 1
    search_range = 16 << selector
    range_shift = 16 * count - search_range
    header = bytearray(12 + 16 * count)
    struct.pack_into(">IHHHH", header, 0, 0x00010000, count, search_range, selector, range_shift)
    offset = len(header)
    total_sum = 0
    for index, table in enumerate(tables):
        at = 12 + index * 16
        length = table_span(table.entry)[1]
        header[at : at + 4] = table.entry[:4]
        struct.pack_into(">III", header, at + 4, table.checksum, offset, length)
        offset += next_multiple_of_4(length)
        total_sum = (total_sum + table.checksum) & 0xFFFFFFFF

    dir_measure = Measure()
    dir_measure.add(header)
    adjustment = (_CHECKSUM_MAGIC - ((total_sum + dir_measure.sum) & 0xFFFFFFFF)) & 0xFFFFFFFF
    output.put(bytes(header))
    for table in tables:
        t_offset, length = table_span(table.entry)
        head_adj = adjustment if table.entry[:4] == b"head" else None
        digest = _full_copy(font, t_offset, length, head_adj, output, limits, cancellation)
        if digest != table.digest:
            raise invalid(CHANGED)
        pad = next_multiple_of_4(length) - length
        if pad:
            output.put(b"\x00" * pad)


__all__ = ["FullFont", "plan_full", "write_full"]
