"""Explicit identity for a measured malformed CAJ tiling-pattern `/Matrix`.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/pdf/input/pattern_matrix.rs`
(MIT licence).  CAJViewer and Poppler use identity for this invalid array.
Ordinary PDF syntax stays strict.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from ...error import U32_MAX, Caj2pdfError, ErrorKind
from ..types import PdfRange
from .fragment_inspect import inspect_head
from .index import Reader
from .parser import (
    ParseError,
    StreamTail,
    Syntax,
    exact_name,
    exact_reference,
    exact_unsigned,
    is_space,
    parse_object_head,
)

if TYPE_CHECKING:
    from .fragment_scan import ScannedObject
    from .recovery import FragmentPatch

_MAX_HEAD_BYTES = 512
_INVALID_NUMBER = b"-5e-006"
_IDENTITY = b"[1 0 0 1 0 0]"
_EXPECTED_MATRIX = (b"0.72", b"0", b"0", b"-0.719999", _INVALID_NUMBER, b"842")
_EXPECTED_BBOX = (b"0", b"0", b"64", b"64")
_EXPECTED_INTS = (
    (b"Length", 45),
    (b"PaintType", 1),
    (b"PatternType", 1),
    (b"TilingType", 1),
    (b"XStep", 64),
    (b"YStep", 64),
)


def candidate(
    reader: Reader,
    start: int,
) -> tuple[ScannedObject, FragmentPatch] | None:
    """Detect and normalize the single measured tiling-pattern Matrix (`pattern_matrix.rs:20`)."""
    from ..fragment import FragmentObject
    from .fragment_scan import ScannedObject
    from .recovery import FragmentPatch

    remaining = reader.range.length - start
    prefix = reader.read_bytes(start, min(remaining, 32))
    syntax = Syntax(prefix)
    try:
        number = syntax.unsigned()
        gen = syntax.unsigned()
        if gen != 0 or number == 0 or number > U32_MAX:
            return None
        syntax.skip_space()
        if not syntax.consume_keyword(b"obj"):
            return None
    except ParseError:
        return None
    syntax.skip_space()
    if prefix[syntax.pos : syntax.pos + 2] != b"<<":
        return None
    raw = reader.read_bytes(start, min(remaining, _MAX_HEAD_BYTES))
    if not raw.startswith(prefix):
        raise reader.malformed(start, None, "pattern header changed while reading")
    token = raw.find(_INVALID_NUMBER)
    if token < 0:
        return None
    begin = raw.rfind(b"[", 0, token)
    if begin < 0:
        return None
    close_rel = raw.find(b"]", token)
    if close_rel < 0:
        return None
    end = close_rel + 1
    if not _array_is(raw[begin:end], _EXPECTED_MATRIX):
        return None
    reader.limits.check_allocation(len(raw) * 3)
    original = raw[begin:end]
    patched = bytearray(raw)
    patched[begin:end] = b" " * (end - begin)
    patched[begin : begin + len(_IDENTITY)] = _IDENTITY
    try:
        head = parse_object_head(bytes(patched))
    except ParseError as exc:
        if exc.issue.limit is not None:
            raise reader.parse_issue(start, None, exc.issue) from None
        return None
    if not isinstance(head.tail, StreamTail):
        return None
    data_start = head.tail.data_start
    dictionary = head.dictionary
    if dictionary is None:
        return None
    matrix = dictionary.entry(b"Matrix")
    if matrix is None:
        return None
    type_raw = dictionary.value(b"Type")
    filter_raw = dictionary.value(b"Filter")
    res_raw = dictionary.value(b"Resources")
    res_ref = exact_reference(res_raw) if res_raw is not None else None
    bbox_raw = dictionary.value(b"BBox")
    if (
        head.reference.generation != 0
        or len(dictionary.entries) != 11
        or head.dictionary_start is None
        or head.dictionary_start + matrix.value_start != begin
        or type_raw is None
        or exact_name(type_raw) != b"Pattern"
        or filter_raw is None
        or exact_name(filter_raw) != b"FlateDecode"
        or res_ref is None
        or res_ref.number == 0
        or res_ref.generation != 0
        or bbox_raw is None
        or not _array_is(bbox_raw, _EXPECTED_BBOX)
    ):
        return None
    for key, expected_val in _EXPECTED_INTS:
        val_raw = dictionary.value(key)
        if val_raw is None or exact_unsigned(val_raw) != expected_val:
            return None
    reader.reject_duplicate_names(dictionary, start, head.reference)
    inspection = inspect_head(head, reader.range, start, reader.limits)
    payload_end = data_start + 45
    if payload_end > remaining:
        return None
    try:
        stream_end = reader.check_stream_tail(start + payload_end, head.reference)
    except Caj2pdfError as exc:
        if exc.kind is ErrorKind.MALFORMED:
            return None
        raise
    checked = bytearray(reader.read_bytes(start, data_start))
    checked[begin:end] = head.bytes[begin:end]
    if bytes(checked) != head.bytes[:data_start]:
        raise reader.malformed(start, head.reference, "pattern header changed after validation")
    if reader.read_bytes(start + begin, len(original)) != original:
        raise reader.malformed(start, head.reference, "pattern Matrix changed after validation")
    patch = FragmentPatch(
        offset=reader.range.offset + start + begin,
        original=original,
        replacement=head.bytes[begin:end],
    )
    return (
        ScannedObject(
            object=FragmentObject(
                reference=head.reference,
                range=PdfRange(
                    offset=reader.range.offset + start,
                    length=stream_end - start,
                ),
            ),
            inspection=inspection,
            inspection_error=None,
        ),
        patch,
    )


def _array_is(value: bytes, expected: tuple[bytes, ...]) -> bool:
    if not (value.startswith(b"[") and value.endswith(b"]")):
        return False
    inner = value[1:-1]
    tokens: list[bytes] = []
    pos = 0
    length = len(inner)
    while pos < length:
        while pos < length and is_space(inner[pos]):
            pos += 1
        if pos >= length:
            break
        start = pos
        while pos < length and not is_space(inner[pos]):
            pos += 1
        tokens.append(inner[start:pos])
    return tuple(tokens) == expected


__all__ = ["candidate"]
