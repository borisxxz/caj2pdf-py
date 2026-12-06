"""Bounded metadata from the measured direct-length Flate `/ObjStm` profile.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/pdf/input/object_stream.rs`
(MIT licence).
"""

from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ...error import Caj2pdfError, ErrorKind, cancelled, limit
from ..types import MAX_PDF_OBJECTS, BoundedCapacity, PdfRef
from .parser import (
    ObjectHead,
    ParseError,
    StreamTail,
    Syntax,
    exact_name,
    exact_reference,
    exact_unsigned,
    parse_object_head,
)

if TYPE_CHECKING:
    from .index import ObjectLocation, PdfIndex, Reader, XrefSlot

_OBJ_STREAM_LINK_BYTES = 40
_COMPRESSED_OBJ_BYTES = 48
_STREAM_NUM_BYTES = 4
_MEMBER_ENTRY_BYTES = 16


@dataclass(frozen=True, slots=True)
class CompressedObject:
    """One synthetic object frame unpacked from an `/ObjStm` (`object_stream.rs:7-13`)."""

    reference: PdfRef
    container: ObjectLocation
    raw: bytes


@dataclass(slots=True)
class ObjectStreamLink:
    """One `/ObjStm` node in an `/Extends` collection (`object_stream.rs:17-22`)."""

    reference: PdfRef
    offset: int
    extends: PdfRef | None
    walk: int = 0


def find_compressed_object(
    items: list[CompressedObject],
    numbers: list[int],
    reference: PdfRef,
) -> CompressedObject | None:
    """Binary search `items` (sorted by `reference.number`) for exact `reference`."""
    pos = bisect_left(numbers, reference.number)
    if pos < len(items) and items[pos].reference == reference:
        return items[pos]
    return None


def record_object_stream_link(
    reader: Reader,
    head: ObjectHead,
    reference: PdfRef,
    offset: int,
    links: list[ObjectStreamLink],
    links_cap: BoundedCapacity,
) -> None:
    """Record `/ObjStm` `/Extends` link metadata (`object_stream.rs:44-88`)."""
    dictionary = head.dictionary
    if dictionary is None:
        return
    type_raw = dictionary.value(b"Type")
    if type_raw is None or exact_name(type_raw) != b"ObjStm":
        return
    if reference.generation != 0 or not isinstance(head.tail, StreamTail):
        raise reader.malformed(offset, reference, "ObjStm must be a generation-zero stream")
    extends_raw = dictionary.value(b"Extends")
    extends: PdfRef | None = None
    if extends_raw is not None:
        target = exact_reference(extends_raw)
        if target is None or target.generation != 0:
            raise reader.malformed(
                offset,
                reference,
                "object stream Extends must be a generation-zero reference",
            )
        extends = target
    try:
        links_cap.push(
            links,
            ObjectStreamLink(reference=reference, offset=offset, extends=extends, walk=0),
            reader.limits.max_allocation_bytes // 8,
            "PDF object stream collections",
        )
    except Caj2pdfError as exc:
        raise reader.locate_limit(offset, reference, exc) from None


def validate_object_stream_collections(reader: Reader, links: list[ObjectStreamLink]) -> None:
    """Verify `/Extends` targets resolve to `/ObjStm` without cycles (`object_stream.rs:90-127`)."""
    numbers = [link.reference.number for link in links]
    for start in range(len(links)):
        marker = start + 1
        current = start
        while True:
            if reader.cancellation.is_cancelled():
                raise cancelled()
            link = links[current]
            if link.walk == marker:
                raise reader.malformed(
                    link.offset,
                    link.reference,
                    "object stream Extends contains a cycle",
                )
            if link.walk != 0:
                break
            link.walk = marker
            target = link.extends
            if target is None:
                break
            pos = bisect_left(numbers, target.number)
            if pos >= len(links) or links[pos].reference.number != target.number:
                raise reader.malformed(
                    link.offset,
                    link.reference,
                    "object stream Extends does not resolve to an ObjStm",
                )
            current = pos


def load_indexed_object(
    reader: Reader,
    at: int,
    reference: PdfRef,
    slots: list[XrefSlot | None],
    index: PdfIndex,
) -> tuple[ObjectHead, ObjectLocation]:
    """Load an indirect object from either unpacked `/ObjStm` or source (`object_stream.rs:129`)."""
    compressed = index.compressed_object(reference)
    if compressed is not None:
        if reader.cancellation.is_cancelled():
            raise cancelled()
        try:
            head = parse_object_head(compressed.raw)
        except ParseError as exc:
            raise reader.parse_issue(at, reference, exc.issue).with_offset(
                reader.absolute(at)
            ) from None
        return (head, compressed.container)
    return reader.load_object(at, reference, slots)


def read_compressed_objects(
    reader: Reader,
    slots: list[XrefSlot | None],
    index: PdfIndex,
) -> None:
    """Inflate and validate every referenced direct-length Flate `/ObjStm`."""
    from .index import CompressedSlot, InUseSlot, check_live_object_end, inflate_pdf_stream

    cap = reader.limits.max_allocation_bytes // 8
    streams: list[int] = []
    streams_cap = BoundedCapacity(_STREAM_NUM_BYTES)
    for position, slot in enumerate(slots):
        if position % 1024 == 0 and reader.cancellation.is_cancelled():
            raise cancelled()
        if slot is not None and isinstance(slot.kind, CompressedSlot):
            try:
                streams_cap.push(streams, slot.kind.stream, cap, "PDF object stream index")
            except Caj2pdfError as exc:
                raise reader.locate_limit(index.xref_offset, None, exc) from None
    unique_streams = sorted(set(streams))
    retained = 0
    compressed_cap = BoundedCapacity(_COMPRESSED_OBJ_BYTES)
    for number in unique_streams:
        reference = PdfRef(number, 0)
        slot = slots[number] if number < len(slots) else None
        if slot is None or slot.generation != 0 or not isinstance(slot.kind, InUseSlot):
            raise reader.malformed(
                index.xref_offset,
                reference,
                "object stream must be a standalone generation-zero object",
            )
        at = slot.kind.offset
        head, location = reader.load_object(at, reference, slots)
        check_live_object_end(reader.range, at, reference, location, index.logical_end)

        def _unsupported(cur_at: int = at, cur_ref: PdfRef = reference) -> Caj2pdfError:
            return reader.problem(
                cur_at,
                cur_ref,
                ErrorKind.UNSUPPORTED_FORMAT,
                "object stream is outside the direct-length Flate profile",
            )

        dictionary = head.dictionary
        if dictionary is None:
            raise _unsupported()
        reader.reject_duplicate_names(dictionary, at, reference)
        if not isinstance(head.tail, StreamTail):
            raise _unsupported()
        data_start = head.tail.data_start
        type_raw = dictionary.value(b"Type")
        filter_raw = dictionary.value(b"Filter")
        if (
            (type_raw is None or exact_name(type_raw) != b"ObjStm")
            or (filter_raw is None or exact_name(filter_raw) != b"FlateDecode")
            or dictionary.value(b"DecodeParms") is not None
            or dictionary.value(b"F") is not None
        ):
            raise _unsupported()
        length_raw = dictionary.value(b"Length")
        length = None if length_raw is None else exact_unsigned(length_raw)
        if length is None:
            raise _unsupported()
        n_raw = dictionary.value(b"N")
        n = None if n_raw is None else exact_unsigned(n_raw)
        if n is None:
            raise reader.malformed(at, reference, "object stream has invalid N")
        first_raw = dictionary.value(b"First")
        first = None if first_raw is None else exact_unsigned(first_raw)
        if first is None:
            raise reader.malformed(at, reference, "object stream has invalid First")
        stream_cap = reader.syntax_limit()
        if n == 0:
            raise reader.malformed(at, reference, "live object stream has no members")
        for resource, lim, attempted in (
            ("PDF object stream members", MAX_PDF_OBJECTS, n),
            ("PDF object stream header bytes", stream_cap, first),
            ("PDF object stream encoded bytes", stream_cap, length),
        ):
            if attempted > lim:
                raise reader.locate_limit(at, reference, limit(resource, lim, attempted))
        data_at = at + data_start
        encoded = reader.read_bytes(data_at, length)
        try:
            decoded = inflate_pdf_stream(
                encoded,
                stream_cap,
                exact=False,
                chunk_bytes=reader.limits.io_chunk_bytes,
                cancellation=reader.cancellation,
            )
        except Caj2pdfError as exc:
            raise reader.locate_limit(at, reference, exc) from None
        if first > len(decoded):
            raise reader.malformed(at, reference, "object stream First exceeds decoded data")
        header = decoded[:first]
        syntax = Syntax(header)
        entries: list[tuple[int, int]] = []
        entries_cap = BoundedCapacity(_MEMBER_ENTRY_BYTES)
        body_len = len(decoded) - len(header)
        for position in range(n):
            if position % 1024 == 0 and reader.cancellation.is_cancelled():
                raise cancelled()
            try:
                member = syntax.unsigned()
                offset = syntax.unsigned()
            except ParseError as exc:
                raise reader.parse_issue(at, reference, exc.issue).with_offset(
                    reader.absolute(at)
                ) from None
            if (
                member == 0
                or member > MAX_PDF_OBJECTS
                or offset >= body_len
                or (position == 0 and offset != 0)
                or (entries and offset <= entries[-1][1])
            ):
                raise reader.malformed(at, reference, "object stream member index is invalid")
            try:
                entries_cap.push(entries, (member, offset), cap, "PDF object stream members")
            except Caj2pdfError as exc:
                raise reader.locate_limit(at, reference, exc) from None
        if not syntax.at_end():
            raise reader.malformed(at, reference, "object stream header has trailing data")
        member_numbers: list[int] = []
        member_numbers_cap = BoundedCapacity(_STREAM_NUM_BYTES)
        for member, _ in entries:
            try:
                member_numbers_cap.push(
                    member_numbers, member, cap, "PDF object stream member numbers"
                )
            except Caj2pdfError as exc:
                raise reader.locate_limit(at, reference, exc) from None
        member_numbers.sort()
        for idx in range(len(member_numbers) - 1):
            if member_numbers[idx] == member_numbers[idx + 1]:
                raise reader.malformed(at, reference, "object stream repeats a member number")

        for position, (member, offset) in enumerate(entries):
            if reader.cancellation.is_cancelled():
                raise cancelled()
            end = first + entries[position + 1][1] if position + 1 < len(entries) else len(decoded)
            body = decoded[first + offset : end]
            val_syntax = Syntax(body)
            try:
                val_syntax.skip_value(0)
            except ParseError as exc:
                raise reader.parse_issue(at, reference, exc.issue).with_offset(
                    reader.absolute(at)
                ) from None
            if not val_syntax.at_end():
                raise reader.malformed(
                    at,
                    reference,
                    "object stream member is not one direct value",
                )
            live_slot = slots[member] if member < len(slots) else None
            if live_slot is None or not isinstance(live_slot.kind, CompressedSlot):
                continue
            if live_slot.kind.stream != number:
                continue
            if live_slot.kind.index != position:
                raise reader.malformed(
                    at,
                    reference,
                    "xref compressed member index disagrees with object stream",
                )
            prefix = f"{member} 0 obj\n".encode("ascii")
            needed = len(prefix) + len(body) + 8
            if needed > stream_cap:
                raise reader.locate_limit(
                    at, reference, limit("PDF object syntax bytes", stream_cap, needed)
                )
            retained += needed
            if retained > cap:
                raise reader.locate_limit(
                    at, reference, limit("PDF compressed metadata bytes", cap, retained)
                )
            synthetic = prefix + body + b"\nendobj\n"
            try:
                compressed_cap.push(
                    index.compressed_objects,
                    CompressedObject(
                        reference=PdfRef(member, 0),
                        container=location,
                        raw=synthetic,
                    ),
                    cap,
                    "PDF compressed metadata index",
                )
            except Caj2pdfError as exc:
                raise reader.locate_limit(at, reference, exc) from None

    index.compressed_objects.sort(key=lambda obj: obj.reference.number)
    index.rebuild_compressed_numbers()
    for number, slot in enumerate(slots):
        if number % 1024 == 0 and reader.cancellation.is_cancelled():
            raise cancelled()
        if (
            slot is not None
            and isinstance(slot.kind, CompressedSlot)
            and index.compressed_object(PdfRef(number, 0)) is None
        ):
            raise reader.malformed(
                index.xref_offset,
                PdfRef(number, 0),
                "xref compressed object has no matching stream member",
            )


__all__ = [
    "CompressedObject",
    "ObjectStreamLink",
    "_OBJ_STREAM_LINK_BYTES",
    "find_compressed_object",
    "load_indexed_object",
    "read_compressed_objects",
    "record_object_stream_link",
    "validate_object_stream_collections",
]
