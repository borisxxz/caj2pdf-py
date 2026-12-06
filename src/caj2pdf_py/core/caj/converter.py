"""CAJ to PDF conversion using bounded PDF fragment reconstruction.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/caj/converter.rs`
(MIT licence).
"""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Sequence
from dataclasses import dataclass, field

from ..error import U32_MAX, U64_MAX, Caj2pdfError, ErrorKind, from_os_error, invalid, limit
from ..error import malformed as _malformed_base
from ..iosrc import ByteCounter, ByteSink, Cancellation, CountingSource, RangedSource
from ..limits import Limits
from ..pdf.fragment import (
    FragmentObject,
    InspectedObject,
    InspectedPlan,
    append_replacement,
    reconstruct_inspected,
)
from ..pdf.input import source_path
from ..pdf.input.fragment_inspect import PageKind, PagesKind, inspect_generated_object
from ..pdf.input.fragment_scan import (
    FragmentCandidate,
    FragmentScan,
    collect_fragment_candidates,
    scan_damaged_fragment,
    scan_fragment_with_candidates,
)
from ..pdf.input.link_repair import (
    AbsentAppearanceTarget,
    DirectPageTarget,
    IndirectArrayTarget,
    LinkRepairCandidate,
    LinkRepairKind,
    inspect_link_destination_candidate,
    inspect_link_missing_target_candidate,
)
from ..pdf.input.recovery import PatchedSource, substitute_damaged_pages
from ..pdf.input.stream_substitution import Plan as SubstitutionPlan
from ..pdf.types import (
    OmittedPage,
    PdfRange,
    PdfRef,
    is_malformed_pdf,
    is_pdf_problem,
    pdf_error,
)
from .metadata import CajMetadata, parse_metadata

_OVERREAD = "CAJ source reported more bytes than requested"

# 64-bit Rust `size_of` values used for allocation limit checks.
_PDF_REF_BYTES = 8
_MISSING_REF_BYTES = 20  # PdfRef (8) + PdfRef (8) + bool (1) + 3-byte pad (align 4)
_FRAGMENT_CANDIDATE_BYTES = 32  # FragmentObject (24) + bool (1) + 7-byte pad (align 8)
_RETAINED_REPAIR_OVERHEAD = 128


@dataclass(frozen=True, slots=True)
class CajConvertSummary:
    """Counters and omitted pages returned by `convert_caj`."""

    input_bytes_read: int
    output_bytes_written: int
    pages_converted: int
    bookmarks_written: int
    omitted_pages: list[OmittedPage] = field(default_factory=list)


class ExtendedSource:
    """Expose small generated objects immediately after an immutable source (`L31-68`)."""

    def __init__(self, source: RangedSource, suffix: bytes | bytearray) -> None:
        base = source.size()
        if base + len(suffix) > U64_MAX:
            raise invalid("CAJ synthetic page-tree range overflows")
        self._source = source
        self._base = base
        self._suffix = bytes(suffix)

    def size(self) -> int:
        return self._base + len(self._suffix)

    def read_at(self, offset: int, length: int) -> bytes:
        if offset < self._base:
            available = min(self._base - offset, length)
            try:
                return self._source.read_at(offset, available)
            except OSError as exc:
                err = from_os_error(exc)
                raise err from err.__cause__
        if offset < self._base + len(self._suffix):
            start = offset - self._base
            take = min(len(self._suffix) - start, length)
            return self._suffix[start : start + take]
        return b""


@dataclass(frozen=True, slots=True)
class _ExistingRoot:
    root: PdfRef


@dataclass(frozen=True, slots=True)
class _MissingRoot:
    parent: PdfRef
    direct_child: PdfRef


_PageRoot = _ExistingRoot | _MissingRoot


@dataclass(slots=True)
class _TreeNode:
    parent: PdfRef | None
    resolved_root: _PageRoot | None = None


@dataclass(frozen=True, slots=True)
class _MissingReference:
    owner: PdfRef
    target: PdfRef
    page_parent_only: bool


@dataclass(slots=True)
class _MissingGroup:
    count: int = 0
    kids: list[PdfRef] = field(default_factory=list)
    seen: set[PdfRef] = field(default_factory=set)


@dataclass(frozen=True, slots=True)
class _SyntheticPageTree:
    number: int
    parent: int | None
    kids: Sequence[PdfRef]
    count: int


class _BoundedSuffix:
    """Append formatted PDF syntax capped at `maximum_len` (`L109-127`)."""

    def __init__(self, buf: bytearray, maximum_len: int) -> None:
        self.buf = buf
        self.maximum_len = maximum_len

    def write_str(self, text: str) -> None:
        encoded = text.encode("ascii")
        end = len(self.buf) + len(encoded)
        if end > self.maximum_len:
            raise invalid("CAJ synthetic page tree exceeds reserved bound")
        self.buf.extend(encoded)


def _write_page_tree(body: _BoundedSuffix, node: _SyntheticPageTree) -> None:
    body.write_str(f"{node.number} 0 obj\n<< /Type /Pages ")
    if node.parent is not None:
        body.write_str(f"/Parent {node.parent} 0 R ")
    else:
        # Match CAJViewer's observed Letter fallback for unavailable inherited
        # page boxes. Explicit descendant boxes still take precedence.
        body.write_str("/MediaBox [0 0 612 792] ")
    body.write_str(f"/Count {node.count} /Kids [")
    for child in node.kids:
        body.write_str(f"{child.number} 0 R ")
    body.write_str("] >>\nendobj\n")


def _malformed(offset: int, reason: str) -> Caj2pdfError:
    return _malformed_base(offset, reason).in_caj(None)


def _missing_reference(
    objects: Sequence[InspectedObject],
    index_by_ref: dict[PdfRef, int],
    owner: PdfRef,
) -> Caj2pdfError:
    idx = index_by_ref.get(owner)
    offset = 0 if idx is None else objects[idx].object.range.offset
    return pdf_error(
        ErrorKind.MALFORMED,
        offset,
        (owner.number, owner.generation),
        "indirect reference targets a missing object",
    )


def _resolve_page_root(
    nodes: dict[PdfRef, _TreeNode],
    occupied: Sequence[PdfRef],
    page: PdfRef,
    page_offset: int,
    body_start: int,
) -> _PageRoot:
    child = page
    steps = 0
    max_steps = len(nodes) + 1
    resolved: _PageRoot
    while True:
        steps += 1
        if steps > max_steps:
            raise _malformed(body_start, "PDF page-tree parent cycle")
        node = nodes.get(child)
        if node is None:
            raise _malformed(page_offset, "CAJ page object is missing or is not a Page")
        if node.resolved_root is not None:
            resolved = node.resolved_root
            break
        if node.parent is not None and node.parent in nodes:
            child = node.parent
        elif node.parent is not None:
            pos = bisect_left(occupied, node.parent)
            if pos < len(occupied) and occupied[pos] == node.parent:
                raise _malformed(page_offset, "PDF page parent is not a Pages object")
            resolved = _MissingRoot(parent=node.parent, direct_child=child)
            break
        else:
            resolved = _ExistingRoot(root=child)
            break

    terminal = resolved.root if isinstance(resolved, _ExistingRoot) else resolved.direct_child
    current = page
    while True:
        node = nodes.get(current)
        if node is None:
            raise invalid("resolved page-tree path changed during caching")
        if node.resolved_root is not None:
            break
        parent = node.parent
        node.resolved_root = resolved
        if current == terminal:
            break
        if parent is None:
            raise invalid("resolved page-tree path lost its parent")
        current = parent
    return resolved


def _replace_object(
    objects: list[InspectedObject],
    index_by_ref: dict[PdfRef, int],
    suffix: bytearray,
    base: int,
    reference: PdfRef,
    replacement: bytes,
    limits: Limits,
) -> None:
    next_size = len(suffix) + len(replacement)
    if next_size > U64_MAX:
        raise invalid("CAJ repair suffix size overflows")
    limits.check_allocation(next_size)
    idx = index_by_ref.get(reference)
    if idx is None:
        raise invalid("CAJ link repair object is absent from fragment plan")
    old = objects[idx]
    new_range = append_replacement(suffix, base, replacement)
    old.object = FragmentObject(reference=old.object.reference, range=new_range)
    old.inspection = inspect_generated_object(replacement, limits)


def _retain_repair(
    repaired: dict[PdfRef, LinkRepairCandidate],
    retained_bytes: int,
    candidate: LinkRepairCandidate,
    suffix_len: int,
    limits: Limits,
    offset: int,
) -> int:
    old = repaired.get(candidate.object)
    count = len(repaired) + (1 if old is None else 0)
    old_len = 0 if old is None else len(old.replacement)
    next_bytes = retained_bytes - old_len + len(candidate.replacement)
    retained = next_bytes + suffix_len + count * _RETAINED_REPAIR_OVERHEAD
    if next_bytes < 0 or retained > U64_MAX:
        raise invalid("CAJ retained repair size overflows")
    if retained > limits.max_allocation_bytes:
        raise (
            limit("retained link repairs", limits.max_allocation_bytes, retained)
            .with_offset(offset)
            .in_caj(None)
        )
    repaired[candidate.object] = candidate
    return next_bytes


def _push_synthetic(
    suffix: bytearray,
    objects: list[InspectedObject],
    index_by_ref: dict[PdfRef, int],
    base: int,
    node: _SyntheticPageTree,
    limits: Limits,
) -> None:
    estimated = len(suffix) + 160 + len(node.kids) * 24
    if estimated > U64_MAX:
        raise invalid("CAJ synthetic page tree estimate overflows")
    limits.check_allocation(estimated)
    start = len(suffix)
    body = _BoundedSuffix(suffix, estimated)
    _write_page_tree(body, node)
    body_bytes = bytes(suffix[start:])
    inspection = inspect_generated_object(body_bytes, limits)
    offset = base + start
    if offset > U64_MAX:
        raise invalid("CAJ synthetic page tree offset overflows")
    ref = PdfRef(node.number, 0)
    index_by_ref[ref] = len(objects)
    objects.append(
        InspectedObject(
            object=FragmentObject(
                reference=ref,
                range=PdfRange(offset=offset, length=len(body_bytes)),
            ),
            inspection=inspection,
        )
    )


def _scan_caj_objects(
    source: RangedSource,
    metadata: CajMetadata,
    limits: Limits,
    cancellation: Cancellation,
    *,
    allow_damaged: bool,
) -> FragmentScan:
    try:
        return scan_fragment_with_candidates(
            source,
            metadata.body_start,
            metadata.body_end_hint,
            limits,
            cancellation,
            [],
        )
    except Caj2pdfError as exc:
        if not is_malformed_pdf(exc):
            raise
        original_error = exc

    candidates: list[FragmentCandidate] = []
    for row in reversed(metadata.page_rows[1:]):
        if row.length == 0:
            continue
        try:
            row_objects = collect_fragment_candidates(
                source,
                row.offset,
                row.offset + row.length,
                limits,
                cancellation,
                candidates,
            )
        except Caj2pdfError as exc:
            if is_pdf_problem(exc):
                continue
            raise
        if not row_objects:
            continue
        first_ref = row_objects[0].reference
        if first_ref.number != row.page_object_id or first_ref.generation != 0:
            continue
        row_end = row.offset + row.length
        row_objects = [obj for obj in row_objects if obj.range.offset < row_end]
        needed = min((len(candidates) + len(row_objects)) * _FRAGMENT_CANDIDATE_BYTES, U64_MAX)
        limits.check_allocation(needed)
        for obj in row_objects:
            candidates.append(FragmentCandidate(object=obj, used=False))

    if not candidates and not allow_damaged:
        raise original_error
    candidates.sort(key=lambda cand: cand.object.range.offset)
    deduped: list[FragmentCandidate] = []
    for cand in candidates:
        if not deduped or deduped[-1].object.range.offset != cand.object.range.offset:
            deduped.append(cand)
    candidates = deduped

    try:
        return scan_fragment_with_candidates(
            source,
            metadata.body_start,
            metadata.body_end_hint,
            limits,
            cancellation,
            candidates,
        )
    except Caj2pdfError as exc:
        if allow_damaged and is_malformed_pdf(exc):
            return scan_damaged_fragment(
                source,
                metadata.page_rows,
                metadata.body_end_hint,
                limits,
                cancellation,
                candidates,
            )
        raise


def convert_caj(
    source: RangedSource,
    sink: ByteSink,
    limits: Limits,
    cancellation: Cancellation,
    *,
    include_bookmarks: bool = True,
    allow_damaged: bool = False,
) -> CajConvertSummary:
    """Convert a CAJ (`CAJ\\0`) source to a forward-only PDF sink (`converter.rs:435-504`)."""
    counter = ByteCounter(0)
    counted = CountingSource(source, counter).rejecting_overread(_OVERREAD)
    metadata = parse_metadata(counted, limits, cancellation)
    scan = _scan_caj_objects(
        counted, metadata, limits, cancellation, allow_damaged=allow_damaged
    )
    plan = SubstitutionPlan.from_scan(scan, metadata, limits)
    if plan is not None:
        del scan
        del metadata
        plan.verify(counted, limits, cancellation)
        recovered = plan.source(counted, limits, cancellation)
        try:
            rec_meta = parse_metadata(recovered, limits, cancellation)
            rec_scan = _scan_caj_objects(
                recovered, rec_meta, limits, cancellation, allow_damaged=allow_damaged
            )
            if rec_scan.substitutions:
                raise invalid("CAJ substitution did not restore stream framing")
            summary = _convert_scanned(
                recovered,
                sink,
                rec_meta,
                rec_scan,
                limits,
                cancellation,
                include_bookmarks=include_bookmarks,
                allow_damaged=allow_damaged,
            )
        except Caj2pdfError as exc:
            raise recovered.locate(exc) from None
        plan.verify(counted, limits, cancellation)
    else:
        summary = _convert_scanned(
            counted,
            sink,
            metadata,
            scan,
            limits,
            cancellation,
            include_bookmarks=include_bookmarks,
            allow_damaged=allow_damaged,
        )
    return CajConvertSummary(
        input_bytes_read=counter.value,
        output_bytes_written=summary.output_bytes_written,
        pages_converted=summary.pages_converted,
        bookmarks_written=summary.bookmarks_written,
        omitted_pages=summary.omitted_pages,
    )


def _convert_scanned(
    source: RangedSource,
    sink: ByteSink,
    metadata: CajMetadata,
    scan: FragmentScan,
    limits: Limits,
    cancellation: Cancellation,
    *,
    include_bookmarks: bool,
    allow_damaged: bool,
) -> CajConvertSummary:
    source_paths = scan.source_paths
    scan.source_paths = []
    sorted_page_ids: list[int] = []
    if source_paths:
        sorted_page_ids = sorted(row.page_object_id for row in metadata.page_rows)
    for repair in source_paths:
        if source_path.validate(
            source, repair, scan.objects, sorted_page_ids, limits, cancellation
        ):
            continue
        if not allow_damaged:
            raise pdf_error(
                ErrorKind.MALFORMED,
                repair.object.range.offset,
                (repair.object.reference.number, repair.object.reference.generation),
                "malformed source path is not exclusively retained Page QITE metadata",
            )
        scan.damaged.append((repair.object.reference, repair.object.range.offset))
        scan.objects = [
            obj for obj in scan.objects if obj.object.reference != repair.object.reference
        ]
    live_objs = {obj.object for obj in scan.objects}
    source_paths = [repair for repair in source_paths if repair.object in live_objs]

    if allow_damaged and scan.damaged:
        damaged_suffix, omitted_pages = substitute_damaged_pages(
            source, metadata, scan, limits, cancellation
        )
    else:
        damaged_suffix = b""
        omitted_pages = []

    working = ExtendedSource(source, damaged_suffix)
    raw_objects = scan.objects
    scan.objects = []
    objects: list[InspectedObject] = []
    index_by_ref: dict[PdfRef, int] = {}
    for scanned in raw_objects:
        insp = scanned.unwrap_inspection()
        index_by_ref[scanned.object.reference] = len(objects)
        objects.append(InspectedObject(object=scanned.object, inspection=insp))
    source_object_count = len(objects)
    page_refs = [PdfRef(row.page_object_id, 0) for row in metadata.page_rows]
    page_refs_set = set(page_refs)

    nodes: dict[PdfRef, _TreeNode] = {}
    occupied_bytes = len(objects) * _PDF_REF_BYTES
    if occupied_bytes > U64_MAX:
        raise invalid("CAJ object reference index overflows")
    limits.check_allocation(occupied_bytes)
    occupied = sorted(item.object.reference for item in objects)
    occupied_set = set(occupied)
    highest_referenced = max((ref.number for ref in occupied), default=0)

    missing_references: list[_MissingReference] = []
    for item in objects:
        obj = item.object
        insp = item.inspection
        if insp.max_referenced_object > highest_referenced:
            highest_referenced = insp.max_referenced_object
        page_parent = insp.page_parent()
        parent_occurrences = (
            sum(1 for r in insp.references if r == page_parent)
            if page_parent is not None
            else 0
        )
        for missing_ref in insp.references:
            if missing_ref in occupied_set:
                continue
            attempted = (len(missing_references) + 1) * _MISSING_REF_BYTES
            if attempted > U64_MAX:
                raise invalid("CAJ missing reference index overflows")
            if attempted > limits.max_allocation_bytes:
                raise (
                    limit("missing PDF references", limits.max_allocation_bytes, attempted)
                    .with_offset(obj.range.offset)
                    .in_caj(None)
                )
            missing_references.append(
                _MissingReference(
                    owner=obj.reference,
                    target=missing_ref,
                    page_parent_only=(missing_ref == page_parent and parent_occurrences == 1),
                )
            )
        if isinstance(insp.kind, (PageKind, PagesKind)):
            assert obj.reference not in nodes, "fragment scanner deduplicates objects"
            nodes[obj.reference] = _TreeNode(parent=page_parent)

    missing: dict[PdfRef, _MissingGroup] = {}
    missing_order: list[PdfRef] = []
    present_root: PdfRef | None = None
    for index, page in enumerate(page_refs):
        row_offset = metadata.page_rows[index].offset
        resolved = _resolve_page_root(nodes, occupied, page, row_offset, metadata.body_start)
        if isinstance(resolved, _MissingRoot):
            group = missing.get(resolved.parent)
            if group is None:
                group = _MissingGroup()
                missing[resolved.parent] = group
                missing_order.append(resolved.parent)
            if group.count + 1 > U32_MAX:
                raise _malformed(row_offset, "CAJ page-tree count overflows")
            group.count += 1
            if resolved.direct_child not in group.seen:
                group.seen.add(resolved.direct_child)
                group.kids.append(resolved.direct_child)
        else:
            if present_root is not None and present_root != resolved.root:
                raise _malformed(row_offset, "CAJ pages have multiple existing roots")
            present_root = resolved.root

    if present_root is not None and missing:
        raise _malformed(metadata.body_start, "CAJ pages have mixed page-tree roots")

    base = working.size()
    suffix = bytearray()
    if present_root is not None:
        root = present_root
    elif len(missing_order) == 1:
        root = missing_order[0]
    else:
        highest = highest_referenced
        for ref in missing_order:
            if ref.number > highest:
                highest = ref.number
        if highest + 1 > U32_MAX:
            raise _malformed(
                metadata.body_start, "CAJ synthetic page-tree object number overflows"
            )
        root = PdfRef(highest + 1, 0)

    for ref in missing_order:
        group = missing[ref]
        parent_num = root.number if len(missing_order) > 1 else None
        _push_synthetic(
            suffix,
            objects,
            index_by_ref,
            base,
            _SyntheticPageTree(
                number=ref.number,
                parent=parent_num,
                kids=group.kids,
                count=group.count,
            ),
            limits,
        )
    if len(missing_order) > 1:
        _push_synthetic(
            suffix,
            objects,
            index_by_ref,
            base,
            _SyntheticPageTree(
                number=root.number,
                parent=None,
                kids=missing_order,
                count=metadata.page_count,
            ),
            limits,
        )
    if root not in index_by_ref:
        raise _malformed(metadata.body_start, "CAJ page-tree root is missing")

    dangling: list[_MissingReference] = []
    for ref_entry in missing_references:
        if ref_entry.target in missing:
            if not ref_entry.page_parent_only:
                raise _missing_reference(objects, index_by_ref, ref_entry.owner)
        else:
            dangling.append(ref_entry)
    dangling.sort(key=lambda r: (r.owner, r.target))
    unique_dangling: list[_MissingReference] = []
    for ref_entry in dangling:
        if (
            not unique_dangling
            or unique_dangling[-1].owner != ref_entry.owner
            or unique_dangling[-1].target != ref_entry.target
        ):
            unique_dangling.append(ref_entry)

    if unique_dangling:
        repaired: dict[PdfRef, LinkRepairCandidate] = {}
        retained_repair_bytes = 0
        scalar_destinations: set[PdfRef] = set()
        patched = PatchedSource(working, scan.patches)
        first = 0
        while first < len(unique_dangling):
            owner = unique_dangling[first].owner
            last = first + 1
            while last < len(unique_dangling) and unique_dangling[last].owner == owner:
                last += 1
            targets = unique_dangling[first:last]
            owner_idx = index_by_ref.get(owner)
            if owner_idx is None or owner_idx >= source_object_count or len(targets) != 1:
                raise _missing_reference(objects, index_by_ref, owner)
            fragment = objects[owner_idx].object
            cand = inspect_link_missing_target_candidate(
                patched, fragment, targets[0].target, limits, cancellation
            )
            if cand is None:
                raise _missing_reference(objects, index_by_ref, owner)
            t = cand.target
            if isinstance(t, DirectPageTarget):
                eligible = targets[0].target == t.page and t.page not in page_refs_set
            elif isinstance(t, AbsentAppearanceTarget):
                eligible = targets[0].target == t.missing and t.page in page_refs_set
            else:
                eligible = False
            if not eligible:
                raise _missing_reference(objects, index_by_ref, owner)
            if cand.kind is LinkRepairKind.SCALAR_DESTINATION:
                scalar_destinations.add(owner)
            retained_repair_bytes = _retain_repair(
                repaired,
                retained_repair_bytes,
                cand,
                len(suffix),
                limits,
                fragment.range.offset,
            )
            first = last

        if scalar_destinations:
            linked_destinations: set[PdfRef] = set()
            for item in objects[:source_object_count]:
                fragment = item.object
                insp = item.inspection
                referenced_scalar: PdfRef | None = None
                for ref in insp.references:
                    if ref in scalar_destinations:
                        if referenced_scalar is not None and referenced_scalar != ref:
                            raise _missing_reference(
                                objects, index_by_ref, fragment.reference
                            )
                        referenced_scalar = ref
                if referenced_scalar is None:
                    continue
                cand = inspect_link_destination_candidate(
                    patched, fragment, limits, cancellation
                )
                if (
                    cand is None
                    or cand.kind is not LinkRepairKind.LINK
                    or cand.target != IndirectArrayTarget(referenced_scalar)
                    or cand.retains_destination_reference
                ):
                    raise _missing_reference(objects, index_by_ref, fragment.reference)
                retained_repair_bytes = _retain_repair(
                    repaired,
                    retained_repair_bytes,
                    cand,
                    len(suffix),
                    limits,
                    fragment.range.offset,
                )
                linked_destinations.add(referenced_scalar)
            unlinked = scalar_destinations - linked_destinations
            if unlinked:
                raise _missing_reference(objects, index_by_ref, min(unlinked))

        for ref in sorted(repaired):
            cand = repaired[ref]
            _replace_object(
                objects, index_by_ref, suffix, base, cand.object, cand.replacement, limits
            )

    for repair in source_paths:
        _replace_object(
            objects,
            index_by_ref,
            suffix,
            base,
            repair.object.reference,
            repair.replacement,
            limits,
        )

    bookmarks = metadata.bookmarks if include_bookmarks else []
    out_patched = PatchedSource(working, scan.patches)
    extended = ExtendedSource(out_patched, suffix)
    plan = InspectedPlan(
        objects=objects,
        pages=page_refs,
        pages_root=root,
        page_labels=scan.page_labels,
    )
    copy_summary = reconstruct_inspected(
        extended, sink, plan, bookmarks, limits, cancellation
    )
    return CajConvertSummary(
        input_bytes_read=copy_summary.input_bytes_read,
        output_bytes_written=copy_summary.output_bytes_written,
        pages_converted=copy_summary.pages_converted,
        bookmarks_written=copy_summary.bookmarks_written,
        omitted_pages=omitted_pages,
    )


__all__ = ["CajConvertSummary", "ExtendedSource", "convert_caj"]
