"""Measured byte-string `/Names/Dests` name trees (ISO 32000-1 §§7.9.6, 12.3.2.3).

Ported from caj2pdf-rust `crates/caj2pdf-core/src/pdf/input/named_destinations.rs`
(MIT licence).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from ...error import Caj2pdfError, ErrorKind, cancelled, limit
from ..types import BoundedCapacity, PdfRef
from .parser import (
    MAX_SYNTAX_DEPTH,
    EndObjectTail,
    ObjectHead,
    ParseError,
    Syntax,
    array_values,
    exact_reference,
    reference_array,
    valid_text_string,
    xyz_destination_page,
)

if TYPE_CHECKING:
    from .index import PdfIndex, Reader, XrefSlot

_NAMED_DEST_BYTES = 32
_STEP_BYTES = 80


@dataclass(frozen=True, slots=True)
class NamedDestination:
    """One validated `/Names/Dests` leaf mapping (`named_destinations.rs:10-13`)."""

    name: bytes
    page: PdfRef


@dataclass(frozen=True, slots=True)
class _VisitStep:
    owner: PdfRef
    depth: int


@dataclass(frozen=True, slots=True)
class _FinishStep:
    owner: PdfRef
    at: int
    first: int
    low: bytes
    high: bytes


_Step = _VisitStep | _FinishStep


def name_bytes_with_capacity(raw: bytes, cap: int) -> tuple[bytes, int] | None:
    """Decode a PDF literal/hex string, returning `(decoded, lexical_len)`."""
    if not valid_text_string(raw):
        return None
    syntax = Syntax(raw)
    syntax.skip_space()
    start = syntax.pos
    syntax.skip_value(0)
    token = raw[start : syntax.pos]
    attempted = len(token)
    if attempted > cap:
        raise limit("PDF destination name bytes", cap, attempted)
    out = bytearray()
    if token[0] == 60:  # b'<'
        high: int | None = None
        for byte in token[1:-1]:
            if 48 <= byte <= 57:
                digit = byte - 48
            elif 97 <= byte <= 102:
                digit = byte - 87
            elif 65 <= byte <= 70:
                digit = byte - 55
            else:
                continue
            if high is not None:
                out.append((high << 4) | digit)
                high = None
            else:
                high = digit
        if high is not None:
            out.append(high << 4)
    else:
        i = 1
        end = len(token) - 1
        while i < end:
            byte = token[i]
            i += 1
            if byte == 92:  # b'\\'
                escaped = token[i]
                i += 1
                if escaped == 110:  # n
                    out.append(10)
                elif escaped == 114:  # r
                    out.append(13)
                elif escaped == 116:  # t
                    out.append(9)
                elif escaped == 98:  # b
                    out.append(8)
                elif escaped == 102:  # f
                    out.append(12)
                elif escaped == 10:  # \n continuation
                    pass
                elif escaped == 13:  # \r or \r\n continuation
                    if i < len(token) and token[i] == 10:
                        i += 1
                elif 48 <= escaped <= 55:  # octal
                    value = escaped - 48
                    for _ in range(2):
                        if i < len(token) and 48 <= token[i] <= 55:
                            value = ((value * 8) + (token[i] - 48)) & 0xFF
                            i += 1
                        else:
                            break
                    out.append(value)
                else:
                    out.append(escaped)
            elif byte == 13:  # bare CR or CRLF normalizes to LF
                out.append(10)
                if i < len(token) and token[i] == 10:
                    i += 1
            else:
                out.append(byte)
    return (bytes(out), attempted)


def name_bytes(raw: bytes, cap: int) -> bytes | None:
    """Decode a PDF byte string bounded by `cap` (`named_destinations.rs:28-105`)."""
    decoded = name_bytes_with_capacity(raw, cap)
    return None if decoded is None else decoded[0]


def _destination_object(
    reader: Reader,
    reference: PdfRef,
    slots: list[XrefSlot | None],
    index: PdfIndex,
    work: list[int],
) -> tuple[ObjectHead, int]:
    location = index.metadata_location(reference)
    head, _ = reader.load_indexed_object(location.offset, reference, slots, index)
    work[0] += len(head.bytes)
    if work[0] > reader.limits.max_allocation_bytes:
        raise (
            limit("PDF destination metadata work", reader.limits.max_allocation_bytes, work[0])
            .with_offset(reader.absolute(location.offset))
            .in_pdf(reference.number, reference.generation)
        )
    if not isinstance(head.tail, EndObjectTail):
        raise reader.malformed(
            location.offset,
            reference,
            "destination metadata must not be a stream",
        )
    return (head, location.offset)


def read_named_destinations(
    reader: Reader,
    slots: list[XrefSlot | None],
    index: PdfIndex,
    page_targets: list[int | None],
) -> list[NamedDestination]:
    """Validate and return sorted `/Names/Dests` entries (`named_destinations.rs:137-400`)."""
    catalog_at = index.metadata_location(index.catalog).offset
    names_raw = index.catalog_dict.value(b"Names")
    reference = None if names_raw is None else exact_reference(names_raw)
    if reference is None:
        raise reader.problem(
            catalog_at,
            index.catalog,
            ErrorKind.UNSUPPORTED_FORMAT,
            "named destinations require an indirect Catalog Names dictionary",
        )
    work = [0]
    head, at = _destination_object(reader, reference, slots, index, work)
    dests_raw = None if head.dictionary is None else head.dictionary.value(b"Dests")
    root = None if dests_raw is None else exact_reference(dests_raw)
    if root is None:
        raise reader.problem(
            at,
            reference,
            ErrorKind.UNSUPPORTED_FORMAT,
            "named destinations require an indirect Dests name tree",
        )
    visited = [False] * len(slots)
    cap = reader.limits.max_allocation_bytes // 8
    names: list[NamedDestination] = []
    names_cap = BoundedCapacity(_NAMED_DEST_BYTES)
    name_bytes_used = 0
    stack: list[_Step] = []
    stack_cap = BoundedCapacity(_STEP_BYTES)

    def _push_stack(step: _Step, loc_at: int, loc_obj: PdfRef) -> None:
        try:
            stack_cap.push(stack, step, cap, "PDF destination tree stack")
        except Caj2pdfError as exc:
            raise reader.locate_limit(loc_at, loc_obj, exc) from None

    _push_stack(_VisitStep(root, 0), at, root)
    while stack:
        if reader.cancellation.is_cancelled():
            raise cancelled()
        step = stack.pop()
        if isinstance(step, _FinishStep):
            if (
                len(names) == step.first
                or names[step.first].name != step.low
                or not names
                or names[-1].name != step.high
            ):
                raise reader.malformed(
                    step.at,
                    step.owner,
                    "destination name-tree Limits disagree with descendants",
                )
            continue
        owner = step.owner
        depth = step.depth
        node_at = index.metadata_location(owner).offset
        if depth > MAX_SYNTAX_DEPTH:
            raise (
                limit("PDF destination tree depth", MAX_SYNTAX_DEPTH, depth)
                .with_offset(reader.absolute(node_at))
                .in_pdf(owner.number, owner.generation)
            )
        if visited[owner.number]:
            raise reader.malformed(
                node_at,
                owner,
                "destination name tree contains a cycle or shared node",
            )
        visited[owner.number] = True
        node_head, _ = _destination_object(reader, owner, slots, index, work)
        dictionary = node_head.dictionary
        if dictionary is None:
            raise reader.malformed(
                node_at,
                owner,
                "destination name-tree node is not a dictionary",
            )
        absolute = reader.absolute(node_at)

        def _bad(cur_at: int = node_at, cur_owner: PdfRef = owner) -> Caj2pdfError:
            return reader.malformed(cur_at, cur_owner, "invalid destination name-tree node")

        kids = dictionary.value(b"Kids")
        values = dictionary.value(b"Names")
        expected_entries = 1 if depth == 0 else 2
        if (
            (kids is not None) == (values is not None)
            or len(dictionary.entries) != expected_entries
        ):
            raise _bad()

        def _decode_name(
            raw: bytes,
            cur_abs: int = absolute,
            cur_owner: PdfRef = owner,
        ) -> bytes:
            nonlocal name_bytes_used
            remaining = max(0, cap - name_bytes_used)
            try:
                decoded = name_bytes_with_capacity(raw, remaining)
            except Caj2pdfError as exc:
                raise (
                    exc.with_offset(cur_abs).in_pdf(cur_owner.number, cur_owner.generation)
                ) from None
            if decoded is None:
                raise _bad()
            value, lexical_cap = decoded
            name_bytes_used += lexical_cap
            if name_bytes_used > cap:
                raise (
                    limit("PDF destination name bytes", cap, name_bytes_used)
                    .with_offset(cur_abs)
                    .in_pdf(cur_owner.number, cur_owner.generation)
                )
            return value

        if depth != 0:
            limits_raw = dictionary.value(b"Limits")
            if limits_raw is None:
                raise _bad()
            try:
                bounds = array_values(limits_raw)
                low_raw = next(bounds)
                low = _decode_name(low_raw)
                high_raw = next(bounds)
                high = _decode_name(high_raw)
                extra = next(bounds, None)
            except (ParseError, StopIteration):
                raise _bad() from None
            if low > high or extra is not None:
                raise _bad()
            _push_stack(_FinishStep(owner, node_at, len(names), low, high), node_at, owner)

        if kids is not None:
            children = reference_array(kids, len(slots))
            if not children:
                raise _bad()
            for child in reversed(children):
                _push_stack(_VisitStep(child, depth + 1), node_at, owner)
        else:
            assert values is not None
            try:
                entries = array_values(values)
            except ParseError:
                raise _bad() from None
            first = len(names)
            while True:
                try:
                    raw_key = next(entries, None)
                    key_err = False
                except ParseError:
                    raw_key = b""
                    key_err = True
                if raw_key is None:
                    break
                if reader.cancellation.is_cancelled():
                    raise cancelled()
                if key_err:
                    raise _bad()
                decoded_name = _decode_name(raw_key)
                if names and names[-1].name >= decoded_name:
                    raise reader.malformed(
                        node_at,
                        owner,
                        "destination names are duplicated or out of order",
                    )
                try:
                    raw_val = next(entries)
                except (ParseError, StopIteration):
                    raise _bad() from None
                target = exact_reference(raw_val)
                if target is None:
                    raise reader.problem(
                        node_at,
                        owner,
                        ErrorKind.UNSUPPORTED_FORMAT,
                        "named destination must be an indirect XYZ array",
                    )
                dest_head, target_at = _destination_object(reader, target, slots, index, work)
                page: PdfRef | None = None
                if dest_head.scalar is not None:
                    s0, s1 = dest_head.scalar
                    page = xyz_destination_page(dest_head.bytes[s0:s1])
                if page is None:
                    raise reader.problem(
                        target_at,
                        target,
                        ErrorKind.UNSUPPORTED_FORMAT,
                        "named destination must be an indirect XYZ array",
                    )
                if page.number >= len(page_targets) or page_targets[page.number] != page.generation:
                    raise reader.malformed(
                        target_at,
                        target,
                        "named destination does not target a page",
                    )
                try:
                    names_cap.push(
                        names,
                        NamedDestination(decoded_name, page),
                        cap,
                        "PDF named destination index",
                    )
                except Caj2pdfError as exc:
                    raise reader.locate_limit(node_at, owner, exc) from None
            if len(names) == first:
                raise reader.malformed(
                    node_at,
                    owner,
                    "destination name-tree leaf is empty",
                )
    return names


__all__ = ["NamedDestination", "name_bytes", "name_bytes_with_capacity", "read_named_destinations"]
