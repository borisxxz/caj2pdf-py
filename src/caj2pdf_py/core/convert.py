"""Top-level document conversion entrypoint (`operations/convert.rs`).

Ported from caj2pdf-rust `crates/caj2pdf-core/src/operations/convert.rs` (MIT licence).
Currently supports HN and C8 image-based documents (Type-0 JBIG1, Type-1/Type-2
JPEG, and Type-3 JBIG2); PDF/KDH (Stage 5), CAJ (Stage 6) and native C8/HN-B
text pages (Stage 7) follow in subsequent stages.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .detect import InputFormat, Observer, Progress, refused
from .error import U64_MAX, unsupported
from .hnc8.appinfo import ApplicationInfoReport
from .hnc8.compose import (
    CompletePagesVisitor,
    ComposeOptions,
    convert_source_pages_pdf,
)
from .hnc8.container import Variant
from .hnc8.outline import OutlineReport
from .iosrc import (
    NEVER_CANCEL,
    ByteSink,
    Cancellation,
    RangedSource,
)
from .jbig2 import TextHeaderPolicy
from .limits import Limits


@dataclass(frozen=True)
class ConvertOptions:
    """Options for `convert` (`operations/convert.rs:55-86`)."""

    format: InputFormat | None = None
    include_bookmarks: bool = True
    text_header_policy: TextHeaderPolicy = TextHeaderPolicy.HNC8_UNUSED_REFINEMENT_TEMPLATE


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
    """Convert `source` to a PDF 1.7 stream written to `sink`."""
    resolved_limits = Limits() if limits is None else limits
    resolved_options = ConvertOptions() if options is None else options
    resolved_limits.validate()

    observer = Observer(cancellation)
    tracked = observer.track(source)
    detection = observer.resolve(tracked, resolved_options.format, resolved_limits)

    if detection.format in (InputFormat.HN, InputFormat.C8):
        # Match `compose/route.rs:105-119`: without caller fonts (Stage 7), route
        # directly to image composition without an extra `uses_native_text` pass.
        composed = convert_source_pages_pdf(
            tracked,
            sink,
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


__all__ = [
    "ConversionReport",
    "ConvertOptions",
    "ImageCounts",
    "convert",
]
