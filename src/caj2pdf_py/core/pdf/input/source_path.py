"""Recovery for a measured malformed QITE source-file path, never a rendering string.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/pdf/input/source_path.rs`
(MIT licence).
"""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ...error import U32_MAX
from ...error import cancelled as _cancelled
from ...iosrc import Cancellation, RangedSource
from ...limits import Limits
from ..types import PdfRange, PdfRef
from .fragment_inspect import FragmentInspection, inspect_head
from .index import Reader
from .parser import (
    EndObjectTail,
    ParseError,
    Syntax,
    exact_name,
    exact_reference,
    parse_object_head,
)

if TYPE_CHECKING:
    from ..fragment import FragmentObject
    from .fragment_scan import ScannedObject

_MAX_PATH_OBJECT_BYTES = 640
# 64-bit `size_of::<SourcePathRepair>()`: FragmentObject (24) + 2 * Vec<u8> (48) = 72.
_SOURCE_PATH_REPAIR_BYTES = 72
_FULL_CLOSE = b"\xa3\xa9"


@dataclass(slots=True)
class SourcePathRepair:
    """Validated hex-string replacement for an unescaped QITE path (`source_path.rs:15-25`)."""

    object: FragmentObject
    original: bytes
    replacement: bytes

    def retained_bytes(self) -> int:
        return len(self.original) + len(self.replacement) + _SOURCE_PATH_REPAIR_BYTES


def candidate(
    reader: Reader,
    start: int,
) -> tuple[SourcePathRepair, FragmentInspection] | None:
    """Identify the observed unescaped, drive-prefixed single-line path (`L29-89`)."""
    from ..fragment import FragmentObject

    remaining = reader.range.length - start
    prefix = reader.read_bytes(start, min(remaining, 32))
    started = _path_start(prefix)
    if started is None:
        return None
    ref_hint, _ = started
    count = min(remaining, _MAX_PATH_OBJECT_BYTES)
    raw = reader.read_bytes(start, count)
    if not raw.startswith(prefix):
        raise reader.malformed(start, ref_hint, "source path changed while reading")
    span = _path_span(raw)
    if span is None:
        return None
    reference, value_start, close, end = span
    payload = raw[value_start + 1 : close]
    length = end + len(payload)
    reader.limits.check_allocation(count + length)
    try:
        replacement = (
            raw[:value_start]
            + b"<"
            + payload.hex().upper().encode("ascii")
            + b">"
            + raw[close + 1 : end]
        )
    except MemoryError as exc:
        raise reader.limits.allocation_refused("CAJ source path replacement", length) from exc
    try:
        generated = parse_object_head(replacement)
    except ParseError as exc:
        raise reader.parse_issue(start, reference, exc.issue) from None
    inspection = inspect_head(generated, reader.range, start, reader.limits)
    original = reader.read_bytes(start, end)
    if original != raw[:end]:
        raise reader.malformed(start, reference, "source path changed while reading")
    return (
        SourcePathRepair(
            object=FragmentObject(
                reference=reference,
                range=PdfRange(offset=reader.range.offset + start, length=end),
            ),
            original=original,
            replacement=generated.bytes,
        ),
        inspection,
    )


def _path_start(data: bytes) -> tuple[PdfRef, int] | None:
    syntax = Syntax(data)
    try:
        number = syntax.unsigned()
        generation = syntax.unsigned()
        if number == 0 or number > U32_MAX or generation != 0:
            return None
        syntax.skip_space()
        if not syntax.consume_keyword(b"obj"):
            return None
    except ParseError:
        return None
    syntax.skip_space()
    value_start = syntax.pos
    if value_start + 4 > len(data):
        return None
    if (
        data[value_start : value_start + 2] != b"(/"
        or not (65 <= data[value_start + 2] <= 90)
        or data[value_start + 3] != 47
    ):
        return None
    return (PdfRef(number, 0), value_start)


def _path_span(data: bytes) -> tuple[PdfRef, int, int, int] | None:
    started = _path_start(data)
    if started is None:
        return None
    reference, value_start = started
    eol: int | None = None
    for idx in range(value_start, len(data)):
        if data[idx] in (13, 10):
            eol = idx - value_start
            break
    if eol is None or eol == 0:
        return None
    close = value_start + eol - 1
    if data[close] != 41:  # b')'
        return None
    payload = data[value_start + 1 : close]
    open_pos = payload.find(b"(")
    if open_pos < 0:
        return None
    full_close = payload.find(_FULL_CLOSE)
    if full_close < 0:
        return None
    if (
        not payload.endswith(b".pdf")
        or any(b < 32 or b in (41, 92) for b in payload)  # b')', b'\\'
        or payload.count(b"(") != 1
        or _count_windows(payload, _FULL_CLOSE) != 1
        or full_close <= open_pos
    ):
        return None
    syntax = Syntax(data)
    syntax.pos = close + 1
    syntax.skip_space()
    try:
        if not syntax.consume_keyword(b"endobj"):
            return None
    except ParseError:
        return None
    return (reference, value_start, close, syntax.pos)


def _count_windows(data: bytes, needle: bytes) -> int:
    # Distinct bytes in b"\xa3\xa9" mean overlapping windows cannot occur, so count matches.
    return data.count(needle)


def validate(
    source: RangedSource,
    repair: SourcePathRepair,
    objects: Sequence[ScannedObject],
    sorted_page_ids: Sequence[int],
    limits: Limits,
    cancellation: Cancellation,
) -> bool:
    """Require every use to be a retained Page's sole direct `QITE_pageid/F` (`L150-231`)."""
    target = repair.object.reference
    if not any(obj.object == repair.object for obj in objects):
        return False
    uses = 0
    for obj in objects:
        if cancellation.is_cancelled():
            raise _cancelled()
        insp = obj.inspection
        if insp is None:
            continue
        count = sum(1 for r in insp.references if r == target)
        if count == 0:
            continue
        pos = bisect_left(sorted_page_ids, obj.object.reference.number)
        if (
            count != 1
            or pos >= len(sorted_page_ids)
            or sorted_page_ids[pos] != obj.object.reference.number
        ):
            return False
        reader = Reader(source, obj.object.range, limits, cancellation)
        head = reader.load_head(0, obj.object.reference)
        if not isinstance(head.tail, EndObjectTail):
            return False
        rest = reader.skip_space(head.tail.end)
        if rest != obj.object.range.length:
            return False
        dictionary = head.dictionary
        if dictionary is None:
            return False
        reader.reject_duplicate_names(dictionary, 0, obj.object.reference)
        type_raw = dictionary.value(b"Type")
        if (
            type_raw is None
            or exact_name(type_raw) != b"Page"
            or sum(1 for r in head.references if r == target) != 1
        ):
            return False
        qite = dictionary.value(b"QITE_pageid")
        if qite is None:
            return False
        syntax = Syntax(qite)
        try:
            entries = syntax.dictionary(0)
        except ParseError:
            return False
        f_entry = next((e for e in entries if e.name == b"F"), None)
        if f_entry is None:
            return False
        if not syntax.at_end() or exact_reference(f_entry.value(qite)) != target:
            return False
        uses += 1
    if uses == 0:
        return False
    reader = Reader(source, repair.object.range, limits, cancellation)
    if reader.read_bytes(0, len(repair.original)) != repair.original:
        raise reader.malformed(0, target, "source path changed after validation")
    return True


__all__ = ["SourcePathRepair", "candidate", "validate"]
