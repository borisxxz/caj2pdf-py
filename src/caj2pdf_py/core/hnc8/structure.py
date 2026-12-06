"""Structure-only diagnostics for unseen HN/C8 profiles.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/hnc8/structure.rs` (MIT licence).
Reuses `text.py` for compressed/raw framing and `native.py` for raw native records.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum, auto, unique

from ..error import U64_MAX, Caj2pdfError
from ..iosrc import Cancellation
from ..limits import Limits
from .container import Hnc8Reader, Location, Variant, read_fixed
from .inflate import TEXT_DECODER_RESERVATION_BYTES
from .native import NativeRecord, visit_native_records
from .text import DIRECT_HEADER_BYTES, FramedPageText, read_page_text

TRAILER_WINDOW = 32
"""Bytes at the end of the source that may hold the application-info trailer (appinfo.rs:30)."""

TRAILER_MARKER = b"APPINFOSIGN "
"""The trailer marker, including its trailing space (appinfo.rs:27)."""

TRAILER_MARKER_NAME = b"APPINFOSIGN"
"""The marker without the space; its presence marks a malformed trailer (appinfo.rs:28)."""

TRAILER_DEFECTS: tuple[str, str] = (
    "application-info trailer: marker is not followed by a final decimal offset",
    "application-info trailer: offset overflows 64 bits",
)
"""The trailer defects that make the application-info tail absent rather than a
failure (appinfo.rs:33-36)."""


@unique
class TextFraming(Enum):
    """The page-text framing accepted by the existing readers (structure.rs:18-31)."""

    NONE = auto()
    RAW = auto()
    RAW_PAIRED = auto()
    COMPRESS_TEXT = auto()
    LEGACY_24 = auto()
    NATIVE = auto()

    def as_str(self) -> str:
        return _FRAMING_LABELS[self]


_FRAMING_LABELS: dict[TextFraming, str] = {
    TextFraming.NONE: "none",
    TextFraming.RAW: "raw",
    TextFraming.RAW_PAIRED: "raw-paired",
    TextFraming.COMPRESS_TEXT: "compresstext",
    TextFraming.LEGACY_24: "legacy-24",
    TextFraming.NATIVE: "native",
}


@dataclass(frozen=True)
class TextStructure:
    """How a page's text span is framed, without any of its content (structure.rs:49-55)."""

    framing: TextFraming
    records: int
    decoded_length: int | None


@dataclass(frozen=True)
class ApplicationInfoTail:
    """The trailing application-info section; its contents are not parsed (structure.rs:59-65)."""

    offset: int
    length: int | None


@dataclass(frozen=True)
class Trailer:
    """A final `APPINFOSIGN <decimal offset>` marker (appinfo.rs:170-171)."""

    marker: int
    start: int


class _Discard:
    def visit(self, offset: int, record: NativeRecord) -> None:
        return None


def page_row_bytes(reader: Hnc8Reader) -> int:
    """Bytes per page-index row: 20, or 12 for the compact HN-B layout (structure.rs:78-80)."""
    return reader.page_row_bytes


def inspect_text(reader: Hnc8Reader) -> TextStructure:
    """Classify the current page's text with the reader that accepts it (structure.rs:89-136)."""
    header = reader.header
    limits: Limits = reader.limits
    cancellation: Cancellation = reader.cancellation
    loc = Location(header.variant, header.page_index.offset, None, None)
    current = reader.current_page
    if current is None:
        raise loc.malformed("no current page")
    page = current.page
    if page.text.length == 0:
        return TextStructure(TextFraming.NONE, 0, None)
    if header.variant is not Variant.HN_B:
        outcome = read_page_text(reader.source, header, page, limits, cancellation)
        if isinstance(outcome, FramedPageText):
            text = outcome.text
            if text.zlib_frame is None and text.page_size is not None:
                framing = TextFraming.RAW_PAIRED
            elif text.zlib_frame is None:
                framing = TextFraming.RAW
            elif text.zlib_frame.offset - page.text.offset == DIRECT_HEADER_BYTES:
                framing = TextFraming.COMPRESS_TEXT
            else:
                framing = TextFraming.LEGACY_24
            return TextStructure(
                framing,
                text.record_count,
                text.decoded_length if text.zlib_frame is not None else None,
            )
        if header.variant is Variant.C8:
            pass
        else:
            raise outcome.error
    records = visit_native_records(reader, _Discard())
    return TextStructure(TextFraming.NATIVE, records, None)


def application_info_tail(reader: Hnc8Reader) -> ApplicationInfoTail | None:
    """Find a trailing `APPINFOSIGN <decimal offset>` marker that ends the source."""
    size = reader.source.size()
    try:
        trailer = application_info_trailer(reader)
    except Caj2pdfError as error:
        if error.reason in TRAILER_DEFECTS:
            return None
        raise
    if trailer is None:
        return None
    start = trailer.start
    return ApplicationInfoTail(start, size - start if start < size else None)


def application_info_trailer(reader: Hnc8Reader) -> Trailer | None:
    """Locate a final `APPINFOSIGN <decimal start>` trailer in the last 32 bytes."""
    size = reader.source.size()
    loc = Location(reader.header.variant, 0, None, None)
    window_start = max(0, size - TRAILER_WINDOW)
    window = read_fixed(
        reader.source,
        reader.limits,
        reader.cancellation,
        window_start,
        size - window_start,
        loc.at(window_start),
        "application-info trailer",
    )
    digits = 0
    for byte in reversed(window):
        if not 0x30 <= byte <= 0x39:
            break
        digits += 1
    marker_at = len(window) - (digits + len(TRAILER_MARKER))
    marker_found = (
        marker_at >= 0 and window[marker_at : marker_at + len(TRAILER_MARKER)] == TRAILER_MARKER
    )
    if digits == 0 or not marker_found:
        at = window.find(TRAILER_MARKER_NAME)
        if at >= 0:
            raise loc.at(window_start + at).malformed(TRAILER_DEFECTS[0])
        return None
    marker = window_start + marker_at
    start = int(window[len(window) - digits :])
    if start > U64_MAX:
        raise loc.at(marker).malformed(TRAILER_DEFECTS[1])
    return Trailer(marker, start)


__all__ = [
    "TEXT_DECODER_RESERVATION_BYTES",
    "TRAILER_DEFECTS",
    "TRAILER_MARKER",
    "TRAILER_MARKER_NAME",
    "TRAILER_WINDOW",
    "ApplicationInfoTail",
    "TextFraming",
    "TextStructure",
    "Trailer",
    "application_info_tail",
    "application_info_trailer",
    "inspect_text",
    "page_row_bytes",
]
