"""Obsolete xref epilogue followed by an encoded copy of the CAJ header.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/pdf/input/epilogue.rs`
(MIT licence).  No xref offset is used as an object boundary.  The redundant
suffix must match the original header and end at a pending stream's exact
`/Length` object.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from ...error import U64_MAX, Caj2pdfError
from ...iosrc import read_exact_at
from ..types import MAX_PDF_OBJECTS, is_malformed_pdf
from .index import FreeSlot, InUseSlot, Reader, parse_xref_entry
from .parser import EndObjectTail, ParseError, Syntax, exact_reference, exact_unsigned, is_space

if TYPE_CHECKING:
    from .fragment_scan import Pass

_MAX_EPILOGUE_BYTES = 4096
_MAX_XREF_ENTRIES = 128
_HEADER_COPY_START = 144
_MIN_HEADER_COPY = 128
_MAX_HEADER_COPY = 64 * 1024
_XOR_CYCLE = b"FZHMEI"
_HEX_BYTES = frozenset(b"0123456789abcdefABCDEF")


def end(reader: Reader, scan_pass: Pass, start: int) -> int | None:
    """Return the fragment-relative offset after a verified obsolete CAJ epilogue."""
    remaining = reader.range.length - start
    if remaining < 5 or reader.read_bytes(start, 5) != b"xref\r":
        return None
    count = min(remaining, _MAX_EPILOGUE_BYTES, reader.syntax_limit())
    data = reader.read_bytes(start, count)
    rel_copy = _syntax_end(data)
    if rel_copy is None:
        return None
    copy_start = start + rel_copy
    if reader.source.size() < 24:
        return None
    header = _read_at(reader, 0, 24)
    if header[:4] != b"CAJ\0":
        return None
    table = int.from_bytes(header[20:24], "little")
    if table < _HEADER_COPY_START or table + 12 > reader.range.offset:
        return None
    first_row = _read_at(reader, table, 12)
    body_start = int.from_bytes(first_row[:4], "little")
    if body_start <= table or body_start > reader.range.offset:
        return None
    bound = min(
        table - _HEADER_COPY_START,
        reader.range.length - copy_start,
        _MAX_HEADER_COPY,
    )
    if bound < _MIN_HEADER_COPY:
        return None
    matched = _matched_header(reader, copy_start, bound)
    if matched < _MIN_HEADER_COPY or matched == bound:
        return None
    after_copy = copy_start + matched
    if reader.range.length - after_copy < 2 or reader.read_bytes(after_copy, 2) != b"\r\n":
        return None
    nxt = after_copy + 2
    try:
        head = reader.load_head(nxt, None)
    except Caj2pdfError as exc:
        if is_malformed_pdf(exc):
            return None
        raise
    if head.scalar is None:
        return None
    s0, s1 = head.scalar
    value = exact_unsigned(head.bytes[s0:s1])
    if value is None:
        return None
    if (
        not isinstance(head.tail, EndObjectTail)
        or head.reference.generation != 0
        or head.reference in scan_pass.lengths
        or not any(
            pending.target == head.reference and pending.length == value
            for pending in scan_pass.pending_lengths
        )
    ):
        return None
    current_header = _read_at(reader, 0, 24)
    current_row = _read_at(reader, table, 12)
    if (
        current_header != header
        or current_row != first_row
        or reader.read_bytes(start, len(data)) != data
        or _matched_header(reader, copy_start, matched) != matched
    ):
        raise reader.malformed(start, None, "CAJ epilogue changed while reading")
    return nxt


def _matched_header(reader: Reader, start: int, bound: int) -> int:
    matched = 0
    while matched < bound:
        count = min(bound - matched, 256, reader.limits.io_chunk_bytes)
        original = _read_at(reader, _HEADER_COPY_START + matched, count)
        encoded = reader.read_bytes(start + matched, count)
        equal = 0
        for i in range(count):
            if original[i] != (encoded[i] ^ _XOR_CYCLE[(matched + i + 2) % 6]):
                break
            equal += 1
        matched += equal
        if equal != count:
            break
    return matched


def _read_at(reader: Reader, offset: int, length: int) -> bytes:
    chunk_max = reader.limits.io_chunk_bytes
    if length <= chunk_max:
        return read_exact_at(reader.source, offset, length, reader.limits, reader.cancellation)
    out = bytearray()
    done = 0
    while done < length:
        step = min(length - done, chunk_max)
        out.extend(
            read_exact_at(
                reader.source, offset + done, step, reader.limits, reader.cancellation
            )
        )
        done += step
    return bytes(out)


def _syntax_end(data: bytes) -> int | None:
    syntax = Syntax(data)
    try:
        if not syntax.consume_keyword(b"xref"):
            return None
        previous_end = 0
        total = 0
        while True:
            syntax.skip_space()
            if syntax.consume_keyword(b"trailer"):
                break
            first = syntax.unsigned()
            count = syntax.unsigned()
            sec_end = first + count
            if sec_end > U64_MAX:
                return None
            if total == 0 and first != 0:
                return None
            total += count
            if (
                total > U64_MAX
                or count == 0
                or first < previous_end
                or total > _MAX_XREF_ENTRIES
                or sec_end > MAX_PDF_OBJECTS
            ):
                return None
            syntax.skip_space()
            for index in range(first, sec_end):
                if syntax.pos + 20 > len(data):
                    return None
                entry = parse_xref_entry(data[syntax.pos : syntax.pos + 20])
                if entry is None:
                    return None
                if index == 0:
                    if (
                        total != count
                        or first != 0
                        or count != 1
                        or entry.generation != 65535
                        or not isinstance(entry.kind, FreeSlot)
                    ):
                        return None
                elif not isinstance(entry.kind, InUseSlot) or entry.generation > 1:
                    return None
                syntax.pos += 20
            previous_end = sec_end
        if total == 0:
            return None
        syntax.skip_space()
        entries = syntax.dictionary(0)
        if len(entries) != 5:
            return None

        def _get(name: bytes) -> bytes | None:
            for item in entries:
                if item.name == name:
                    return item.value(data)
            return None

        size_raw = _get(b"Size")
        prev_raw = _get(b"Prev")
        root_raw = _get(b"Root")
        info_raw = _get(b"Info")
        id_raw = _get(b"ID")
        if (
            size_raw is None
            or prev_raw is None
            or root_raw is None
            or info_raw is None
            or id_raw is None
        ):
            return None
        root_ref = exact_reference(root_raw)
        info_ref = exact_reference(info_raw)
        prev_val = exact_unsigned(prev_raw)
        if (
            exact_unsigned(size_raw) != previous_end
            or prev_val is None
            or prev_val == 0
            or root_ref is None
            or root_ref.generation != 0
            or info_ref is None
            or info_ref.generation != 0
            or not _id_pair(id_raw)
        ):
            return None
        syntax.skip_space()
        if not syntax.consume_keyword(b"startxref") or syntax.unsigned() == 0:
            return None
    except ParseError:
        return None
    while syntax.pos < len(data) and is_space(data[syntax.pos]):
        syntax.pos += 1
    if data[syntax.pos : syntax.pos + 6] == b"%%EOF\r":
        return syntax.pos + 6
    return None


def _id_pair(data: bytes) -> bool:
    compact = bytes(b for b in data if not is_space(b))
    if len(compact) != 70 or compact[0] != 91 or compact[69] != 93:  # b'[', b']'
        return False
    for start in (1, 35):
        if compact[start] != 60 or compact[start + 33] != 62:  # b'<', b'>'
            return False
        if not all(b in _HEX_BYTES for b in compact[start + 1 : start + 33]):
            return False
    return True


__all__ = ["end"]
