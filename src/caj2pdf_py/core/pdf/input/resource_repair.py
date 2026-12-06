"""Measured duplicate direct opacity resources, resolved through the live xref.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/pdf/input/resource_repair.rs`
(MIT licence).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from ...error import Caj2pdfError, ErrorKind
from ..types import PdfRef, ambiguous_repair
from .parser import EndObjectTail, ObjectHead, ParseError, exact_name, parse_object_head

if TYPE_CHECKING:
    from .index import Reader, XrefSlot

_MAX_OPACITY_OBJECT = 256
_OPACITY_DIGITS = 64


def opacity(value: bytes) -> bytes | None:
    """Parse an exact unit-interval opacity into 1 integer + 64 fraction digits."""
    if value.startswith(b"+"):
        value = value[1:]
    if not value or len(value) > _OPACITY_DIGITS + 2:
        return None
    dot = value.find(b".")
    if dot < 0:
        integer = value
        fraction = b""
    else:
        integer = value[:dot]
        fraction = value[dot + 1 :]
    if (not integer and not fraction) or len(fraction) > _OPACITY_DIGITS:
        return None
    result = bytearray(_OPACITY_DIGITS + 1)
    int_val = 0
    for byte in integer:
        if not (48 <= byte <= 57):
            return None
        int_val = int_val * 10 + (byte - 48)
        if int_val > 1:
            return None
    result[0] = int_val
    for pos, byte in enumerate(fraction):
        if not (48 <= byte <= 57) or (int_val == 1 and byte != 48):
            return None
        result[pos + 1] = byte - 48
    return bytes(result)


def repair_resource_duplicate(
    reader: Reader,
    at: int,
    expected: PdfRef,
    slots: list[XrefSlot | None],
) -> ObjectHead:
    """Normalize a single equivalent duplicate `/Resources/ExtGState` entry."""
    head = reader.load_head_mode(at, expected, resource_repair=True)

    def _failure() -> Caj2pdfError:
        return ambiguous_repair(
            reader.problem(
                at,
                expected,
                ErrorKind.MALFORMED,
                "unproved duplicate ExtGState resource",
            )
        )

    candidate = head.resource_duplicate
    head.resource_duplicate = None
    if candidate is None:
        raise _failure()
    type_raw = None if head.dictionary is None else head.dictionary.value(b"Type")
    if (
        not isinstance(head.tail, EndObjectTail)
        or type_raw is None
        or exact_name(type_raw) != b"Page"
    ):
        raise _failure()
    first = _opacity_resource(reader, candidate.first, slots, at, expected)
    second = _opacity_resource(reader, candidate.second, slots, at, expected)
    if first != second:
        raise _failure()
    patched = bytearray(head.bytes)
    blank_len = candidate.blank_end - candidate.blank_start
    patched[candidate.blank_start : candidate.blank_end] = b" " * blank_len
    try:
        normalized = parse_object_head(bytes(patched))
    except ParseError as exc:
        raise reader.parse_issue(at, expected, exc.issue) from None
    normalized.resource_duplicate = candidate
    return normalized


def _opacity_resource(
    reader: Reader,
    reference: PdfRef,
    slots: list[XrefSlot | None],
    owner_at: int,
    owner: PdfRef,
) -> tuple[bytes, bytes]:
    from .index import InUseSlot

    def _failure() -> Caj2pdfError:
        return ambiguous_repair(
            reader.problem(
                owner_at,
                owner,
                ErrorKind.MALFORMED,
                "unproved duplicate ExtGState target",
            )
        )

    slot = slots[reference.number] if reference.number < len(slots) else None
    if (
        slot is None
        or slot.generation != 0
        or not isinstance(slot.kind, InUseSlot)
        or reference.generation != 0
    ):
        raise _failure()
    offset = slot.kind.offset
    count = min(max(0, reader.range.length - offset), _MAX_OPACITY_OBJECT)
    raw = reader.read_bytes(offset, count)
    try:
        head = parse_object_head(raw)
    except ParseError:
        raise _failure() from None
    if head.reference != reference or not isinstance(head.tail, EndObjectTail):
        raise _failure()
    dictionary = head.dictionary
    if dictionary is None or len(dictionary.entries) != 2:
        raise _failure()
    ca_upper_raw = dictionary.value(b"CA")
    ca_lower_raw = dictionary.value(b"ca")
    ca_upper = None if ca_upper_raw is None else opacity(ca_upper_raw)
    ca_lower = None if ca_lower_raw is None else opacity(ca_lower_raw)
    if ca_upper is None or ca_lower is None:
        raise _failure()
    return (ca_upper, ca_lower)


__all__ = ["opacity", "repair_resource_duplicate"]
