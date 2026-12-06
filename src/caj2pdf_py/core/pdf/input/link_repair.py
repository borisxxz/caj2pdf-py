"""Narrow repairs for link destinations and absent optional appearances.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/pdf/input/link_repair.rs`
(MIT licence).  Identifies candidates only; the caller proves that the target
page or appearance is absent before replacing an object.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum, auto

from ...error import Caj2pdfError, ErrorKind, limit, truncated
from ...iosrc import Cancellation, RangedSource
from ...limits import Limits
from ..fragment import FragmentObject
from ..types import PdfRef, pdf_error
from .index import Reader
from .parser import (
    EndObjectTail,
    ObjectHead,
    ParseError,
    Syntax,
    destination_page,
    exact_name,
    exact_reference,
    exact_unsigned,
    parse_object_head,
)


class LinkRepairKind(Enum):
    """Parsed object form (`link_repair.rs:19-22`)."""

    LINK = auto()
    SCALAR_DESTINATION = auto()


@dataclass(frozen=True, slots=True)
class DirectPageTarget:
    """Direct destination array beginning with `page`."""

    page: PdfRef


@dataclass(frozen=True, slots=True)
class IndirectArrayTarget:
    """Link `/Dest` value referring to a separate destination object."""

    array: PdfRef


@dataclass(frozen=True, slots=True)
class AbsentAppearanceTarget:
    """One missing optional `/AP << /N missing >>`; `page` must remain live."""

    missing: PdfRef
    page: PdfRef


LinkRepairTarget = DirectPageTarget | IndirectArrayTarget | AbsentAppearanceTarget


@dataclass(frozen=True, slots=True)
class LinkRepairCandidate:
    """Complete, bounded replacement object plus evidence (`link_repair.rs:37-46`)."""

    object: PdfRef
    kind: LinkRepairKind
    target: LinkRepairTarget
    retains_destination_reference: bool
    replacement: bytes


def _is_link_with_destination(head: ObjectHead) -> bool:
    d = head.dictionary
    if d is None:
        return False
    sub_raw = d.value(b"Subtype")
    type_raw = d.value(b"Type")
    return (
        sub_raw is not None
        and exact_name(sub_raw) == b"Link"
        and d.value(b"Dest") is not None
        and d.value(b"A") is None
        and (type_raw is None or exact_name(type_raw) == b"Annot")
    )


def inspect_link_destination_candidate(
    source: RangedSource,
    fragment: FragmentObject,
    limits: Limits,
    cancellation: Cancellation,
) -> LinkRepairCandidate | None:
    """Inspect one complete object for dangling link destination repair (`L70-77`)."""
    return _inspect_link_candidate(source, fragment, None, limits, cancellation)


def inspect_link_missing_target_candidate(
    source: RangedSource,
    fragment: FragmentObject,
    missing: PdfRef,
    limits: Limits,
    cancellation: Cancellation,
) -> LinkRepairCandidate | None:
    """Inspect a link after proving `missing` absent (`L81-89`)."""
    return _inspect_link_candidate(source, fragment, missing, limits, cancellation)


def _inspect_link_candidate(
    source: RangedSource,
    fragment: FragmentObject,
    missing_appearance: PdfRef | None,
    limits: Limits,
    cancellation: Cancellation,
) -> LinkRepairCandidate | None:
    limits.validate()
    span = fragment.range
    reference = fragment.reference
    if reference.generation != 0:
        return None
    span_end = span.end()
    if span_end is None:
        raise pdf_error(
            ErrorKind.MALFORMED,
            span.offset,
            (reference.number, reference.generation),
            "link object source range overflows",
        )
    src_size = source.size()
    if span_end > src_size:
        raise truncated(span.offset, span.length, max(0, src_size - span.offset))
    reader = Reader(source, span, limits, cancellation)
    try:
        limits.check_input_size(span.length)
    except Caj2pdfError as exc:
        raise reader.locate_limit(0, reference, exc) from None
    head = reader.load_head(0, reference)
    if not isinstance(head.tail, EndObjectTail):
        return None
    end = head.tail.end
    rest = reader.skip_space(end)
    if rest != span.length:
        raise reader.malformed(
            rest,
            reference,
            "link repair object has trailing non-whitespace bytes",
        )

    likely_link = _is_link_with_destination(head)
    array_page: PdfRef | None = None
    if head.scalar is not None:
        s0, s1 = head.scalar
        array_page = destination_page(head.bytes[s0:s1])
    if not likely_link and array_page is None:
        return None

    maximum = reader.syntax_limit()
    if span.length > maximum:
        raise (
            limit("PDF link repair object bytes", maximum, span.length)
            .with_offset(span.offset)
            .in_pdf(reference.number, reference.generation)
        )
    complete_raw = reader.read_bytes(0, span.length)
    if not complete_raw.startswith(head.bytes):
        raise reader.malformed(0, reference, "link repair source changed while reading")
    try:
        complete = parse_object_head(complete_raw)
    except ParseError as exc:
        raise reader.parse_issue(0, reference, exc.issue) from None
    assert complete.reference == reference
    assert isinstance(complete.tail, EndObjectTail) and complete.tail.end == end
    if not Syntax(complete.bytes[end:]).at_end():
        raise reader.malformed(
            end,
            reference,
            "link repair object has trailing non-whitespace bytes",
        )

    assert _is_link_with_destination(complete) == likely_link
    if likely_link:
        dictionary = complete.dictionary
        assert dictionary is not None
        reader.reject_duplicate_names(dictionary, 0, reference)
        destination = dictionary.entry(b"Dest")
        assert destination is not None
        dest_val = destination.value(dictionary.raw)

        removed = None
        target: LinkRepairTarget | None = None
        if missing_appearance is not None and missing_appearance.generation == 0:
            page_ref = destination_page(dest_val)
            ap_entry = dictionary.entry(b"AP")
            bs_raw = dictionary.value(b"BS")
            if page_ref is not None and ap_entry is not None and bs_raw is not None:
                n_raw = _single_entry(ap_entry.value(dictionary.raw), b"N")
                w_raw = _single_entry(bs_raw, b"W")
                if (
                    n_raw is not None
                    and exact_reference(n_raw) == missing_appearance
                    and w_raw is not None
                    and exact_unsigned(w_raw) == 0
                    and sum(1 for r in complete.references if r == missing_appearance) == 1
                ):
                    removed = ap_entry
                    target = AbsentAppearanceTarget(
                        missing=missing_appearance, page=page_ref
                    )

        if removed is None or target is None:
            page_ref = destination_page(dest_val)
            if page_ref is not None:
                removed = destination
                target = DirectPageTarget(page_ref)
            else:
                arr_ref = exact_reference(dest_val)
                if arr_ref is None:
                    return None
                removed = destination
                target = IndirectArrayTarget(arr_ref)

        retains = (
            sum(1 for r in complete.references if r == target.array) != 1
            if isinstance(target, IndirectArrayTarget)
            else False
        )
        dict_start = complete.dictionary_start
        assert dict_start is not None
        pair_start = dict_start + removed.pair_start
        pair_end = dict_start + removed.pair_end
        assert pair_start < pair_end <= len(complete.bytes)
        try:
            replacement = complete.bytes[:pair_start] + complete.bytes[pair_end:]
        except MemoryError as exc:
            raise (
                limit(
                    "PDF link repair allocation",
                    limits.max_allocation_bytes,
                    len(complete.bytes),
                )
                .with_offset(span.offset)
                .in_pdf(reference.number, reference.generation)
            ) from exc
        return LinkRepairCandidate(
            object=reference,
            kind=LinkRepairKind.LINK,
            target=target,
            retains_destination_reference=retains,
            replacement=replacement,
        )

    assert array_page is not None
    replacement = f"{reference.number} 0 obj\nnull\nendobj\n".encode("ascii")
    return LinkRepairCandidate(
        object=reference,
        kind=LinkRepairKind.SCALAR_DESTINATION,
        target=DirectPageTarget(array_page),
        retains_destination_reference=False,
        replacement=replacement,
    )


def _single_entry(data: bytes, key: bytes) -> bytes | None:
    syntax = Syntax(data)
    try:
        entries = syntax.dictionary(0)
    except ParseError:
        return None
    if len(entries) != 1 or entries[0].name != key or not syntax.at_end():
        return None
    return entries[0].value(data)


__all__ = [
    "AbsentAppearanceTarget",
    "DirectPageTarget",
    "IndirectArrayTarget",
    "LinkRepairCandidate",
    "LinkRepairKind",
    "LinkRepairTarget",
    "inspect_link_destination_candidate",
    "inspect_link_missing_target_candidate",
]
