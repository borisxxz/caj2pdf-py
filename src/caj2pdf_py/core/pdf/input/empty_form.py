"""Measured empty Form serialized inside an equivalent empty Form wrapper.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/pdf/input/empty_form.rs`
(MIT licence).  Covers both the CAJ fragment helper (`candidate`, L21-94) and
the indexed PDF/KDH recovery path (`recover_indexed_empty_form`, L96-326).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from ...error import Caj2pdfError, limit
from ..types import PdfRange, PdfRef, is_malformed_pdf
from .parser import (
    Dictionary,
    ObjectHead,
    ParseError,
    StreamTail,
    Syntax,
    exact_name,
    exact_unsigned,
    is_space,
)

if TYPE_CHECKING:
    from ..fragment import FragmentObject
    from .fragment_scan import StreamFailure
    from .index import ObjectLocation, PdfIndex, Reader, XrefSlot

_MAX_HEAD = 256
_MAX_SPACE = 64
_TAIL_WINDOW = 2 * (2 * _MAX_SPACE + 15) + 1
_NUMBER_CHARS = frozenset(b"0123456789+-.")


@dataclass(frozen=True, slots=True)
class _Geometry:
    bbox: tuple[bytes, bytes, bytes, bytes]
    matrix: tuple[bytes, bytes, bytes, bytes, bytes, bytes]


def candidate(
    reader: Reader,
    start: int,
    stream: StreamFailure,
) -> tuple[FragmentObject, int] | None:
    """Recover an empty Form serialized inside an identical empty Form (`empty_form.rs:21-94`)."""
    from ..fragment import FragmentObject

    if (
        stream.length != 0
        or stream.direct is None
        or stream.reference.generation != 0
        or stream.inspection_error is not None
        or stream.data_start > _MAX_HEAD
    ):
        return None
    outer = _head(reader, start)
    if outer is None:
        return None
    if (
        not isinstance(outer.tail, StreamTail)
        or outer.tail.data_start != stream.data_start
        or outer.reference != stream.reference
    ):
        return None
    prof_a = _profile(outer)
    if prof_a is None:
        return None
    inner_at = start + stream.data_start
    inner = _head(reader, inner_at)
    if inner is None:
        return None
    if not inner.bytes or not (48 <= inner.bytes[0] <= 57):
        return None
    prof_b = _profile(inner)
    if prof_b is None:
        return None
    if inner.reference != outer.reference or prof_a != prof_b:
        return None
    if not isinstance(inner.tail, StreamTail):
        return None
    inner_data_start = inner.tail.data_start
    data_at = inner_at + inner_data_start
    tails = reader.read_bytes(data_at, min(reader.range.length - data_at, _TAIL_WINDOW))
    inner_end = _tail_end(tails, 0)
    if inner_end is None:
        return None
    outer_end = _tail_end(tails, inner_end)
    if outer_end is None:
        return None
    if (
        reader.read_bytes(start, stream.data_start) != outer.bytes[: stream.data_start]
        or reader.read_bytes(inner_at, inner_data_start) != inner.bytes[:inner_data_start]
        or reader.read_bytes(data_at, outer_end) != tails[:outer_end]
    ):
        raise reader.malformed(
            start,
            stream.reference,
            "nested empty Form changed while reading",
        )
    return (
        FragmentObject(
            reference=inner.reference,
            range=PdfRange(
                offset=reader.absolute(inner_at),
                length=inner_data_start + inner_end,
            ),
        ),
        data_at + outer_end,
    )


def _head(reader: Reader, at: int) -> ObjectHead | None:
    from .index import Reader as PdfReader

    bounded_range = PdfRange(
        offset=reader.absolute(at),
        length=min(reader.range.length - at, _MAX_HEAD),
    )
    bounded = PdfReader(reader.source, bounded_range, reader.limits, reader.cancellation)
    try:
        return bounded.load_head(0, None)
    except Caj2pdfError as exc:
        if is_malformed_pdf(exc):
            return None
        raise


def _numbers(dictionary: Dictionary, key: bytes, count: int) -> tuple[bytes, ...] | None:
    raw = dictionary.value(key)
    if raw is None or not (raw.startswith(b"[") and raw.endswith(b"]")):
        return None
    inner = raw[1:-1]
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
            if inner[pos] not in _NUMBER_CHARS:
                return None
            pos += 1
        tokens.append(inner[start:pos])
    if len(tokens) != count:
        return None
    return tuple(tokens)


def _profile(head: ObjectHead) -> _Geometry | None:
    if not isinstance(head.tail, StreamTail) or head.reference.generation != 0:
        return None
    d = head.dictionary
    if d is None or len(d.entries) != 5:
        return None
    type_raw = d.value(b"Type")
    subtype_raw = d.value(b"Subtype")
    len_raw = d.value(b"Length")
    if (
        (type_raw is None or exact_name(type_raw) != b"XObject")
        or (subtype_raw is None or exact_name(subtype_raw) != b"Form")
        or (len_raw is None or exact_unsigned(len_raw) != 0)
    ):
        return None
    bbox = _numbers(d, b"BBox", 4)
    matrix = _numbers(d, b"Matrix", 6)
    if bbox is None or matrix is None:
        return None
    return _Geometry(
        bbox=(bbox[0], bbox[1], bbox[2], bbox[3]),
        matrix=(matrix[0], matrix[1], matrix[2], matrix[3], matrix[4], matrix[5]),
    )


def _tail_end(data: bytes, at: int) -> int | None:
    syntax = Syntax(data)
    syntax.pos = at
    length = len(data)
    for keyword in (b"endstream", b"endobj"):
        start = syntax.pos
        while syntax.pos < length and is_space(data[syntax.pos]):
            syntax.pos += 1
            if syntax.pos - start > _MAX_SPACE:
                return None
        try:
            matched = syntax.consume_keyword(keyword)
        except ParseError:
            return None
        if not matched:
            return None
    return syntax.pos


def trim_decimal_zeros(token: bytes) -> bytes:
    """Normalize only redundant fractional zeros (`empty_form.rs:316-326`)."""
    if b"." in token:
        end = len(token)
        while end > 0 and token[end - 1] == 48:  # b'0'
            end -= 1
        if end > 0 and token[end - 1] == 46:  # b'.'
            end -= 1
        return token[:end]
    return token


def recover_indexed_empty_form(
    reader: Reader,
    at: int,
    reference: PdfRef,
    slots: list[XrefSlot | None],
    index: PdfIndex,
) -> tuple[ObjectHead, ObjectLocation] | None:
    """Recover a measured nested empty Form inside an indexed PDF (`empty_form.rs:177-311`)."""
    from .index import GapPatch, InUseSlot, ObjectLocation

    outer = _head(reader, at)
    if outer is None:
        return None
    geom_a = _profile(outer)
    if geom_a is None or outer.reference != reference:
        return None
    if not isinstance(outer.tail, StreamTail):
        return None
    data_start = outer.tail.data_start
    inner_at = at + data_start
    inner = _head(reader, inner_at)
    if inner is None:
        return None
    geom_b = _profile(inner)
    if geom_b is None:
        return None
    if not inner.bytes or not (48 <= inner.bytes[0] <= 57) or inner.reference == reference:
        return None
    seq_a = (*geom_a.bbox, *geom_a.matrix)
    seq_b = (*geom_b.bbox, *geom_b.matrix)
    if not all(
        trim_decimal_zeros(x) == trim_decimal_zeros(y)
        for x, y in zip(seq_a, seq_b, strict=True)
    ):
        return None
    if not isinstance(inner.tail, StreamTail):
        return None
    inner_data = inner.tail.data_start
    data_at = inner_at + inner_data
    tails = reader.read_bytes(data_at, min(reader.range.length - data_at, _TAIL_WINDOW))
    inner_end = _tail_end(tails, 0)
    if inner_end is None:
        return None
    outer_end = _tail_end(tails, inner_end)
    if outer_end is None:
        return None
    end = data_at + outer_end
    inner_slot = slots[inner.reference.number] if inner.reference.number < len(slots) else None
    if (
        inner_slot is None
        or inner_slot.generation != 0
        or not isinstance(inner_slot.kind, InUseSlot)
        or not (inner_slot.kind.offset < at or inner_slot.kind.offset >= end)
    ):
        return None
    length = end - at
    cap = min(64 * 1024, reader.limits.max_allocation_bytes // 8)
    retained = index.retained_empty_form_bytes + length
    if retained > cap:
        raise reader.locate_limit(
            at,
            reference,
            limit("PDF empty Form proof bytes", cap, retained),
        )
    original = reader.read_bytes(at, length)
    if (
        original[:data_start] != outer.bytes[:data_start]
        or original[data_start : data_start + inner_data] != inner.bytes[:inner_data]
        or original[data_start + inner_data :] != tails[:outer_end]
    ):
        raise reader.malformed(at, reference, "nested empty Form changed while reading")

    assert outer.dictionary is not None
    reader.push_repair_body(
        outer.dictionary,
        reference,
        at,
        lambda _pos, _entry: True,
        b"",
        index,
    )
    suffix = b"\nstream\n\nendstream"
    retained_body = index.retained_repair_bytes + len(suffix)
    body_cap = reader.limits.max_allocation_bytes // 2
    if retained_body > body_cap:
        raise reader.locate_limit(
            at,
            reference,
            limit("PDF repair object bytes", body_cap, retained_body),
        )
    index.repair_objects[-1].body = index.repair_objects[-1].body + suffix
    index.retained_repair_bytes = retained_body
    index.push_empty_form_check(
        GapPatch(offset=at, original=original),
        cap,
        lambda exc: reader.locate_limit(at, reference, exc),
    )
    index.retained_empty_form_bytes = retained
    return (outer, ObjectLocation(offset=at, length=length))


__all__ = ["candidate", "recover_indexed_empty_form", "trim_decimal_zeros"]
