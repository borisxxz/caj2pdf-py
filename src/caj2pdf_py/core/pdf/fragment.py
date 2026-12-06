"""Bounded reconstruction of indexed PDF object fragments.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/pdf/fragment.rs` (MIT licence).

A format handler supplies the exact source span of every indirect object and
the intended page order. This module never infers page order from object
numbers or searches binary stream payloads for PDF delimiters. Each object is
inspected once: a public plan is parsed here, and the CAJ converter passes the
inspection its fragment scan already made.
"""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TypeVar, cast

from ..bookmarks import Bookmark
from ..error import U32_MAX, U64_MAX, Caj2pdfError, ErrorKind, invalid, limit, truncated
from ..error import cancelled as _cancelled
from ..iosrc import (
    ByteCounter,
    ByteSink,
    Cancellation,
    CountingSource,
    RangedSource,
    read_exact_at,
)
from ..limits import Limits
from .append import PdfCopySummary
from .input.fragment_inspect import (
    CatalogKind,
    FragmentInspection,
    FragmentKind,
    PageKind,
    PagesKind,
    PlannedObject,
    finish_planned_object,
    parse_planned_object,
)
from .outline import MAX_OUTLINE_DEPTH, BookmarkView, OutlineItem, write_item, write_root
from .page_walk import PAGE_STEP_BYTES, CountMismatch, PageStep, PageWalk
from .types import MAX_PDF_OBJECTS, PdfRange, PdfRef, ambiguous_repair
from .types import pdf_error as _pdf_error
from .writer import HEADER, _Output, checked_object_number
from .xref import Trailer, write_xref

_OVERREAD = "PDF source reported more bytes than requested"

# 64-bit Rust `size_of` values used for allocation refusal accounting.
_RECORD_BYTES = 72
_OUTLINE_NODE_BYTES = 96
_FRAGMENT_OBJECT_BYTES = 24
_OPT_INSPECTION_BYTES = 176
_OPT_PLANNED_BYTES = 216
_OPT_KIND_BYTES = 48
_PDF_REF_BYTES = 8
_BOOL_BYTES = 1

_T = TypeVar("_T")


@dataclass(frozen=True, slots=True)
class FragmentObject:
    """Complete byte range of one generation-zero indirect object (`fragment.rs:31-35`)."""

    reference: PdfRef
    range: PdfRange


@dataclass(frozen=True, slots=True)
class FragmentPlan:
    """Explicit, validated plan for rebuilding a classic-xref PDF (`fragment.rs:44-49`)."""

    objects: Sequence[FragmentObject]
    pages: Sequence[PdfRef]
    pages_root: PdfRef


@dataclass(slots=True)
class InspectedObject:
    """One planned object with its single structural inspection (`fragment.rs:52-55`)."""

    object: FragmentObject
    inspection: FragmentInspection


@dataclass(slots=True)
class InspectedPlan:
    """A reconstruction plan whose objects were already inspected (`fragment.rs:386-391`)."""

    objects: list[InspectedObject]
    pages: Sequence[PdfRef]
    pages_root: PdfRef
    page_labels: PdfRef | None = None


def append_replacement(suffix: bytearray, base: int, data: bytes) -> PdfRange:
    """Append a generated replacement object to `suffix` after `base` (`fragment.rs:59-74`)."""
    offset = base + len(suffix)
    if offset > U64_MAX:
        raise invalid("PDF replacement object offset overflows")
    try:
        suffix.extend(data)
    except MemoryError as exc:
        raise invalid("PDF replacement object allocation was refused") from exc
    return PdfRange(offset=offset, length=len(data))


@dataclass(slots=True)
class _Record:
    reference: PdfRef
    range: PdfRange
    output_offset: int
    index: int | None
    blank_media_box: tuple[int, int] | None

    @classmethod
    def synthetic(cls, reference: PdfRef) -> _Record:
        return cls(
            reference=reference,
            range=PdfRange(offset=0, length=0),
            output_offset=0,
            index=None,
            blank_media_box=None,
        )


@dataclass(slots=True)
class _OutlineNode:
    item: OutlineItem
    parent_index: int | None


@dataclass(slots=True)
class _ContentEvidence:
    reference: PdfRef
    is_page: bool
    direct_array: bool
    references: list[PdfRef]


@dataclass(slots=True)
class _Inspections:
    objects: list[FragmentInspection | None]
    page_labels: PdfRef | None


def _err(reference: PdfRef | None, offset: int, kind: ErrorKind, reason: str) -> Caj2pdfError:
    obj = None if reference is None else (reference.number, reference.generation)
    return _pdf_error(kind, offset, obj, reason)


def _malformed(reference: PdfRef | None, offset: int, reason: str) -> Caj2pdfError:
    return _err(reference, offset, ErrorKind.MALFORMED, reason)


def _pdf_limit(
    reference: PdfRef | None,
    offset: int,
    resource: str,
    maximum: int,
    attempted: int,
) -> Caj2pdfError:
    err = limit(resource, maximum, attempted).with_offset(offset)
    if reference is None:
        return err.in_pdf(None)
    return err.in_pdf(reference.number, reference.generation)


def _checked_add(left: int, right: int) -> int:
    total = left + right
    if total > U64_MAX:
        raise invalid("PDF arithmetic overflows 64 bits")
    return total


def _reserve_index(count: int, elem_bytes: int, limits: Limits, resource: str) -> list[_T]:
    if count == 0:
        return []
    attempted = min(count * elem_bytes, U64_MAX)
    try:
        reserved = cast("list[_T]", [None] * count)
    except MemoryError as exc:
        raise limits.allocation_refused(resource, attempted) from exc
    reserved.clear()
    return reserved


def _requested_objects(
    object_count: int,
    bookmark_count: int,
    first: FragmentObject | None,
) -> int:
    outline_objects = 0 if bookmark_count == 0 else bookmark_count + 1
    requested = object_count + 2 + outline_objects
    if requested > U64_MAX:
        raise invalid("PDF object count overflows address space")
    offset = 0 if first is None else first.range.offset
    try:
        checked_object_number(requested)
    except Caj2pdfError as exc:
        located = exc.with_offset(offset)
        if first is None:
            raise located.in_pdf(None) from None
        raise located.in_pdf(first.reference.number, first.reference.generation) from None
    return requested


def _checked_reference(reference: PdfRef, offset: int) -> None:
    if reference.number == 0:
        raise _malformed(reference, offset, "object zero cannot be referenced")
    if reference.number > MAX_PDF_OBJECTS:
        raise _pdf_limit(
            reference,
            offset,
            "PDF object number",
            MAX_PDF_OBJECTS,
            reference.number,
        )
    if reference.generation != 0:
        raise _err(
            reference,
            offset,
            ErrorKind.UNSUPPORTED_FORMAT,
            "fragment reconstruction supports generation-zero objects only",
        )


def _object_index(numbers: list[int], reference: PdfRef) -> int | None:
    pos = bisect_left(numbers, reference.number)
    if pos < len(numbers) and numbers[pos] == reference.number:
        return pos
    return None


def _build_outline_nodes(
    bookmarks: Sequence[Bookmark],
    pages: Sequence[PdfRef],
    root: PdfRef,
    limits: Limits,
) -> tuple[list[_OutlineNode], PdfRef, PdfRef]:
    nodes: list[_OutlineNode] = _reserve_index(
        len(bookmarks), _OUTLINE_NODE_BYTES, limits, "PDF outline index allocation"
    )
    stack: list[int | None] = [None] * MAX_OUTLINE_DEPTH
    first_root: PdfRef | None = None
    last_root: int | None = None
    previous_depth = 0
    for index, bookmark in enumerate(bookmarks):
        depth = bookmark.depth
        if depth < 0:
            raise _malformed(None, 0, "bookmark depth skips a parent")
        if depth >= MAX_OUTLINE_DEPTH:
            raise _pdf_limit(
                None,
                0,
                "PDF outline depth",
                MAX_OUTLINE_DEPTH,
                depth + 1,
            )
        if (index == 0 and depth != 0) or (index != 0 and depth > previous_depth + 1):
            raise _malformed(None, 0, "bookmark depth skips a parent")
        if not bookmark.title:
            raise _malformed(None, 0, "bookmark title is empty")
        if not (0 <= bookmark.page_index < len(pages)):
            raise _malformed(None, 0, "bookmark destination is outside the ordered pages")
        page = pages[bookmark.page_index]
        item_number = root.number + index + 1
        if index > U32_MAX or item_number > U32_MAX:
            raise _pdf_limit(root, 0, "PDF object number", MAX_PDF_OBJECTS, U64_MAX)
        reference = PdfRef(item_number, 0)
        _checked_reference(reference, 0)
        if depth == 0:
            parent_index: int | None = None
        else:
            parent_slot = stack[depth - 1]
            if parent_slot is None:
                raise _malformed(None, 0, "bookmark parent is missing")
            parent_index = parent_slot
        if parent_index is not None:
            previous_ref: PdfRef | None = nodes[parent_index].item.last_child
            parent_ref = nodes[parent_index].item.reference
        else:
            previous_ref = None if last_root is None else nodes[last_root].item.reference
            parent_ref = root
        nodes.append(
            _OutlineNode(
                item=OutlineItem(
                    reference=reference,
                    parent=parent_ref,
                    page=page,
                    view=BookmarkView.XYZ,
                    previous=previous_ref,
                ),
                parent_index=parent_index,
            )
        )
        if previous_ref is not None:
            previous_position = previous_ref.number - root.number - 1
            if previous_position < 0:
                raise invalid("PDF outline sibling index overflows")
            nodes[previous_position].item.next = reference
        if parent_index is not None:
            parent_item = nodes[parent_index].item
            if parent_item.first_child is None:
                parent_item.first_child = reference
            parent_item.last_child = reference
        else:
            if first_root is None:
                first_root = reference
            last_root = index
        stack[depth] = index
        previous_depth = depth

    for index in range(len(nodes) - 1, -1, -1):
        parent_idx = nodes[index].parent_index
        if parent_idx is not None:
            subtree = nodes[index].item.descendants + 1
            if subtree > U32_MAX:
                raise invalid("PDF outline descendant count overflows")
            parent_item = nodes[parent_idx].item
            updated = parent_item.descendants + subtree
            if updated > U32_MAX:
                raise invalid("PDF outline descendant count overflows")
            parent_item.descendants = updated

    if first_root is None:
        raise invalid("PDF outline root has no first item")
    if last_root is None:
        raise invalid("PDF outline root has no last item")
    return (nodes, first_root, nodes[last_root].item.reference)


class _SyntheticObjects:
    """Writes synthetic objects and records each output offset (`fragment.rs:337-360`)."""

    def __init__(self, out: _Output, records: list[_Record], numbers: list[int]) -> None:
        self._out = out
        self._records = records
        self._numbers = numbers

    def begin_object(self, reference: PdfRef) -> None:
        index = _object_index(self._numbers, reference)
        if index is None:
            raise invalid("synthetic PDF object was not indexed")
        self._records[index].output_offset = self._out.position
        self._out.write(f"{reference.number} {reference.generation} obj\n".encode("ascii"))

    def write_bytes(self, data: bytes | bytearray | memoryview) -> None:
        self._out.write(data)

    def end_object(self) -> None:
        self._out.write(b"\nendobj\n")


def reconstruct_fragment_with_bookmarks(
    source: RangedSource,
    sink: ByteSink,
    plan: FragmentPlan,
    bookmarks: Sequence[Bookmark],
    limits: Limits,
    cancellation: Cancellation,
) -> PdfCopySummary:
    """Reconstruct one PDF from indexed objects and explicit page order (`fragment.rs:373-382`)."""
    return _reconstruct(source, sink, plan, None, bookmarks, limits, cancellation)


def reconstruct_inspected(
    source: RangedSource,
    sink: ByteSink,
    plan: InspectedPlan,
    bookmarks: Sequence[Bookmark],
    limits: Limits,
    cancellation: Cancellation,
) -> PdfCopySummary:
    """Reconstruct from an `InspectedPlan` without re-parsing objects (`fragment.rs:399-443`)."""
    spans: list[FragmentObject] = _reserve_index(
        len(plan.objects), _FRAGMENT_OBJECT_BYTES, limits, "PDF object index allocation"
    )
    inspections: list[FragmentInspection | None] = _reserve_index(
        len(plan.objects), _OPT_INSPECTION_BYTES, limits, "PDF object index allocation"
    )
    for item in plan.objects:
        spans.append(item.object)
        inspections.append(item.inspection)
    fragment_plan = FragmentPlan(
        objects=spans,
        pages=plan.pages,
        pages_root=plan.pages_root,
    )
    given = _Inspections(objects=inspections, page_labels=plan.page_labels)
    return _reconstruct(source, sink, fragment_plan, given, bookmarks, limits, cancellation)


def _reconstruct(
    source: RangedSource,
    sink: ByteSink,
    plan: FragmentPlan,
    given: _Inspections | None,
    bookmarks: Sequence[Bookmark],
    limits: Limits,
    cancellation: Cancellation,
) -> PdfCopySummary:
    counter = ByteCounter(0)
    counted = CountingSource(source, counter).rejecting_overread(_OVERREAD)
    limits.validate()
    if len(bookmarks) > limits.max_bookmarks:
        raise _pdf_limit(None, 0, "bookmarks", limits.max_bookmarks, len(bookmarks))
    bookmark_count = len(bookmarks)
    if len(plan.pages) > limits.max_pages:
        first = plan.pages[0] if plan.pages else None
        offset = 0
        if first is not None:
            for obj in plan.objects:
                if obj.reference == first:
                    offset = obj.range.offset
                    break
        raise _pdf_limit(first, offset, "pages", limits.max_pages, len(plan.pages))
    page_count = len(plan.pages)
    if page_count == 0:
        raise _malformed(None, 0, "fragment has no pages")
    _checked_reference(plan.pages_root, 0)
    if cancellation.is_cancelled():
        raise _cancelled()

    first_obj = plan.objects[0] if plan.objects else None
    requested = _requested_objects(len(plan.objects), len(bookmarks), first_obj)
    records = _index_spans(counted.size(), plan.objects, requested, limits)
    numbers = [rec.reference.number for rec in records]
    for page in plan.pages:
        _checked_reference(page, 0)
        if _object_index(numbers, page) is None:
            raise _malformed(page, 0, "ordered page object is missing")

    sorted_pages: list[PdfRef] = _reserve_index(
        len(plan.pages), _PDF_REF_BYTES, limits, "PDF page index allocation"
    )
    sorted_pages.extend(plan.pages)
    sorted_pages.sort()
    for i in range(1, len(sorted_pages)):
        if sorted_pages[i - 1] == sorted_pages[i]:
            raise ambiguous_repair(
                _malformed(sorted_pages[i], 0, "ordered page object is repeated")
            )

    synthetic_pages = _object_index(numbers, plan.pages_root) is None
    largest = (
        max(records[-1].reference.number, plan.pages_root.number)
        if records
        else plan.pages_root.number
    )
    catalog = PdfRef(largest + 1, 0)
    _checked_reference(catalog, 0)
    if synthetic_pages:
        records.append(_Record.synthetic(plan.pages_root))
    records.append(_Record.synthetic(catalog))
    records.sort(key=lambda rec: rec.reference.number)
    numbers = [rec.reference.number for rec in records]

    page_labels = None if given is None else given.page_labels
    if page_labels is not None:
        _checked_reference(page_labels, 0)
        label_idx = _object_index(numbers, page_labels)
        if label_idx is None or records[label_idx].range.length == 0:
            raise _malformed(page_labels, 0, "retained page-label tree is missing")

    _validate_fragment_structure(
        counted,
        plan,
        None if given is None else given.objects,
        records,
        numbers,
        sorted_pages,
        limits,
        cancellation,
    )
    del sorted_pages

    outline: tuple[PdfRef, list[_OutlineNode], PdfRef, PdfRef] | None
    if not bookmarks:
        outline = None
    else:
        if not records:
            raise invalid("fragment has no PDF objects")
        root = PdfRef(records[-1].reference.number + 1, 0)
        _checked_reference(root, 0)
        nodes, first_ref, last_ref = _build_outline_nodes(bookmarks, plan.pages, root, limits)
        records.append(_Record.synthetic(root))
        for node in nodes:
            records.append(_Record.synthetic(node.item.reference))
        records.sort(key=lambda rec: rec.reference.number)
        numbers = [rec.reference.number for rec in records]
        outline = (root, nodes, first_ref, last_ref)

    pages_prefix = (
        f"{plan.pages_root.number} 0 obj\n<< /Type /Pages /Count {page_count} /Kids [".encode(
            "ascii"
        )
        if synthetic_pages
        else None
    )
    pages_suffix = b"] >>\nendobj\n"
    catalog_parts = [
        f"{catalog.number} 0 obj\n<< /Type /Catalog /Pages {plan.pages_root.number} 0 R"
    ]
    if outline is not None:
        catalog_parts.append(f" /Outlines {outline[0].number} 0 R")
    if page_labels is not None:
        catalog_parts.append(f" /PageLabels {page_labels.number} 0 R")
    catalog_parts.append(" >>\nendobj\n")
    catalog_bytes = "".join(catalog_parts).encode("ascii")

    chunk_size = limits.io_chunk_bytes
    out = _Output(sink, limits, cancellation)
    out.write(HEADER)
    for record in records:
        if record.range.length != 0:
            record.output_offset = out.position
            _copy_object(counted, out, record, chunk_size)
            out.write(b"\n")
    if pages_prefix is not None:
        root_idx = _object_index(numbers, plan.pages_root)
        if root_idx is None:
            raise invalid("synthetic page tree root was not indexed")
        records[root_idx].output_offset = out.position
        out.write(pages_prefix)
        kid_buf = bytearray()
        for page in plan.pages:
            ref_bytes = f"{page.number} 0 R ".encode("ascii")
            if len(ref_bytes) > chunk_size:
                out.write(kid_buf)
                kid_buf.clear()
                out.write(ref_bytes)
                continue
            if len(kid_buf) + len(ref_bytes) > chunk_size:
                out.write(kid_buf)
                kid_buf.clear()
            kid_buf.extend(ref_bytes)
        out.write(kid_buf)
        out.write(pages_suffix)

    cat_idx = _object_index(numbers, catalog)
    if cat_idx is None:
        raise invalid("synthetic catalog was not indexed")
    records[cat_idx].output_offset = out.position
    out.write(catalog_bytes)

    if outline is not None:
        outline_root, nodes, first_ref, last_ref = outline
        objects_sink = _SyntheticObjects(out, records, numbers)
        write_root(objects_sink, outline_root, first_ref, last_ref, bookmark_count)
        for bookmark, node in zip(bookmarks, nodes, strict=True):
            write_item(objects_sink, node.item, bookmark.title)

    if not records:
        raise invalid("fragment has no PDF objects")
    largest_num = records[-1].reference.number
    trailer = Trailer(size=largest_num + 1, root=catalog)
    entries = [(rec.reference, rec.output_offset) for rec in records]
    write_xref(out.write, entries, trailer, out.position, dense=True)
    out.flush()
    return PdfCopySummary(
        input_bytes_read=counter.value,
        output_bytes_written=out.position,
        pages_converted=page_count,
        bookmarks_written=bookmark_count,
    )


def _index_spans(
    source_size: int,
    objects: Sequence[FragmentObject],
    requested: int,
    limits: Limits,
) -> list[_Record]:
    records: list[_Record] = _reserve_index(
        requested, _RECORD_BYTES, limits, "PDF object index allocation"
    )
    fragment_bytes = 0
    for index, fragment in enumerate(objects):
        _checked_reference(fragment.reference, fragment.range.offset)
        if fragment.range.length == 0:
            raise _malformed(
                fragment.reference,
                fragment.range.offset,
                "indirect object span is empty",
            )
        end = fragment.range.end()
        if end is None:
            raise _malformed(
                fragment.reference,
                fragment.range.offset,
                "indirect object span overflows 64-bit offset",
            )
        if end > source_size:
            raise truncated(
                fragment.range.offset,
                fragment.range.length,
                max(0, source_size - fragment.range.offset),
            )
        fragment_bytes += fragment.range.length
        if fragment_bytes > U64_MAX:
            raise _pdf_limit(
                fragment.reference,
                fragment.range.offset,
                "input bytes",
                limits.max_input_bytes,
                U64_MAX,
            )
        if fragment_bytes > limits.max_input_bytes:
            raise _pdf_limit(
                fragment.reference,
                fragment.range.offset,
                "input bytes",
                limits.max_input_bytes,
                fragment_bytes,
            )
        records.append(
            _Record(
                reference=fragment.reference,
                range=fragment.range,
                output_offset=0,
                index=index,
                blank_media_box=None,
            )
        )
    records.sort(key=lambda rec: rec.range.offset)
    for i in range(1, len(records)):
        previous_end = records[i - 1].range.offset + records[i - 1].range.length
        if previous_end > records[i].range.offset:
            raise ambiguous_repair(
                _malformed(
                    records[i].reference,
                    records[i].range.offset,
                    "indirect object spans overlap",
                )
            )
    records.sort(key=lambda rec: rec.reference.number)
    for i in range(1, len(records)):
        if records[i - 1].reference.number == records[i].reference.number:
            raise ambiguous_repair(
                _malformed(
                    records[i].reference,
                    records[i].range.offset,
                    "duplicate indirect object number",
                )
            )
    return records


def _copy_object(
    source: RangedSource,
    out: _Output,
    record: _Record,
    chunk_size: int,
) -> None:
    span = record.range
    copied = 0
    blank = record.blank_media_box
    while copied < span.length:
        length = min(span.length - copied, chunk_size)
        offset = _checked_add(span.offset, copied)
        data = read_exact_at(source, offset, length, out.limits, out.cancellation)
        if blank is not None:
            first, last = blank
            begin = max(first, copied)
            end = min(last, copied + length)
            if begin < end:
                patched = bytearray(data)
                rel_start = begin - copied
                rel_end = end - copied
                patched[rel_start:rel_end] = b" " * (rel_end - rel_start)
                out.write(patched)
            else:
                out.write(data)
        else:
            out.write(data)
        copied += length


def _parse_records(
    source: RangedSource,
    records: list[_Record],
    limits: Limits,
    cancellation: Cancellation,
) -> list[PlannedObject | None]:
    planned: list[PlannedObject | None] = _reserve_index(
        len(records), _OPT_PLANNED_BYTES, limits, "PDF scalar index allocation"
    )
    for record in records:
        if record.range.length == 0:
            planned.append(None)
        else:
            planned.append(
                parse_planned_object(
                    source,
                    record.range,
                    record.reference,
                    limits,
                    cancellation,
                )
            )
    return planned


def _validate_fragment_structure(
    source: RangedSource,
    plan: FragmentPlan,
    given: list[FragmentInspection | None] | None,
    records: list[_Record],
    numbers: list[int],
    sorted_pages: list[PdfRef],
    limits: Limits,
    cancellation: Cancellation,
) -> None:
    planned: list[PlannedObject | None] = (
        [] if given is not None else _parse_records(source, records, limits, cancellation)
    )
    scalars: list[int | None] = [
        None if item is None else item.scalar for item in planned
    ]
    kinds: list[FragmentKind | None] = _reserve_index(
        len(records), _OPT_KIND_BYTES, limits, "PDF structure index allocation"
    )
    stream_flags: list[bool] = _reserve_index(
        len(records), _BOOL_BYTES, limits, "PDF stream index allocation"
    )
    content_evidence: list[_ContentEvidence] = []
    destination_count = 0

    def _resolve_length(reference: PdfRef) -> int | None:
        idx = _object_index(numbers, reference)
        if idx is not None and records[idx].reference == reference:
            return scalars[idx]
        return None

    for position, record in enumerate(records):
        inspection: FragmentInspection | None
        if record.index is None:
            inspection = None
        elif given is not None:
            inspection = given[record.index]
            given[record.index] = None
        else:
            item = planned[position]
            planned[position] = None
            if item is None:
                raise invalid("planned PDF object was not parsed")
            inspection = finish_planned_object(
                source,
                record.range,
                record.reference,
                item,
                limits,
                cancellation,
                _resolve_length,
            )

        if inspection is None:
            stream_flags.append(False)
            kinds.append(None)
            continue

        if inspection.blank_media_box is not None:
            first, last = inspection.blank_media_box
            if first >= last or last > record.range.length:
                raise _malformed(
                    record.reference,
                    record.range.offset,
                    "page box repair exceeds object span",
                )
            record.blank_media_box = (first, last)

        assert inspection.reference == record.reference
        if inspection.max_referenced_object > MAX_PDF_OBJECTS:
            raise _err(
                record.reference,
                record.range.offset,
                ErrorKind.UNSUPPORTED_FORMAT,
                "indirect reference exceeds the supported PDF profile",
            )
        for reference in inspection.references:
            _checked_reference(reference, record.range.offset)
            if _object_index(numbers, reference) is None:
                raise _malformed(
                    record.reference,
                    record.range.offset,
                    "indirect reference targets a missing object",
                )
        if inspection.destination is not None:
            dest = inspection.destination
            _checked_reference(dest, record.range.offset)
            dest_pos = bisect_left(sorted_pages, dest)
            if dest_pos >= len(sorted_pages) or sorted_pages[dest_pos] != dest:
                raise _malformed(
                    record.reference,
                    record.range.offset,
                    "outline destination does not target an ordered Page object",
                )
            destination_count += 1
            if destination_count > limits.max_bookmarks:
                raise _pdf_limit(
                    record.reference,
                    record.range.offset,
                    "bookmarks",
                    limits.max_bookmarks,
                    destination_count,
                )
        if inspection.contents is not None:
            content_evidence.append(
                _ContentEvidence(
                    reference=record.reference,
                    is_page=True,
                    direct_array=inspection.contents_is_direct_array,
                    references=inspection.contents,
                )
            )
        if inspection.scalar_reference_array is not None:
            content_evidence.append(
                _ContentEvidence(
                    reference=record.reference,
                    is_page=False,
                    direct_array=False,
                    references=inspection.scalar_reference_array,
                )
            )
        stream_flags.append(inspection.is_stream)
        kinds.append(inspection.kind)

    planned.clear()
    _validate_fragment_contents(records, numbers, stream_flags, content_evidence)

    found_pages = 0
    for index, kind in enumerate(kinds):
        if isinstance(kind, PageKind):
            found_pages += 1
        elif isinstance(kind, CatalogKind):
            raise ambiguous_repair(
                _malformed(
                    records[index].reference,
                    records[index].range.offset,
                    "unselected catalog object is present",
                )
            )
    if found_pages != len(plan.pages):
        raise ambiguous_repair(
            _malformed(None, 0, "supplied page objects do not match explicit page order")
        )
    root_index = _object_index(numbers, plan.pages_root)
    if root_index is None:
        raise _malformed(plan.pages_root, 0, "page tree root is missing from the repair index")
    if records[root_index].range.length == 0:
        for index, kind in enumerate(kinds):
            if isinstance(kind, PageKind):
                if kind.parent != plan.pages_root:
                    raise ambiguous_repair(
                        _malformed(
                            records[index].reference,
                            records[index].range.offset,
                            "page parent differs from the missing root",
                        )
                    )
                if not kind.has_media_box:
                    raise _malformed(
                        records[index].reference,
                        records[index].range.offset,
                        "Page has no MediaBox and the synthesized root cannot provide one",
                    )
            elif isinstance(kind, PagesKind):
                raise ambiguous_repair(
                    _malformed(
                        records[index].reference,
                        records[index].range.offset,
                        "missing page root cannot be synthesized around nested Pages nodes",
                    )
                )
        for page in plan.pages:
            idx = _object_index(numbers, page)
            if idx is None:
                raise _malformed(page, 0, "ordered page object is missing")
            if not isinstance(kinds[idx], PageKind):
                raise _malformed(
                    page,
                    records[idx].range.offset,
                    "ordered page reference is not a Page object",
                )
    else:
        _validate_existing_page_tree(plan, records, numbers, kinds, limits)


def _validate_fragment_contents(
    records: list[_Record],
    numbers: list[int],
    stream_flags: list[bool],
    evidence: list[_ContentEvidence],
) -> None:
    evidence_numbers = [item.reference.number for item in evidence]
    validated_arrays = [False] * len(evidence)
    for item in evidence:
        if not item.is_page:
            continue
        page_index = _object_index(numbers, item.reference)
        if page_index is None:
            raise invalid("validated Page content evidence is absent from the object index")
        page_offset = records[page_index].range.offset
        if item.direct_array:
            for ref in item.references:
                _require_content_stream(numbers, stream_flags, ref, item.reference, page_offset)
            continue
        if not item.references:
            raise _malformed(
                item.reference, page_offset, "Page Contents lacks an indirect target"
            )
        target = item.references[0]
        target_index = _object_index(numbers, target)
        if target_index is None:
            raise _malformed(
                item.reference, page_offset, "Page Contents targets a missing object"
            )
        if stream_flags[target_index]:
            continue
        arr_pos = bisect_left(evidence_numbers, target.number)
        if (
            arr_pos >= len(evidence)
            or evidence[arr_pos].reference.number != target.number
            or evidence[arr_pos].is_page
        ):
            raise _malformed(
                item.reference,
                page_offset,
                "Page Contents target is neither a stream nor a stream reference array",
            )
        if not validated_arrays[arr_pos]:
            for ref in evidence[arr_pos].references:
                _require_content_stream(numbers, stream_flags, ref, item.reference, page_offset)
            validated_arrays[arr_pos] = True


def _require_content_stream(
    numbers: list[int],
    stream_flags: list[bool],
    target: PdfRef,
    page: PdfRef,
    page_offset: int,
) -> None:
    index = _object_index(numbers, target)
    if index is None:
        raise _malformed(page, page_offset, "Page Contents targets a missing object")
    if not stream_flags[index]:
        raise _malformed(
            page, page_offset, "Page Contents array contains a non-stream object"
        )


def _validate_existing_page_tree(
    plan: FragmentPlan,
    records: list[_Record],
    numbers: list[int],
    kinds: list[FragmentKind | None],
    limits: Limits,
) -> None:
    visited = [False] * len(records)
    stack_capacity = len(records) * 2 + 1
    if stack_capacity > U64_MAX:
        raise invalid("PDF page-tree traversal allocation overflows address space")
    _reserve_index(stack_capacity, PAGE_STEP_BYTES, limits, "PDF page-tree traversal allocation")

    def _make_push(
        reference: PdfRef, offset: int
    ) -> Callable[[list[PageStep], PageStep], None]:
        def _push(stack: list[PageStep], step: PageStep) -> None:
            if len(stack) >= stack_capacity:
                raise ambiguous_repair(
                    _malformed(
                        reference,
                        offset,
                        "page tree has more child links than indexed objects",
                    )
                )
            stack.append(step)

        return _push

    walk = PageWalk.start(plan.pages_root, _make_push(plan.pages_root, 0))
    leaves = 0
    while True:
        visit = walk.next(leaves)
        if visit is None:
            break
        if isinstance(visit, CountMismatch):
            raise _malformed(
                visit.reference, 0, "Pages /Count differs from descendant page count"
            )
        reference = visit.reference
        index = _object_index(numbers, reference)
        if index is None:
            raise _malformed(reference, 0, "page-tree child object is missing")
        offset = records[index].range.offset
        if visited[index]:
            raise _malformed(
                reference, offset, "page tree contains a repeated child or cycle"
            )
        visited[index] = True
        kind = kinds[index]
        if isinstance(kind, PageKind):
            if kind.parent != visit.parent:
                raise _malformed(
                    reference, offset, "Page /Parent link does not match the page tree"
                )
            if not kind.has_media_box and not visit.inherited_media_box:
                raise _malformed(
                    reference, offset, "Page has no direct or inherited MediaBox"
                )
            if leaves >= len(plan.pages) or plan.pages[leaves] != reference:
                raise ambiguous_repair(
                    _malformed(
                        reference, offset, "page-tree order differs from explicit page order"
                    )
                )
            leaves += 1
        elif isinstance(kind, PagesKind):
            if kind.parent != visit.parent:
                raise _malformed(
                    reference, offset, "Pages /Parent link does not match the page tree"
                )
            if kind.count == 0 or not kind.kids:
                raise _malformed(reference, offset, "Pages node is empty")
            if kind.count > limits.max_pages:
                raise _pdf_limit(
                    reference, offset, "page-tree count", limits.max_pages, kind.count
                )
            inherited = visit.inherited_media_box or kind.has_media_box
            walk.push_kids(
                reference,
                kind.count,
                kind.kids,
                inherited,
                leaves,
                _make_push(reference, offset),
            )
        else:
            raise _malformed(
                reference, offset, "page-tree child has neither Page nor Pages type"
            )
    if leaves != len(plan.pages):
        raise ambiguous_repair(
            _malformed(plan.pages_root, 0, "page tree omits an explicitly ordered page")
        )


__all__ = [
    "FragmentObject",
    "FragmentPlan",
    "InspectedObject",
    "InspectedPlan",
    "append_replacement",
    "reconstruct_fragment_with_bookmarks",
    "reconstruct_inspected",
]
