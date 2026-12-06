"""Top-level document conversion entrypoint (`operations/convert.rs`).

Ported from caj2pdf-rust `crates/caj2pdf-core/src/operations/convert.rs` (MIT licence).
Supports PDF pass-through & TTKN decryption, CAJ reconstruction (including
`--allow-damaged` blank-page substitution), KDH decoding, HN/C8 image-based
composition (Type-0 JBIG1, Type-1/Type-2 JPEG, and Type-3 JBIG2), and C8/HN-B
native text composition with caller-supplied OpenType fonts.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .caj import convert_caj
from .detect import InputFormat, Observer, Progress, detect_source, refused
from .error import U64_MAX, Caj2pdfError, ErrorKind, invalid, unsupported
from .hnc8.appinfo import ApplicationInfoReport
from .hnc8.compose import CompletePagesVisitor, ComposeOptions, uses_native_text
from .hnc8.compose_native import C8FontSource, C8FontSources, convert_document_pdf
from .hnc8.container import Hnc8Reader, Variant
from .hnc8.native_glyphs import NativeFontGlyphAlias
from .hnc8.native_page import (
    C8PageFonts,
    NativeDecorationGlyph,
    NativeSymbolGlyph,
    SymbolFontIdentity,
)
from .hnc8.outline import OutlineReport
from .iosrc import (
    NEVER_CANCEL,
    ByteSink,
    Cancellation,
    RangedSource,
)
from .jbig2 import TextHeaderPolicy
from .kdh import convert_kdh
from .limits import Limits
from .pdf import FontEmbedding, TtknResponse, convert_ttkn, copy_pdf_range, pdf_range
from .pdf.types import OmittedPage

FONTS_REQUIRE_HNC8 = "explicit native font resources require converting a C8 or HN-B document"


@dataclass
class Fonts:
    """Caller-supplied OpenType fonts for native C8/HN-B text (`operations/convert.rs:32-52`)."""

    sources: list[C8FontSource] = field(default_factory=list)
    roles: C8PageFonts | None = None
    embedding: FontEmbedding = FontEmbedding.SUBSET
    glyph_aliases: list[NativeFontGlyphAlias] = field(default_factory=list)
    symbol_glyphs: list[NativeSymbolGlyph] = field(default_factory=list)
    symbol_font: SymbolFontIdentity | None = None
    decoration_glyphs: list[NativeDecorationGlyph] = field(default_factory=list)
    decoration_font: SymbolFontIdentity | None = None


@dataclass(frozen=True)
class ConvertOptions:
    """Options for `convert` (`operations/convert.rs:55-86`)."""

    format: InputFormat | None = None
    include_bookmarks: bool = True
    allow_damaged: bool = False
    text_header_policy: TextHeaderPolicy = TextHeaderPolicy.HNC8_UNUSED_REFINEMENT_TEMPLATE
    fonts: Fonts | None = None


@dataclass(frozen=True)
class ImageCounts:
    """Counts of emitted unique images by codec (`operations/convert.rs`)."""

    type0: int = 0
    jpeg: int = 0
    type3: int = 0


@dataclass
class ConversionReport:
    """Summary returned by `convert` (`operations/convert.rs:106-126`)."""

    format: InputFormat
    variant: Variant | None = None
    input_bytes_read: int = 0
    output_bytes_written: int = 0
    pages_converted: int = 0
    substituted_glyphs: int = 0
    bookmarks_written: int = 0
    omitted_pages: list[OmittedPage] = field(default_factory=list)
    images: ImageCounts = field(default_factory=ImageCounts)
    outline: OutlineReport = field(default_factory=OutlineReport)
    application_info: ApplicationInfoReport = field(default_factory=ApplicationInfoReport)


def convert(
    source: RangedSource,
    sink: ByteSink,
    limits: Limits | None = None,
    cancellation: Progress | Cancellation = NEVER_CANCEL,
    options: ConvertOptions | None = None,
) -> ConversionReport:
    """Convert `source` to a PDF stream written to `sink` (`operations/convert.rs:178-186`)."""
    return _convert_inner(source, sink, options, None, limits, cancellation)


def convert_with_ttkn_response(
    source: RangedSource,
    sink: ByteSink,
    response: TtknResponse,
    limits: Limits | None = None,
    cancellation: Progress | Cancellation = NEVER_CANCEL,
    options: ConvertOptions | None = None,
) -> ConversionReport:
    """Convert a measured TTKN encrypted PDF using an explicit server response.

    Ported from `operations/convert.rs:192-201`. Never contacts any network
    endpoint and never includes `response` in error messages.
    """
    return _convert_inner(source, sink, options, response, limits, cancellation)


def _convert_inner(
    source: RangedSource,
    sink: ByteSink,
    options: ConvertOptions | None,
    response: TtknResponse | None,
    limits: Limits | None,
    cancellation: Progress | Cancellation,
) -> ConversionReport:
    resolved_limits = Limits() if limits is None else limits
    resolved_options = ConvertOptions() if options is None else options

    observer = Observer(cancellation)
    tracked = observer.track(source)
    detection = observer.resolve(tracked, resolved_options.format, resolved_limits)

    if resolved_options.fonts is not None and detection.format not in (
        InputFormat.HN,
        InputFormat.C8,
    ):
        raise invalid(FONTS_REQUIRE_HNC8)
    if response is not None and detection.format is not InputFormat.PDF:
        raise invalid("TTKN response requires a PDF input")

    if detection.format is InputFormat.PDF:
        span = pdf_range(tracked.size(), detection.header_offset)
        if response is not None:
            summary = convert_ttkn(tracked, sink, span, response, resolved_limits, observer)
        else:
            summary = copy_pdf_range(tracked, sink, span, resolved_limits, observer)
        return ConversionReport(
            format=InputFormat.PDF,
            input_bytes_read=min(U64_MAX, detection.bytes_read + summary.input_bytes_read),
            output_bytes_written=summary.output_bytes_written,
            pages_converted=summary.pages_converted,
            bookmarks_written=summary.bookmarks_written,
        )

    if detection.format is InputFormat.CAJ:
        caj_summary = convert_caj(
            tracked,
            sink,
            resolved_limits,
            observer,
            include_bookmarks=resolved_options.include_bookmarks,
            allow_damaged=resolved_options.allow_damaged,
        )
        return ConversionReport(
            format=InputFormat.CAJ,
            input_bytes_read=min(U64_MAX, detection.bytes_read + caj_summary.input_bytes_read),
            output_bytes_written=caj_summary.output_bytes_written,
            pages_converted=caj_summary.pages_converted,
            bookmarks_written=caj_summary.bookmarks_written,
            omitted_pages=caj_summary.omitted_pages,
        )

    if detection.format is InputFormat.KDH:
        summary = convert_kdh(tracked, sink, resolved_limits, observer)
        return ConversionReport(
            format=InputFormat.KDH,
            input_bytes_read=min(U64_MAX, detection.bytes_read + summary.input_bytes_read),
            output_bytes_written=summary.output_bytes_written,
            pages_converted=summary.pages_converted,
            bookmarks_written=summary.bookmarks_written,
        )

    if detection.format in (InputFormat.HN, InputFormat.C8):
        font_sources: C8FontSources | None = None
        if resolved_options.fonts is not None:
            f_opt = resolved_options.fonts
            if f_opt.roles is None:
                raise invalid("C8 font resources require explicit roles")
            for f_src in f_opt.sources:
                resolved_limits.check_input_size(f_src.source.size())
            font_sources = C8FontSources(
                sources=f_opt.sources,
                roles=f_opt.roles,
                embedding=f_opt.embedding,
                glyph_aliases=f_opt.glyph_aliases,
                symbol_glyphs=f_opt.symbol_glyphs,
                symbol_font=f_opt.symbol_font,
                decoration_glyphs=f_opt.decoration_glyphs,
                decoration_font=f_opt.decoration_font,
            )
        composed = convert_document_pdf(
            tracked,
            sink,
            fonts=font_sources,
            options=ComposeOptions(
                include_bookmarks=resolved_options.include_bookmarks,
                text_header_policy=resolved_options.text_header_policy,
            ),
            limits=resolved_limits,
            cancellation=observer,
            visitor=CompletePagesVisitor(),
        )
        total_in = min(U64_MAX, detection.bytes_read + composed.summary.input_bytes_read)
        return ConversionReport(
            format=detection.format,
            variant=composed.source_variant,
            input_bytes_read=total_in,
            output_bytes_written=composed.summary.output_bytes_written,
            pages_converted=composed.summary.pages_converted,
            substituted_glyphs=composed.summary.substituted_glyphs,
            bookmarks_written=composed.summary.bookmarks_written,
            images=ImageCounts(
                type0=composed.type0_images,
                jpeg=composed.jpeg_images,
                type3=composed.type3_images,
            ),
            outline=composed.outline,
            application_info=composed.application_info,
        )

    if detection.format in (InputFormat.NH, InputFormat.TEB, InputFormat.CAA):
        raise refused()

    raise unsupported(0, f"{detection.format.name} conversion is not implemented in this build")


def needs_fonts(
    source: RangedSource,
    limits: Limits | None = None,
    cancellation: Progress | Cancellation = NEVER_CANCEL,
) -> bool:
    """Whether `convert` would route `source` to native text composition (`convert.rs:321-335`)."""
    resolved_limits = Limits() if limits is None else limits
    observer = Observer(cancellation)
    tracked = observer.track(source)
    try:
        detection = detect_source(tracked, resolved_limits, observer)
    except Caj2pdfError as err:
        if err.kind in (ErrorKind.CANCELLED, ErrorKind.IO):
            raise
        return False
    if detection is None or detection.format not in (InputFormat.HN, InputFormat.C8):
        return False
    return uses_native_text(tracked, resolved_limits, observer)


def native_font_mode(
    source: RangedSource,
    limits: Limits | None = None,
    cancellation: Progress | Cancellation = NEVER_CANCEL,
) -> int | None:
    """Native rendering mode when `source` needs fonts, else `None` (`convert.rs:339-354`)."""
    resolved_limits = Limits() if limits is None else limits
    if not needs_fonts(source, resolved_limits, cancellation):
        return None
    observer = Observer(cancellation)
    tracked = observer.track(source)
    return Hnc8Reader.open(tracked, resolved_limits, observer).header.native_mode


__all__ = [
    "FONTS_REQUIRE_HNC8",
    "ConversionReport",
    "ConvertOptions",
    "Fonts",
    "ImageCounts",
    "OmittedPage",
    "convert",
    "convert_with_ttkn_response",
    "native_font_mode",
    "needs_fonts",
]
