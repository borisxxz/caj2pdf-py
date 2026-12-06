"""Structural inspection of supplied or generated PDF object fragments.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/pdf/input/mod.rs:2957-3335`
(MIT licence).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum, auto

from ...error import U32_MAX, U64_MAX, Caj2pdfError, ErrorKind, invalid
from ...iosrc import Cancellation, RangedSource
from ...limits import Limits
from ..types import PdfRange, PdfRef
from .index import Reader, duplicate_name_repair, located_problem
from .parser import (
    EndObjectTail,
    ObjectHead,
    ParseError,
    StreamTail,
    destination_page,
    exact_name,
    exact_reference,
    exact_unsigned,
    media_box,
    parse_object_head,
    reference_array,
)


@dataclass(frozen=True, slots=True)
class PageKind:
    """`/Type /Page` fragment object (`FragmentKind::Page`)."""

    parent: PdfRef
    has_media_box: bool


@dataclass(slots=True)
class PagesKind:
    """`/Type /Pages` fragment object (`FragmentKind::Pages`)."""

    parent: PdfRef | None
    count: int
    kids: list[PdfRef]
    has_media_box: bool


@dataclass(frozen=True, slots=True)
class CatalogKind:
    """`/Type /Catalog` fragment object (`FragmentKind::Catalog`)."""


@dataclass(frozen=True, slots=True)
class OtherKind:
    """Any other indirect object (`FragmentKind::Other`)."""


CATALOG_KIND = CatalogKind()
OTHER_KIND = OtherKind()

FragmentKind = PageKind | PagesKind | CatalogKind | OtherKind


@dataclass(slots=True)
class FragmentInspection:
    """Single structural classification of an indirect object (`mod.rs:2974-2999`)."""

    reference: PdfRef
    kind: FragmentKind
    references: list[PdfRef]
    max_referenced_object: int
    destination: PdfRef | None
    is_stream: bool
    contents: list[PdfRef] | None
    contents_is_direct_array: bool
    scalar_reference_array: list[PdfRef] | None
    blank_media_box: tuple[int, int] | None
    """One redundant MediaBox pair relative to the indirect object's start."""

    def page_parent(self) -> PdfRef | None:
        """The page-tree parent link of a Page or Pages node (`mod.rs:2992-2998`)."""
        if isinstance(self.kind, PageKind):
            return self.kind.parent
        if isinstance(self.kind, PagesKind):
            return self.kind.parent
        return None


def inspect_head(
    head: ObjectHead,
    pdf_span: PdfRange,
    at: int,
    limits: Limits,
) -> FragmentInspection:
    """Classify one parsed object head without reading source bytes (`mod.rs:3074-3205`)."""
    obj = head.reference

    def _malformed(reason: str) -> Caj2pdfError:
        return located_problem(pdf_span, at, obj, ErrorKind.MALFORMED, reason)

    def _unsupported(reason: str) -> Caj2pdfError:
        return located_problem(pdf_span, at, obj, ErrorKind.UNSUPPORTED_FORMAT, reason)

    blank_media_box: tuple[int, int] | None = None
    if head.dictionary is not None:
        repair = isinstance(head.tail, EndObjectTail)
        pair = duplicate_name_repair(
            head.dictionary, pdf_span, at, obj, limits, repair_page_box=repair
        )
        if pair is not None:
            if head.dictionary_start is None:
                raise _malformed("fragment dictionary offset is missing")
            start = head.dictionary_start
            blank_media_box = (start + pair[0], start + pair[1])

    destination: PdfRef | None = None
    if head.dictionary is not None and head.dictionary.value(b"Title") is not None:
        if head.dictionary.value(b"A") is not None:
            raise _unsupported("outline actions in PDF fragments are unsupported")
        dest_raw = head.dictionary.value(b"Dest")
        if dest_raw is not None:
            page_ref = destination_page(dest_raw)
            if page_ref is None:
                raise _unsupported("outline destination is not a direct page array")
            destination = page_ref

    scalar_reference_array: list[PdfRef] | None = None
    if head.scalar is not None:
        s0, s1 = head.scalar
        scalar_reference_array = reference_array(head.bytes[s0:s1], len(head.references))

    contents: list[PdfRef] | None = None
    contents_is_direct_array = False
    kind: FragmentKind
    if head.dictionary is not None:
        dictionary = head.dictionary
        type_raw = dictionary.value(b"Type")
        name = exact_name(type_raw) if type_raw is not None else None
        page_tree = name in (b"Page", b"Pages")
        mb_raw = dictionary.value(b"MediaBox")
        if mb_raw is not None and media_box(mb_raw) is not None:
            has_media_box = True
        elif mb_raw is not None and page_tree and exact_reference(mb_raw) is not None:
            raise _unsupported("indirect MediaBox in PDF fragments is unsupported")
        elif mb_raw is not None and page_tree:
            raise _malformed("fragment page tree MediaBox is invalid")
        else:
            has_media_box = False

        if name == b"Page":
            contents_raw = dictionary.value(b"Contents")
            if contents_raw is not None:
                single = exact_reference(contents_raw)
                if single is not None:
                    contents = [single]
                else:
                    contents_is_direct_array = True
                    refs = reference_array(contents_raw, len(head.references))
                    if refs is None:
                        raise _malformed("fragment Page Contents is not a reference array")
                    contents = refs
            parent_raw = dictionary.value(b"Parent")
            parent_ref = exact_reference(parent_raw) if parent_raw is not None else None
            if parent_ref is None:
                raise _malformed("Page lacks Parent")
            kind = PageKind(parent=parent_ref, has_media_box=has_media_box)
        elif name == b"Pages":
            parent_opt: PdfRef | None = None
            parent_raw = dictionary.value(b"Parent")
            if parent_raw is not None:
                parent_opt = exact_reference(parent_raw)
                if parent_opt is None:
                    raise _malformed("fragment Pages Parent is not a reference")
            count_raw = dictionary.value(b"Count")
            count_val = exact_unsigned(count_raw) if count_raw is not None else None
            if count_val is None or count_val > U32_MAX:
                raise _malformed("Pages lacks Count")
            kids_raw = dictionary.value(b"Kids")
            kids_val = (
                reference_array(kids_raw, limits.max_pages) if kids_raw is not None else None
            )
            if kids_val is None:
                raise _malformed("Pages lacks Kids")
            kind = PagesKind(
                parent=parent_opt,
                count=count_val,
                kids=kids_val,
                has_media_box=has_media_box,
            )
        elif name == b"Catalog":
            if dictionary.value(b"Outlines") is not None:
                raise _unsupported("preexisting outline trees in PDF fragments are unsupported")
            pages_raw = dictionary.value(b"Pages")
            if pages_raw is None or exact_reference(pages_raw) is None:
                raise _malformed("Catalog lacks Pages")
            kind = CATALOG_KIND
        else:
            kind = OTHER_KIND
    else:
        kind = OTHER_KIND

    return FragmentInspection(
        reference=head.reference,
        kind=kind,
        references=list(head.references),
        max_referenced_object=head.max_reference,
        destination=destination,
        is_stream=isinstance(head.tail, StreamTail),
        contents=contents,
        contents_is_direct_array=contents_is_direct_array,
        scalar_reference_array=scalar_reference_array,
        blank_media_box=blank_media_box,
    )


class _LengthMode(Enum):
    NO_DICTIONARY = auto()
    MISSING = auto()
    DIRECT = auto()
    INDIRECT = auto()
    INVALID = auto()


@dataclass(frozen=True, slots=True)
class _PlannedStream:
    data_start: int
    mode: _LengthMode
    direct: int = 0
    indirect: PdfRef | None = None


@dataclass(slots=True)
class PlannedObject:
    """One parsed caller-supplied object span awaiting stream-tail verification (`mod.rs:3219`)."""

    scalar: int | None
    stream: _PlannedStream | None
    inspection: FragmentInspection | None
    inspection_error: Caj2pdfError | None


def parse_planned_object(
    source: RangedSource,
    pdf_span: PdfRange,
    expected: PdfRef,
    limits: Limits,
    cancellation: Cancellation,
) -> PlannedObject:
    """Parse one complete caller-supplied object span (`mod.rs:3228-3275`)."""
    limits.validate()
    reader = Reader(source, pdf_span, limits, cancellation)
    head = reader.load_head(0, expected)
    scalar: int | None = None
    stream: _PlannedStream | None = None
    if isinstance(head.tail, EndObjectTail):
        rest = reader.skip_space(head.tail.end)
        if rest != pdf_span.length:
            raise reader.malformed(rest, expected, "integer fragment has trailing bytes")
        if head.scalar is not None:
            s0, s1 = head.scalar
            scalar = exact_unsigned(head.bytes[s0:s1])
    else:
        data_start = head.tail.data_start
        if head.dictionary is None:
            stream = _PlannedStream(data_start, _LengthMode.NO_DICTIONARY)
        else:
            length_raw = head.dictionary.value(b"Length")
            if length_raw is None:
                stream = _PlannedStream(data_start, _LengthMode.MISSING)
            else:
                direct = exact_unsigned(length_raw)
                if direct is not None:
                    stream = _PlannedStream(data_start, _LengthMode.DIRECT, direct=direct)
                else:
                    target = exact_reference(length_raw)
                    if target is not None:
                        stream = _PlannedStream(
                            data_start, _LengthMode.INDIRECT, indirect=target
                        )
                    else:
                        stream = _PlannedStream(data_start, _LengthMode.INVALID)

    inspection: FragmentInspection | None = None
    inspection_error: Caj2pdfError | None = None
    try:
        inspection = inspect_head(head, pdf_span, 0, limits)
    except Caj2pdfError as exc:
        inspection_error = exc
    return PlannedObject(
        scalar=scalar,
        stream=stream,
        inspection=inspection,
        inspection_error=inspection_error,
    )


def finish_planned_object(
    source: RangedSource,
    pdf_span: PdfRange,
    expected: PdfRef,
    planned: PlannedObject,
    limits: Limits,
    cancellation: Cancellation,
    resolve_length: Callable[[PdfRef], int | None],
) -> FragmentInspection:
    """Verify a planned stream tail and return the deferred inspection (`mod.rs:3279-3318`)."""
    if planned.stream is not None:
        stream = planned.stream
        reader = Reader(source, pdf_span, limits, cancellation)
        length: int | None
        if stream.mode is _LengthMode.NO_DICTIONARY:
            raise reader.malformed(0, expected, "stream lacks dictionary")
        if stream.mode is _LengthMode.MISSING:
            raise reader.malformed(0, expected, "stream lacks Length")
        if stream.mode is _LengthMode.DIRECT:
            length = stream.direct
        elif stream.mode is _LengthMode.INDIRECT:
            assert stream.indirect is not None
            length = resolve_length(stream.indirect)
        else:
            length = None
        if length is None:
            raise reader.malformed(0, expected, "stream Length does not resolve")
        after_data = stream.data_start + length
        if after_data > U64_MAX:
            raise reader.malformed(0, expected, "stream extent overflows")
        rest = reader.check_stream_tail(after_data, expected)
        rest = reader.skip_space(rest)
        if rest != pdf_span.length:
            raise reader.malformed(
                rest, expected, "fragment has trailing non-whitespace bytes"
            )
    if planned.inspection_error is not None:
        raise planned.inspection_error
    assert planned.inspection is not None
    return planned.inspection


def inspect_generated_object(data: bytes, limits: Limits) -> FragmentInspection:
    """Inspect a generated indirect PDF object (`mod.rs:3323-3334`)."""
    try:
        head = parse_object_head(data)
    except ParseError:
        raise invalid("generated PDF object does not parse") from None
    return inspect_head(head, PdfRange(offset=0, length=len(data)), 0, limits)


__all__ = [
    "CATALOG_KIND",
    "OTHER_KIND",
    "CatalogKind",
    "FragmentInspection",
    "FragmentKind",
    "OtherKind",
    "PageKind",
    "PagesKind",
    "PlannedObject",
    "finish_planned_object",
    "inspect_generated_object",
    "inspect_head",
    "parse_planned_object",
]
