"""Measured unused interruptions and incomplete parent nodes for CAJ fragments.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/pdf/input/orphan.rs`
(MIT licence).  Omission always requires a complete-graph proof of absence or
self-contained descendant page values.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from ...error import U32_MAX, U64_MAX, Caj2pdfError
from ...error import cancelled as _cancelled
from ..types import PdfRange, PdfRef, is_malformed_pdf
from .fragment_inspect import PageKind, PagesKind
from .index import Reader
from .parser import (
    EndObjectTail,
    ParseError,
    StreamTail,
    Syntax,
    exact_name,
    exact_reference,
    exact_unsigned,
    media_box,
    reference_array,
)

if TYPE_CHECKING:
    from ..fragment import FragmentObject
    from .fragment_scan import Pass, ScannedObject, StreamFailure

_MAX_HEADER = 256
_MIN_IMAGE_PREFIX = 256
_MAX_IMAGE_PREFIX = 64 * 1024
_MAX_IMAGE_CANDIDATES = 64
_VALID_ROTATES = (0, 90, 180, 270)


def metadata_prefix(
    reader: Reader,
    scan_pass: Pass,
    start: int,
    stream: StreamFailure,
) -> tuple[int, FragmentObject] | None:
    """Match an interrupted XML metadata packet opener followed by a pending Length (`L21-93`)."""
    from ..fragment import FragmentObject

    packet = b"<?xpac\r\n"
    if (
        stream.reference.generation != 0
        or stream.direct is None
        or stream.data_start > _MAX_HEADER
        or stream.length is None
        or stream.length <= len(packet)
    ):
        return None
    head = reader.load_head(start, stream.reference)
    dictionary = head.dictionary
    if dictionary is None:
        return None
    type_raw = dictionary.value(b"Type")
    sub_raw = dictionary.value(b"Subtype")
    len_raw = dictionary.value(b"Length")
    if (
        not isinstance(head.tail, StreamTail)
        or head.tail.data_start != stream.data_start
        or len(dictionary.entries) != 3
        or type_raw is None
        or exact_name(type_raw) != b"Metadata"
        or sub_raw is None
        or exact_name(sub_raw) != b"XML"
        or len_raw is None
        or exact_unsigned(len_raw) != stream.length
    ):
        return None
    prefix_len = stream.data_start + len(packet)
    if prefix_len > reader.range.length - start:
        return None
    raw = reader.read_bytes(start, prefix_len)
    if raw[stream.data_start :] != packet:
        return None
    nxt = start + prefix_len
    try:
        integer = reader.load_head(nxt, None)
    except Caj2pdfError as exc:
        if is_malformed_pdf(exc):
            return None
        raise
    value: int | None = None
    if integer.scalar is not None:
        s0, s1 = integer.scalar
        value = exact_unsigned(integer.bytes[s0:s1])
    if (
        value is None
        or value == 0
        or integer.reference == stream.reference
        or integer.reference.generation != 0
        or not isinstance(integer.tail, EndObjectTail)
        or integer.tail.end > _MAX_HEADER
        or not any(
            pending.target == integer.reference and pending.length == value
            for pending in scan_pass.pending_lengths
        )
    ):
        return None
    if reader.read_bytes(start, prefix_len) != raw:
        raise reader.malformed(
            start,
            stream.reference,
            "unused metadata prefix changed while reading",
        )
    return (
        nxt,
        FragmentObject(
            reference=stream.reference,
            range=PdfRange(offset=reader.range.offset + start, length=prefix_len),
        ),
    )


def parent_opener(
    reader: Reader,
    objects: Sequence[ScannedObject],
    prefix: FragmentObject,
) -> bool:
    """Check whether `prefix` is a measured incomplete parent opener before a Page (`L98-142`)."""
    if prefix.reference.number == 0 or prefix.reference.generation != 0 or prefix.range.length > 64:
        return False
    start = prefix.range.offset - reader.range.offset
    nxt: ScannedObject | None = None
    for item in objects:
        if item.object.range.offset > prefix.range.offset:
            if nxt is None or item.object.range.offset < nxt.object.range.offset:
                nxt = item
    if nxt is None:
        return False
    length = nxt.object.range.offset - prefix.range.offset
    if (
        length > _MAX_HEADER
        or nxt.inspection is None
        or nxt.inspection.is_stream
        or not isinstance(nxt.inspection.kind, PageKind)
    ):
        return False
    raw = reader.read_bytes(start, length)
    number = prefix.reference.number
    if (
        raw != f"{number} 0\r\n".encode("ascii")
        and raw != f"{number} 0 \r\n".encode("ascii")
        and raw != f"{number} 0 obj<<\r\n".encode("ascii")
        and not _child_list_prefix(reader, objects, prefix, raw)
    ):
        return False
    if reader.read_bytes(start, length) != raw:
        raise reader.malformed(
            start,
            prefix.reference,
            "interrupted parent opener changed while reading",
        )
    return True


def independent_leaf(
    reader: Reader,
    scanned: ScannedObject,
    parent: PdfRef,
) -> bool:
    """Verify `scanned` is a self-contained leaf Page with sole parent `parent` (`L147-185`)."""
    insp = scanned.inspection
    assert insp is not None
    if (
        insp.is_stream
        or not isinstance(insp.kind, PageKind)
        or not insp.kind.has_media_box
        or insp.kind.parent != parent
        or sum(1 for r in insp.references if r == parent) != 1
    ):
        return False
    head = reader.load_head(
        scanned.object.range.offset - reader.range.offset,
        scanned.object.reference,
    )
    d = head.dictionary
    if d is None:
        return False
    type_raw = d.value(b"Type")
    parent_raw = d.value(b"Parent")
    mb_raw = d.value(b"MediaBox")
    cb_raw = d.value(b"CropBox")
    rot_raw = d.value(b"Rotate")
    res_raw = d.value(b"Resources")
    return (
        isinstance(head.tail, EndObjectTail)
        and head.tail.end == scanned.object.range.length
        and head.references == insp.references
        and type_raw is not None
        and exact_name(type_raw) == b"Page"
        and parent_raw is not None
        and exact_reference(parent_raw) == parent
        and mb_raw is not None
        and media_box(mb_raw) is not None
        and cb_raw is not None
        and media_box(cb_raw) is not None
        and rot_raw is not None
        and exact_unsigned(rot_raw) in _VALID_ROTATES
        and res_raw is not None
        and (exact_reference(res_raw) is not None or res_raw.startswith(b"<<"))
    )


def _child_list_prefix(
    reader: Reader,
    objects: Sequence[ScannedObject],
    prefix: FragmentObject,
    raw: bytes,
) -> bool:
    if not raw.endswith(b"\r\n"):
        return False
    body = raw[:-2]
    children: list[ScannedObject] = []
    for scanned in objects:
        insp = scanned.inspection
        if (
            insp is not None
            and isinstance(insp.kind, PageKind)
            and insp.kind.parent == prefix.reference
        ):
            if len(children) == 64 or not independent_leaf(reader, scanned, prefix.reference):
                return False
            children.append(scanned)
    count = len(children)
    if count < 2:
        return False
    children.sort(key=lambda s: s.object.range.offset)
    expected = f"{prefix.reference.number} 0 obj<</Count {count}/Kids[".encode("ascii")
    if not body.startswith(expected):
        return False
    digits = body[len(expected) :]
    for child in children[:-1]:
        item = f"{child.object.reference.number} 0 R ".encode("ascii")
        if not digits.startswith(item):
            return False
        digits = digits[len(item) :]
    last = str(children[-1].object.reference.number).encode("ascii")
    return 0 < len(digits) < len(last) and last.startswith(digits)


def independent_child(
    reader: Reader,
    objects: Sequence[ScannedObject],
    scanned: ScannedObject,
    parent: PdfRef,
) -> bool:
    """Admit one complete intermediate Pages node whose direct kids are leaves (`L238-294`)."""
    insp = scanned.inspection
    assert insp is not None
    if not isinstance(insp.kind, PagesKind) or insp.kind.parent is None:
        return independent_leaf(reader, scanned, parent)
    p = insp.kind.parent
    count = insp.kind.count
    kids = insp.kind.kids
    if (
        p != parent
        or insp.is_stream
        or not kids
        or len(kids) > 64
        or count != len(kids)
        or sum(1 for r in insp.references if r == parent) != 1
    ):
        return False
    head = reader.load_head(
        scanned.object.range.offset - reader.range.offset,
        scanned.object.reference,
    )
    d = head.dictionary
    if d is None:
        return False
    type_raw = d.value(b"Type")
    parent_raw = d.value(b"Parent")
    count_raw = d.value(b"Count")
    kids_raw = d.value(b"Kids")
    if (
        not isinstance(head.tail, EndObjectTail)
        or head.tail.end != scanned.object.range.length
        or head.references != insp.references
        or len(d.entries) != 4
        or type_raw is None
        or exact_name(type_raw) != b"Pages"
        or parent_raw is None
        or exact_reference(parent_raw) != parent
        or count_raw is None
        or exact_unsigned(count_raw) != count
        or kids_raw is None
        or reference_array(kids_raw, 64) != kids
    ):
        return False
    seen: set[PdfRef] = set()
    for kid in kids:
        if kid in seen:
            return False
        seen.add(kid)
        child = next((s for s in objects if s.object.reference == kid), None)
        if child is None or not independent_leaf(reader, child, scanned.object.reference):
            return False
    return True


def opener(
    reader: Reader,
    start: int,
    error: Caj2pdfError,
) -> tuple[int, FragmentObject] | None:
    """Match measured unused `<\\r\\n` or `/FlateDecod\\r\\n` openers (`L296-349`)."""
    from ..fragment import FragmentObject

    if error.reason == "invalid PDF hexadecimal string":
        flate = False
    elif error.reason == "expected PDF name":
        flate = True
    else:
        return None
    bound = _MAX_HEADER if flate else 64
    raw = reader.read_bytes(start, min(reader.range.length - start, bound))
    parsed = _flate_declaration_prefix(raw) if flate else _opener_prefix(raw)
    if parsed is None:
        return None
    reference, split = parsed
    nxt = start + split
    try:
        head = reader.load_head(nxt, None)
    except Caj2pdfError as exc:
        if is_malformed_pdf(exc):
            return None
        raise
    if head.reference == reference or head.reference.generation != 0:
        return None
    if flate:
        if not isinstance(head.tail, StreamTail) or head.tail.data_start > _MAX_HEADER:
            return None
    else:
        if not isinstance(head.tail, EndObjectTail) or head.tail.end > _MAX_HEADER:
            return None
    if reader.read_bytes(start, split) != raw[:split]:
        raise reader.malformed(start, reference, "unused opener changed while reading")
    return (
        nxt,
        FragmentObject(
            reference=reference,
            range=PdfRange(offset=reader.range.offset + start, length=split - 2),
        ),
    )


def _opener_prefix(data: bytes) -> tuple[PdfRef, int] | None:
    syntax = Syntax(data)
    try:
        number = syntax.unsigned()
        if number == 0 or number > U32_MAX or syntax.unsigned() != 0:
            return None
        syntax.skip_space()
        if not syntax.consume_keyword(b"obj"):
            return None
    except ParseError:
        return None
    syntax.skip_space()
    if data[syntax.pos : syntax.pos + 3] != b"<\r\n":
        return None
    return (PdfRef(number, 0), syntax.pos + 3)


def _flate_declaration_prefix(data: bytes) -> tuple[PdfRef, int] | None:
    syntax = Syntax(data)
    try:
        number = syntax.unsigned()
        if number == 0 or number > U32_MAX or syntax.unsigned() != 0:
            return None
        syntax.skip_space()
        if not syntax.consume_keyword(b"obj"):
            return None
        syntax.skip_space()
        if not syntax.consume_keyword(b"<<"):
            return None
        syntax.skip_space()
        if not syntax.consume_keyword(b"/Length") or syntax.unsigned() == 0:
            return None
        syntax.skip_space()
        if not syntax.consume_keyword(b"/Filter"):
            return None
    except ParseError:
        return None
    syntax.skip_space()
    suffix = b"/FlateDecod\r\n"
    if not data.startswith(suffix, syntax.pos):
        return None
    return (PdfRef(number, 0), syntax.pos + len(suffix))


def image_prefix(
    reader: Reader,
    scan_pass: Pass,
    start: int,
    stream: StreamFailure,
) -> tuple[int, FragmentObject] | None:
    """Match an interrupted unreferenced DeviceRGB Flate image stream prefix (`L413-584`)."""
    from ..fragment import FragmentObject
    from .recovery import shared_prefix

    length = stream.length
    if (
        length is None
        or stream.direct is not None
        or length <= _MIN_IMAGE_PREFIX
        or not scan_pass.candidates
    ):
        return None
    head = reader.load_head(start, stream.reference)
    if (
        stream.data_start > _MAX_HEADER
        or not isinstance(head.tail, StreamTail)
        or head.tail.data_start != stream.data_start
    ):
        return None
    dictionary = head.dictionary
    if dictionary is None:
        return None
    len_raw = dictionary.value(b"Length")
    len_ref = exact_reference(len_raw) if len_raw is not None else None
    type_raw = dictionary.value(b"Type")
    sub_raw = dictionary.value(b"Subtype")
    flt_raw = dictionary.value(b"Filter")
    cs_raw = dictionary.value(b"ColorSpace")
    bpc_raw = dictionary.value(b"BitsPerComponent")
    name_raw = dictionary.value(b"Name")
    w_raw = dictionary.value(b"Width")
    h_raw = dictionary.value(b"Height")
    w_val = exact_unsigned(w_raw) if w_raw is not None else None
    h_val = exact_unsigned(h_raw) if h_raw is not None else None
    if (
        len_ref is None
        or len_ref.generation != 0
        or scan_pass.lengths.get(len_ref) != length
        or len(dictionary.entries) != 9
        or type_raw is None
        or exact_name(type_raw) != b"XObject"
        or sub_raw is None
        or exact_name(sub_raw) != b"Image"
        or flt_raw is None
        or exact_name(flt_raw) != b"FlateDecode"
        or cs_raw is None
        or exact_name(cs_raw) != b"DeviceRGB"
        or bpc_raw is None
        or exact_unsigned(bpc_raw) != 8
        or name_raw is None
        or exact_name(name_raw) is None
        or w_val is None
        or w_val == 0
        or h_val is None
        or h_val == 0
    ):
        return None

    data_at = start + stream.data_start
    inspected = 0
    found: tuple[int, int, int] | None = None
    for index, cand_entry in enumerate(scan_pass.candidates):
        if reader.cancellation.is_cancelled():
            raise _cancelled()
        cand = cand_entry.object
        if (
            cand.reference == stream.reference
            or cand.reference.generation != 0
            or cand.range.offset <= reader.range.offset + data_at
            or cand.range.length <= length
            or cand.range.length - length > _MAX_HEADER + 96
        ):
            continue
        inspected += 1
        if inspected > _MAX_IMAGE_CANDIDATES:
            return None
        if cand.range.offset < reader.range.offset:
            continue
        at = cand.range.offset - reader.range.offset
        if cand.range.length > max(0, reader.range.length - at):
            continue
        other = reader.load_head(at, cand.reference)
        if not isinstance(other.tail, StreamTail) or other.tail.data_start > _MAX_HEADER:
            continue
        other_data_start = other.tail.data_start
        other_dict = other.dictionary
        if other_dict is None or len(other_dict.entries) != len(dictionary.entries):
            continue
        other_len_raw = other_dict.value(b"Length")
        other_len_ref = exact_reference(other_len_raw) if other_len_raw is not None else None
        if other_len_ref is None or other_len_ref.generation != 0:
            continue
        if any(
            e.name != b"Length" and other_dict.value(e.name) != e.value(dictionary.raw)
            for e in dictionary.entries
        ):
            continue
        other_data = at + other_data_start
        after = other_data + length
        if after > U64_MAX:
            continue
        try:
            end = reader.check_stream_tail(after, cand.reference)
        except Caj2pdfError as exc:
            if is_malformed_pdf(exc):
                continue
            raise
        if end != at + cand.range.length:
            continue
        bound = min(length, _MAX_IMAGE_PREFIX, reader.range.length - data_at)
        matched = shared_prefix(reader, data_at, other_data, bound)
        if matched < _MIN_IMAGE_PREFIX or matched == bound:
            continue
        boundary = data_at + matched
        if reader.range.length - boundary < 2 or reader.read_bytes(boundary, 2) != b"\r\n":
            continue
        nxt = boundary + 2
        try:
            integer = reader.load_head(nxt, None)
        except Caj2pdfError as exc:
            if is_malformed_pdf(exc):
                continue
            raise
        if integer.scalar is None:
            continue
        s0, s1 = integer.scalar
        value = exact_unsigned(integer.bytes[s0:s1])
        if value is None:
            continue
        if (
            not isinstance(integer.tail, EndObjectTail)
            or integer.reference.generation != 0
            or integer.reference in scan_pass.lengths
            or not any(
                p.target == integer.reference and p.length == value
                for p in scan_pass.pending_lengths
            )
        ):
            continue
        if (
            reader.read_bytes(start, stream.data_start) != head.bytes[: stream.data_start]
            or reader.read_bytes(at, other_data_start) != other.bytes[:other_data_start]
            or shared_prefix(reader, data_at, other_data, matched) != matched
        ):
            raise reader.malformed(
                start,
                stream.reference,
                "unused image prefix changed while reading",
            )
        if found is not None:
            return None
        found = (index, nxt, boundary)
    if found is None:
        return None
    best_idx, best_next, best_boundary = found
    scan_pass.candidates[best_idx].used = True
    return (
        best_next,
        FragmentObject(
            reference=stream.reference,
            range=PdfRange(offset=reader.range.offset + start, length=best_boundary - start),
        ),
    )


__all__ = [
    "image_prefix",
    "independent_child",
    "independent_leaf",
    "metadata_prefix",
    "opener",
    "parent_opener",
]
