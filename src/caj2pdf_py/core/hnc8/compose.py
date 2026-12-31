"""HN/C8 image-only page composition, duplicate verification and outline/Info export.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/hnc8/compose.rs` and
`crates/caj2pdf-core/src/hnc8/compose/route.rs` (MIT licence).
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Protocol

from ..bookmarks import Bookmark, BookmarkVisitor
from ..error import (
    Caj2pdfError,
    ErrorKind,
    Hnc8Context,
    Hnc8Stage,
    Jbig2Context,
    NoContext,
    Stage,
    VariantName,
    invalid,
    limit,
    unsupported,
)
from ..iosrc import (
    NEVER_CANCEL,
    ByteCounter,
    ByteSink,
    Cancellation,
    CountingSource,
    RangedSource,
    read_exact_at,
    read_payload,
)
from ..jbig1 import Type0Decoder, Type0Info, Type0Span, read_type0_info
from ..jbig2 import TextHeaderAnomaly, TextHeaderPolicy
from ..limits import Limits
from ..pdf import (
    MAX_PAGE_IMAGE_PLACEMENTS,
    BilevelImageSpec,
    BookmarkView,
    ImageEncoding,
    ImageObject,
    ImagePlacement,
    ImageSpec,
    PageSpec,
    PdfDocument,
    PdfWriteSummary,
)
from ..qm import CONTEXT_COUNT, ContextBank
from .appinfo import ApplicationInfoReport, application_info_report
from .container import Header, Hnc8Reader, ImageRecord, PageRecord, Variant
from .jpeg import JpegColor, JpegInfo, read_type2_jpeg_info
from .native_page import admits_native_mode
from .outline import OutlineReport, visit_bookmarks
from .placement import (
    EmpiricalPageGeometry,
    empirical_image_transform,
    empirical_page_from_pixels,
    source_image_transform,
    source_page_geometry,
)
from .structure import TextFraming, inspect_text
from .text import read_coordinates
from .type3_image import CheckedType3, Type3Stores, emit_type3, preflight_type3

_MAX_HNA_OUTLINE_DEPTH = 64
_REPEAT_COMPARE_CHUNK = 1024


@dataclass(frozen=True)
class _At:
    """Conversion error locator (`struct At`, `hnc8.rs:86-153` & `compose.rs:137-153`)."""

    variant: Variant | None = None
    page: int | None = None
    image: int | None = None
    offset: int | None = None

    def with_offset(self, offset: int) -> _At:
        return replace(self, offset=offset)

    @classmethod
    def for_page(cls, header: Header, page: PageRecord) -> _At:
        return cls(
            variant=header.variant,
            page=page.page_number,
            image=None,
            offset=page.row_offset,
        )

    def for_image(self, record: ImageRecord) -> _At:
        return replace(
            self,
            image=record.image_number,
            offset=record.descriptor_offset,
        )

    def locate(self, stage: Stage, error: Caj2pdfError) -> Caj2pdfError:
        var_name: VariantName | None = (
            None if self.variant is None else self.variant.as_str()  # type: ignore[assignment]
        )
        ctx = error.context
        if isinstance(ctx, NoContext):
            new_ctx = Hnc8Context(
                variant=var_name,
                page=self.page,
                image=self.image,
                segment=None,
                stage=stage,
            )
        elif isinstance(ctx, Jbig2Context):
            new_ctx = Hnc8Context(
                variant=var_name,
                page=self.page,
                image=self.image,
                segment=ctx.segment,
                stage=stage,
            )
        elif isinstance(ctx, Hnc8Context):
            new_ctx = Hnc8Context(
                variant=ctx.variant if ctx.variant is not None else var_name,
                page=ctx.page if ctx.page is not None else self.page,
                image=ctx.image if ctx.image is not None else self.image,
                segment=ctx.segment,
                stage=ctx.stage if ctx.stage is not None else stage,
            )
        else:
            return error

        located = error.within(new_ctx)
        if located.offset is None and self.offset is not None:
            located = located.with_offset(self.offset)
        return located


def _unsupported_unlocated(reason: str) -> Caj2pdfError:
    """`compose::unsupported` (`compose.rs:156-158`): unlocated `UnsupportedFormat`."""
    err = unsupported(0, reason)
    err.offset = None
    return err


@dataclass(frozen=True)
class ComposeOptions:
    """Options controlling `convert_source_pages_pdf` (`compose.rs:48-55`)."""

    include_bookmarks: bool = False
    text_header_policy: TextHeaderPolicy = TextHeaderPolicy.STRICT


@dataclass(frozen=True)
class ComposedImage:
    """Validated image descriptor and its PDF placement (`compose.rs:80-91`)."""

    record: ImageRecord
    visible_width: int
    display_width: int
    height: int
    transform: tuple[float, float, float, float, float, float]
    duplicate_of: int | None = None
    type3_text_header_anomaly: TextHeaderAnomaly | None = None
    _type0: Type0Info | None = field(default=None, repr=False)
    _jpeg: JpegInfo | None = field(default=None, repr=False)
    _type3: CheckedType3 | None = field(default=None, repr=False)


@dataclass(frozen=True)
class ComposePage:
    """Per-source-row composition outcome (`compose.rs:97-102`)."""

    source: PageRecord
    output_page: int | None
    size: PageSpec | None
    images: tuple[ComposedImage, ...]


class ComposeVisitor(Protocol):
    """Receives each source row in container order (`compose.rs:106-108`)."""

    def page(self, page: ComposePage) -> None: ...


class NoopComposeVisitor:
    """Default visitor accepting omitted HN-B empty rows (`impl ComposeVisitor for ()`)."""

    def page(self, page: ComposePage) -> None:
        del page


class CompletePagesVisitor:
    """Rejects omitted image-less HN-B source rows (`CompletePages`, `convert.rs:247-257`)."""

    def page(self, page: ComposePage) -> None:
        if page.output_page is None:
            raise _unsupported_unlocated(
                "HN/C8 conversion cannot omit source pages without image content"
            )


@dataclass
class ComposeReport:
    """Totals returned by `convert_source_pages_pdf` (`compose.rs:118-135`)."""

    summary: PdfWriteSummary
    source_variant: Variant
    source_pages: int
    output_pages: int = 0
    no_image_pages: int = 0
    type0_images: int = 0
    jpeg_images: int = 0
    type3_images: int = 0
    duplicate_image_records: int = 0
    outline: OutlineReport = field(default_factory=OutlineReport)
    application_info: ApplicationInfoReport = field(default_factory=ApplicationInfoReport)


class _XyzOutlineSink(BookmarkVisitor):
    """Writes HN-A outline items with `/XYZ null null null` (`compose.rs:69-75`)."""

    def __init__(self, document: PdfDocument) -> None:
        self._document = document

    def visit(self, bookmark: Bookmark) -> None:
        self._document.add_bookmark_with_view(bookmark, BookmarkView.XYZ)


def uses_native_text(
    source: RangedSource,
    limits: Limits | None = None,
    cancellation: Cancellation = NEVER_CANCEL,
) -> bool:
    """Detect whether `source` requires native C8/HN-B text rendering (`route.rs:32-76`)."""
    resolved = Limits() if limits is None else limits
    try:
        resolved.validate()
    except Caj2pdfError as err:
        raise _At().locate(Hnc8Stage.PREFLIGHT, err) from None

    try:
        reader = Hnc8Reader.open(source, resolved, cancellation)
    except Caj2pdfError as err:
        if err.kind in (ErrorKind.CANCELLED, ErrorKind.IO):
            raise _At().locate(Hnc8Stage.CONTAINER, err) from None
        return False

    header = reader.header
    # HN-B image composition never reads text records. Walk the page index
    # even for unknown modes so JPEG-only files still work without losing text.
    native_mode = admits_native_mode(header)
    if header.variant is not Variant.HN_B and not native_mode:
        return False

    while True:
        try:
            page = reader.next_page()
            if page is None:
                return False
            while reader.next_image() is not None:
                pass
        except Caj2pdfError as err:
            if err.kind in (ErrorKind.CANCELLED, ErrorKind.IO):
                raise _At(variant=header.variant).locate(Hnc8Stage.CONTAINER, err) from None
            return False

        if page.text.length == 0:
            continue
        if header.variant is Variant.HN_B:
            if not native_mode:
                raise _At.for_page(header, page).locate(
                    Hnc8Stage.PREFLIGHT, _unsupported_unlocated("unsupported HN-B native text mode")
                )
            return True
        try:
            st = inspect_text(reader)
        except Caj2pdfError as err:
            if err.kind in (ErrorKind.CANCELLED, ErrorKind.IO):
                raise _At(variant=header.variant, page=page.page_number).locate(
                    Hnc8Stage.TEXT, err
                ) from None
            return True
        return st.framing is TextFraming.NATIVE


def _verify_repeated_image(
    source: RangedSource,
    original: ImageRecord,
    repeated: ImageRecord,
    image_at: _At,
    limits: Limits,
    cancellation: Cancellation,
) -> None:
    """Verify byte-for-byte equality of a repeated image descriptor (`compose.rs:249-296`)."""
    if (
        original.record_type != repeated.record_type
        or original.payload.length != repeated.payload.length
    ):
        raise image_at.locate(
            Hnc8Stage.HEADERS,
            _unsupported_unlocated("repeated image type or length differs"),
        )
    chunk_cap = max(1, min(_REPEAT_COMPARE_CHUNK, limits.io_chunk_bytes))
    length = repeated.payload.length
    done = 0
    while done < length:
        step = min(length - done, chunk_cap)
        try:
            left = read_exact_at(
                source, original.payload.offset + done, step, limits, cancellation
            )
            right = read_exact_at(
                source, repeated.payload.offset + done, step, limits, cancellation
            )
        except Caj2pdfError as err:
            raise image_at.locate(Hnc8Stage.HEADERS, err) from None
        if left != right:
            raise image_at.with_offset(repeated.payload.offset + done).locate(
                Hnc8Stage.HEADERS,
                _unsupported_unlocated("repeated image payload differs"),
            )
        done += step


_COMPOSED_IMAGE_BYTES = 160
"""Approximate 64-bit Rust `size_of::<ComposedImage>()` for per-page allocation admission."""

_IMAGE_PLACEMENT_BYTES = 56
"""64-bit Rust `size_of::<ImagePlacement>()` (`ObjectId` + padding + `[f64; 6]`)."""


def _admit_page_images(
    page: PageRecord,
    element_bytes: tuple[int, ...],
    page_at: _At,
    limits: Limits,
) -> int:
    """Admit per-page image placement count & vector sizes up front (`compose.rs:332-354`)."""
    count = page.image_count
    if count > MAX_PAGE_IMAGE_PLACEMENTS:
        raise page_at.locate(
            Hnc8Stage.PREFLIGHT,
            limit("PDF image placements per page", MAX_PAGE_IMAGE_PLACEMENTS, count),
        )
    for elem in element_bytes:
        try:
            limits.check_allocation(count * elem)
        except Caj2pdfError as err:
            raise page_at.locate(Hnc8Stage.PREFLIGHT, err) from None
    return count


def convert_source_pages_pdf(
    source: RangedSource,
    sink: ByteSink,
    *,
    options: ComposeOptions | None = None,
    limits: Limits | None = None,
    cancellation: Cancellation = NEVER_CANCEL,
    visitor: ComposeVisitor | None = None,
    require_qm_table: bool = False,
) -> ComposeReport:
    """Convert HN/C8 image-bearing source pages into a PDF 1.7 stream (`compose.rs:552-806`)."""
    resolved_limits = Limits() if limits is None else limits
    resolved_options = ComposeOptions() if options is None else options
    active_visitor: ComposeVisitor = NoopComposeVisitor() if visitor is None else visitor

    try:
        resolved_limits.validate()
    except Caj2pdfError as err:
        raise _At().locate(Hnc8Stage.PREFLIGHT, err) from None

    bytes_read = ByteCounter(0)
    counted = CountingSource(source, bytes_read)

    try:
        reader = Hnc8Reader.open(counted, resolved_limits, cancellation)
    except Caj2pdfError as err:
        raise _At().locate(Hnc8Stage.CONTAINER, err) from None

    header = reader.header
    doc_at = _At(variant=header.variant, offset=0)

    try:
        document = PdfDocument(sink, resolved_limits, cancellation)
    except Caj2pdfError as err:
        raise doc_at.locate(Hnc8Stage.PDF, err) from None

    report = ComposeReport(
        summary=PdfWriteSummary(0, 0, 0),
        source_variant=header.variant,
        source_pages=header.page_count,
    )
    if resolved_options.include_bookmarks and header.variant is not Variant.HN_A:
        report.outline.unverified = True

    shared_contexts: ContextBank | None = None
    type3_stores = Type3Stores()

    while True:
        try:
            page = reader.next_page()
        except Caj2pdfError as err:
            raise doc_at.locate(Hnc8Stage.CONTAINER, err) from None
        if page is None:
            break

        page_at = _At.for_page(header, page)
        if header.variant is Variant.HN_B and page.text.length:
            raise page_at.locate(
                Hnc8Stage.PREFLIGHT,
                _unsupported_unlocated("image-only output would omit HN-B text"),
            )
        if page.image_count == 0:
            if header.variant is not Variant.HN_B:
                raise page_at.locate(
                    Hnc8Stage.PREFLIGHT,
                    _unsupported_unlocated("image-only output has no image to draw"),
                )
            report.no_image_pages += 1
            try:
                active_visitor.page(ComposePage(page, None, None, ()))
            except Caj2pdfError as err:
                raise page_at.locate(Hnc8Stage.VISITOR, err) from None
            continue

        if header.variant is Variant.HN_B and page.image_count != 1:
            raise page_at.locate(
                Hnc8Stage.PREFLIGHT,
                _unsupported_unlocated("HN-B image-bearing rows require exactly one JPEG"),
            )

        count = _admit_page_images(
            page,
            (_COMPOSED_IMAGE_BYTES, _IMAGE_PLACEMENT_BYTES),
            page_at,
            resolved_limits,
        )

        page_geom: EmpiricalPageGeometry | None = None
        coords = []
        if header.variant is not Variant.HN_B:
            try:
                text_coords = read_coordinates(
                    counted, header, page, resolved_limits, cancellation
                )
            except Caj2pdfError as err:
                raise page_at.with_offset(page.text.offset).locate(
                    Hnc8Stage.TEXT, err
                ) from None
            coords = text_coords.coordinates
            if not coords or count % len(coords) != 0:
                raise page_at.locate(
                    Hnc8Stage.TEXT,
                    _unsupported_unlocated(
                        "image descriptor count is not a complete coordinate group"
                    ),
                )
            raw_size = (
                text_coords.page_size
                if text_coords.page_size is not None
                else header.page_size
            )
            if raw_size is None:
                raise page_at.locate(
                    Hnc8Stage.GEOMETRY,
                    _unsupported_unlocated("missing declared source page size"),
                )
            try:
                page_geom = source_page_geometry(raw_size)
            except Caj2pdfError as err:
                raise page_at.locate(Hnc8Stage.GEOMETRY, err) from None

        # --- Stream & preflight descriptors on this page before emitting PDF bytes ---
        composed: list[ComposedImage] = []
        while True:
            try:
                rec = reader.next_image()
            except Caj2pdfError as err:
                raise page_at.locate(Hnc8Stage.CONTAINER, err) from None
            if rec is None:
                break
            idx = len(composed)
            image_at = page_at.for_image(rec)
            if header.variant is not Variant.HN_B and idx >= len(coords):
                orig = composed[idx % len(coords)]
                _verify_repeated_image(
                    counted, orig.record, rec, image_at, resolved_limits, cancellation
                )
                composed.append(
                    ComposedImage(
                        record=rec,
                        visible_width=orig.visible_width,
                        display_width=orig.display_width,
                        height=orig.height,
                        transform=orig.transform,
                        duplicate_of=orig.record.image_number,
                    )
                )
                continue

            if rec.record_type == 0 and header.variant is not Variant.HN_B:
                if require_qm_table:
                    raise image_at.locate(
                        Hnc8Stage.HEADERS,
                        invalid("type-0 image requires a caller QM table"),
                    )
                span = Type0Span(0, rec.payload.offset, rec.payload.length)
                try:
                    t0_info = read_type0_info(
                        counted, span, resolved_limits, cancellation
                    )
                except Caj2pdfError as err:
                    raise image_at.locate(Hnc8Stage.HEADERS, err) from None
                assert page_geom is not None
                try:
                    ctm = source_image_transform(page_geom, coords[idx])
                except Caj2pdfError as err:
                    raise image_at.locate(Hnc8Stage.GEOMETRY, err) from None
                # Type-0 rows are top-first: flip vertical axis (`compose.rs:710-720`).
                flipped = (ctm[0], ctm[1], ctm[2], -ctm[3], ctm[4], ctm[5] + ctm[3])
                composed.append(
                    ComposedImage(
                        record=rec,
                        visible_width=t0_info.width,
                        display_width=t0_info.width,
                        height=t0_info.height,
                        transform=flipped,
                        _type0=t0_info,
                    )
                )
            elif rec.record_type == 3:
                checked_t3 = preflight_type3(
                    counted,
                    rec,
                    image_at,
                    resolved_options.text_header_policy,
                    resolved_limits,
                    cancellation,
                )
                t3_page = checked_t3.page()
                if header.variant is Variant.HN_B:
                    try:
                        page_geom = empirical_page_from_pixels(t3_page.width, t3_page.height)
                        ctm = empirical_image_transform(page_geom, t3_page.width, t3_page.height)
                    except Caj2pdfError as err:
                        raise image_at.locate(Hnc8Stage.GEOMETRY, err) from None
                else:
                    assert page_geom is not None
                    try:
                        ctm = source_image_transform(page_geom, coords[idx])
                    except Caj2pdfError as err:
                        raise image_at.locate(Hnc8Stage.GEOMETRY, err) from None
                # Type-3 JBIG2 rows are top-first: flip vertical axis (`compose.rs:710-720`).
                flipped = (ctm[0], ctm[1], ctm[2], -ctm[3], ctm[4], ctm[5] + ctm[3])
                composed.append(
                    ComposedImage(
                        record=rec,
                        visible_width=t3_page.width,
                        display_width=t3_page.width,
                        height=t3_page.height,
                        transform=flipped,
                        _type3=checked_t3,
                    )
                )
            elif rec.record_type in (1, 2) and not (
                header.variant is Variant.HN_B and rec.record_type == 1
            ):
                try:
                    jpeg_info = read_type2_jpeg_info(
                        counted, rec, resolved_limits, cancellation
                    )
                except Caj2pdfError as err:
                    raise image_at.locate(Hnc8Stage.HEADERS, err) from None
                if header.variant is Variant.HN_B:
                    try:
                        page_geom = empirical_page_from_pixels(
                            jpeg_info.width, jpeg_info.height
                        )
                        ctm = empirical_image_transform(
                            page_geom, jpeg_info.width, jpeg_info.height
                        )
                    except Caj2pdfError as err:
                        raise image_at.locate(Hnc8Stage.GEOMETRY, err) from None
                else:
                    assert page_geom is not None
                    try:
                        ctm = source_image_transform(page_geom, coords[idx])
                    except Caj2pdfError as err:
                        raise image_at.locate(Hnc8Stage.GEOMETRY, err) from None
                    # Type-1 JPEG is top-first; Type-2 JPEG is bottom-first (`compose.rs:710-720`).
                    if rec.record_type != 2:
                        ctm = (ctm[0], ctm[1], ctm[2], -ctm[3], ctm[4], ctm[5] + ctm[3])
                composed.append(
                    ComposedImage(
                        record=rec,
                        visible_width=jpeg_info.width,
                        display_width=jpeg_info.width,
                        height=jpeg_info.height,
                        transform=ctm,
                        _jpeg=jpeg_info,
                    )
                )
            else:
                raise image_at.locate(
                    Hnc8Stage.HEADERS,
                    _unsupported_unlocated("image record type"),
                )

        # --- Emit unique XObjects and the page ---
        assert page_geom is not None
        placements: list[ImagePlacement] = []
        for pos, item in enumerate(composed):
            if item.duplicate_of is not None:
                orig_anomaly = composed[item.duplicate_of - 1].type3_text_header_anomaly
                if orig_anomaly is not None:
                    composed[pos] = replace(item, type3_text_header_anomaly=orig_anomaly)
                report.duplicate_image_records += 1
                continue
            rec = item.record
            image_at = page_at.for_image(rec)
            payload_at = image_at.with_offset(rec.payload.offset)
            if item._type0 is not None:
                t0 = item._type0
                if shared_contexts is None:
                    try:
                        shared_contexts = ContextBank(
                            CONTEXT_COUNT, limits=resolved_limits
                        )
                    except Caj2pdfError as err:
                        raise image_at.locate(Hnc8Stage.DECODE, err) from None
                try:
                    payload = read_payload(
                        counted,
                        rec.payload.offset,
                        rec.payload.length,
                        resolved_limits,
                        cancellation,
                    )
                except Caj2pdfError as err:
                    raise payload_at.locate(Hnc8Stage.DECODE, err) from None
                try:
                    bw = document.begin_bilevel_image(
                        BilevelImageSpec(t0.width, t0.height, t0.dib_stride)
                    )
                except Caj2pdfError as err:
                    raise image_at.locate(Hnc8Stage.PDF, err) from None
                span = Type0Span(0, rec.payload.offset, rec.payload.length)
                try:
                    dec = Type0Decoder(
                        payload,
                        span,
                        bw,
                        contexts=shared_contexts,
                        limits=resolved_limits,
                        cancellation=cancellation,
                    )
                    while dec.decode_next_row():
                        pass
                    dec.finish()
                except Caj2pdfError as err:
                    raise image_at.locate(Hnc8Stage.DECODE, err) from None
                try:
                    img_obj: ImageObject = bw.finish()
                except Caj2pdfError as err:
                    raise image_at.locate(Hnc8Stage.PDF, err) from None
                report.type0_images += 1
            elif item._type3 is not None:
                try:
                    payload = read_payload(
                        counted,
                        rec.payload.offset,
                        rec.payload.length,
                        resolved_limits,
                        cancellation,
                    )
                except Caj2pdfError as err:
                    raise payload_at.locate(Hnc8Stage.DECODE, err) from None
                img_obj, anomaly = emit_type3(
                    payload,
                    document,
                    type3_stores,
                    item._type3,
                    image_at,
                    resolved_limits,
                    cancellation,
                )
                composed[pos] = replace(item, type3_text_header_anomaly=anomaly)
                report.type3_images += 1
            else:
                assert item._jpeg is not None
                encoding = (
                    ImageEncoding.JPEG_GRAY8
                    if item._jpeg.color is JpegColor.GRAY
                    else ImageEncoding.JPEG_RGB8
                )
                try:
                    img_obj = document.add_image(
                        counted,
                        rec.payload.offset,
                        rec.payload.length,
                        ImageSpec(item._jpeg.width, item._jpeg.height, encoding),
                    )
                except Caj2pdfError as err:
                    raise payload_at.locate(Hnc8Stage.PDF, err) from None
                report.jpeg_images += 1
            placements.append(ImagePlacement(img_obj, item.transform))

        try:
            out_index = document.add_placed_page(page_geom.size, placements)
        except Caj2pdfError as err:
            raise page_at.locate(Hnc8Stage.PDF, err) from None

        report.output_pages += 1
        try:
            active_visitor.page(
                ComposePage(page, out_index + 1, page_geom.size, tuple(composed))
            )
        except Caj2pdfError as err:
            raise page_at.locate(Hnc8Stage.VISITOR, err) from None

    if report.output_pages == 0:
        raise doc_at.locate(
            Hnc8Stage.PREFLIGHT,
            _unsupported_unlocated("image-only output has no image to draw"),
        )

    if resolved_options.include_bookmarks and header.variant is Variant.HN_A:
        try:
            report.outline = visit_bookmarks(
                reader,
                _MAX_HNA_OUTLINE_DEPTH,
                report.output_pages,
                lambda p: p - 1,
                _XyzOutlineSink(document),
            )
        except Caj2pdfError as err:
            raise doc_at.locate(Hnc8Stage.CONTAINER, err) from None

    try:
        app_report = application_info_report(reader)
    except Caj2pdfError as err:
        raise doc_at.locate(Hnc8Stage.CONTAINER, err) from None
    report.application_info = app_report

    pkg = app_report.info
    info_entries: list[tuple[str, str | None]] = [
        ("CNKI_DOI", None if pkg is None else pkg.doi),
        ("CNKI_URL", None if pkg is None else pkg.url),
    ]
    try:
        summary = document.finish_with_info(info_entries)
    except Caj2pdfError as err:
        raise doc_at.locate(Hnc8Stage.PDF, err) from None

    summary.input_bytes_read = bytes_read.value
    report.summary = summary
    return report


__all__ = [
    "CompletePagesVisitor",
    "ComposeOptions",
    "ComposePage",
    "ComposeReport",
    "ComposeVisitor",
    "ComposedImage",
    "NoopComposeVisitor",
    "convert_source_pages_pdf",
    "uses_native_text",
]
