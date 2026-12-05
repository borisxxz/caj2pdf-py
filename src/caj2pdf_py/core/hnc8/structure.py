"""Structure-only diagnostics for unseen HN/C8 profiles.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/hnc8/structure.rs` (MIT
licence).  Compressed and raw page-text framing now live in dedicated modules
(`inflate.py` and `text.py`); only the native record framing (`native.rs`)
remains private here until Stage 7 ports native text pages.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum, auto, unique
from typing import Protocol

from ..error import U64_MAX, Caj2pdfError
from ..iosrc import Cancellation
from ..limits import Limits
from .container import (
    Hnc8Reader,
    Location,
    Span,
    Variant,
    read_fixed,
)
from .inflate import TEXT_DECODER_RESERVATION_BYTES
from .text import DIRECT_HEADER_BYTES, FramedPageText, RawTextCoordinate, read_page_text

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


def _word(data: bytes | bytearray, at: int) -> int:
    return int.from_bytes(data[at : at + 2], "little")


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
    records = _visit_native_records(reader, _Discard())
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


# --- Private port of hnc8/native.rs:1-147 and 184-483 (record framing only; Stage 7) ---


@dataclass(frozen=True)
class _Control:
    tag: int
    value: int


@dataclass(frozen=True)
class _ExtendedControl:
    tag: int
    value: int
    words: tuple[int, int]


@dataclass(frozen=True)
class _Glyph:
    x: int
    y: int
    style: int
    code: int


@dataclass(frozen=True)
class _Drawing:
    tag: int
    style: int
    points: tuple[tuple[int, int], tuple[int, int]]


@dataclass(frozen=True)
class _Image:
    words: tuple[int, ...]


@dataclass(frozen=True)
class _ImageReference:
    coordinate: RawTextCoordinate
    reference: Span


@dataclass(frozen=True)
class _EncodedString:
    value: int
    payload: Span


@dataclass(frozen=True)
class _End:
    value: int | None


_NativeRecord = (
    _Control
    | _ExtendedControl
    | _Glyph
    | _Drawing
    | _Image
    | _ImageReference
    | _EncodedString
    | _End
)


class _NativeRecordVisitor(Protocol):
    def visit(self, offset: int, record: _NativeRecord) -> None: ...


class _Discard:
    def visit(self, offset: int, record: _NativeRecord) -> None:
        return None


def _hn_b_admits(tag: int, value: int) -> bool:
    if tag in (0x8001, 0x8002, 0x8004):
        return True
    if tag == 0x801D and value in (0, 3, 4):
        return True
    if tag == 0x801C and value == 4:
        return True
    if tag == 0x8067 and value in (5, 6, 7, 9, 18):
        return True
    if tag == 0x8069 and value == 0x1084:
        return True
    if tag == 0x80CE and value in (0, 1):
        return True
    if tag in (0x8070, 0x8071) and value in (0x001C, 0x0024, 0x002B):
        return True
    if 0x8072 <= tag <= 0x8074:
        return True
    if tag == 0x8024 and value in (0x2800, 0x2815, 0x281D):
        return True
    if tag == 0xC053:
        return True
    if tag == 0xFFFF and value == 5:
        return True
    if tag == 0x8006 and value in (0xA381, 0xA383, 0xA385):
        return True
    if tag == 0xC052 and value == 0xA385:
        return True
    return tag == 0x800A and value == 0xD300


def _is_drawing(tag: int, value: int, variant: Variant) -> bool:
    if tag == 0x8006 and value in (0xA381, 0xA383, 0xA385, 0xA387, 0xA38B, 0xA38D):
        return True
    if tag == 0x8010 and value in (1, 2, 46, 117):
        return True
    if tag == 0x8090:
        return True
    return variant is Variant.C8 and (
        (tag == 0x8007 and value in (0xA380, 0xA382)) or (tag == 0x8008 and value == 0xA380)
    )


def _native_bytes(
    reader: Hnc8Reader,
    offset: int,
    end: int,
    data: bytearray,
    start: int,
    count: int,
    at: Location,
) -> None:
    if count > end - offset:
        raise at.at(offset).truncated("native record", count, end - offset)
    data[start : start + count] = read_fixed(
        reader.source,
        reader.limits,
        reader.cancellation,
        offset,
        count,
        at.at(offset),
        "native record",
    )


def _visit_native_records(reader: Hnc8Reader, visitor: _NativeRecordVisitor) -> int:
    header = reader.header
    cancellation: Cancellation = reader.cancellation
    current = reader.current_page
    loc = Location(
        header.variant,
        header.page_index.offset if current is None else current.page.text.offset,
        None if current is None else current.page.page_number,
        None,
    )
    if current is None:
        raise loc.malformed("no current page")
    page = current.page
    variant = header.variant
    is_hn_b = variant is Variant.HN_B
    if variant not in (Variant.C8, Variant.HN_B):
        raise loc.unsupported("native record variant")
    if cancellation.is_cancelled():
        raise loc.cancelled()
    if page.text.offset < header.page_index.checked_end():
        raise loc.malformed("native text span: overlaps protected container index")
    end = page.text.checked_end()
    position = page.text.offset
    count = 0
    images = 0
    y: int | None = None
    style: int | None = None
    explicit_axes: list[int | None] = [None, None]
    while position < end:
        at = loc.at(position)
        data = bytearray(28)
        bare_end = is_hn_b and end - position == 2
        length = 2 if bare_end else 4
        _native_bytes(reader, position, end, data, 0, length, at)
        tag = _word(data, 0)
        if bare_end and tag != 0x8004:
            raise at.truncated("native record", 4, 2)
        value = _word(data, 2)
        if is_hn_b and tag >= 0x8000 and not _hn_b_admits(tag, value):
            raise at.unsupported("HN-B native record tag/value")
        record: _NativeRecord
        if tag == 0x8001:
            y = value
            record = _Control(tag, value)
        elif tag == 0x8002:
            style = value
            explicit_axes = [None, None]
            record = _Control(tag, value)
        elif tag == 0x801D and value in (0, 3, 4, 28, 31):
            record = _Control(tag, value)
        elif tag == 0x8067 and (value in (0, 4, 5, 6, 7, 8, 9, 11) or (is_hn_b and value == 18)):
            record = _Control(tag, value)
        elif tag in (0x8070, 0x8071) and value in (1, 4, 22, 34, 36, 38, 40):
            record = _Control(tag, value)
        elif tag == 0x801C and 2 <= value <= 4:
            record = _Control(tag, value)
        elif tag == 0x80CE and value <= 1:
            record = _Control(tag, value)
        elif tag == 0x8024 and value in (0x2800, 0x2815, 0x281C, 0x281D):
            record = _Control(tag, value)
        elif tag in (0x8069, 0x8070, 0x8071, 0x8072, 0x8073, 0xC053, 0xFFFF) and is_hn_b:
            record = _Control(tag, value)
        elif tag == 0x8021 and value in (0x2000, 0x2009):
            record = _Control(tag, value)
        elif tag == 0x80D3 and value <= 2:
            record = _Control(tag, value)
        elif tag in (0x80D0, 0x80D2, 0x80D5, 0x9002) and value == 0:
            record = _Control(tag, value)
        elif tag == 0x80D1 and value == 1:
            record = _Control(tag, value)
        elif tag in (0x81FF, 0x80CC, 0xC052) and (
            (tag == 0x81FF and 1 <= value <= 3)
            or (tag, value) == (0x80CC, 0x0204)
            or (is_hn_b and (tag, value) == (0xC052, 0xA385))
        ):
            length = 8
            _native_bytes(reader, position + 4, end, data, 4, 4, at)
            record = _ExtendedControl(tag, value, (_word(data, 4), _word(data, 6)))
        elif tag == 0x80CC and 0x0102 <= value <= 0x01FF:
            length = (value & 0xFF) * 2
            consumed = 4
            while consumed < length:
                piece = min(length - consumed, 28)
                _native_bytes(reader, position + consumed, end, data, 0, piece, at)
                for index in range(0, piece - 1, 2):
                    pair = _word(data, index)
                    terminal_nul = pair == 0xE000 and consumed + index + 2 == length
                    if not 0xE020 <= pair <= 0xE07E and not terminal_nul:
                        raise at.at(position + consumed + index).unsupported(
                            "native encoded-string word"
                        )
                consumed += piece
            record = _EncodedString(value, Span(position + 4, length - 4))
        elif tag in (0x8072, 0x8073, 0x8074, 0xC053, 0xC054):
            record = _Control(tag, value)
        elif tag == 0xFFFF and value == 5:
            record = _Control(tag, value)
        elif _is_drawing(tag, value, variant):
            length = 12
            _native_bytes(reader, position + 4, end, data, 4, 8, at)
            record = _Drawing(
                tag,
                value,
                ((_word(data, 4), _word(data, 6)), (_word(data, 8), _word(data, 10))),
            )
        elif tag == 0x800A and value == 0xD300:
            length = 28
            _native_bytes(reader, position + 4, end, data, 4, 24, at)
            if images == page.image_count:
                raise at.malformed("native image records: exceed declared image count")
            images += 1
            record = _Image(tuple(_word(data, 2 + 2 * index) for index in range(13)))
        elif tag == 0x810A and value == 0xD300:
            _native_bytes(reader, position + 4, end, data, 4, 12, at)
            if _word(data, 12) != 0:
                raise at.at(position + 12).unsupported("native image-reference flags")
            coordinate = RawTextCoordinate(
                _word(data, 4), _word(data, 6), _word(data, 8), _word(data, 10)
            )
            name_bytes = _word(data, 14)
            length = -(-(16 + name_bytes) // 4) * 4
            consumed = 16
            while consumed < length:
                piece = min(length - consumed, 28)
                _native_bytes(reader, position + consumed, end, data, 0, piece, at)
                for index in range(piece):
                    if consumed + index >= 16 + name_bytes and data[index] != 0:
                        raise at.at(position + consumed + index).malformed(
                            "native image reference: nonzero terminator or padding"
                        )
                consumed += piece
            if name_bytes % 4 == 0 and end - position >= length + 4:
                _native_bytes(reader, position + length, end, data, 0, 4, at)
                if data[0:4] == b"\0\0\0\0":
                    length += 4
            if images == page.image_count:
                raise at.malformed("native image records: exceed declared image count")
            images += 1
            record = _ImageReference(coordinate, Span(position + 16, name_bytes))
        elif tag == 0x8004:
            if not is_hn_b and position + length != end:
                raise at.malformed("native page end: trailing bytes in indexed text span")
            if images != page.image_count:
                raise at.malformed("native image records: differ from declared image count")
            record = _End(None if bare_end else value)
        elif tag < 0x8000:
            run_style = style if style is not None else _implicit_style(variant, explicit_axes)
            if is_hn_b and run_style is None:
                raise at.unsupported("HN-B implicit native glyph style")
            if y is None or run_style is None:
                raise at.malformed("native glyph: missing run position or style")
            record = _Glyph(tag, y, run_style, value)
        else:
            raise at.unsupported("native record tag/value")
        if tag in (0x8070, 0x8071):
            explicit_axes[tag - 0x8070] = value
        try:
            visitor.visit(position, record)
        except Caj2pdfError as error:
            raise at.locate(error) from None
        if cancellation.is_cancelled():
            raise at.cancelled()
        count += 1
        position += length
        if isinstance(record, _End):
            return count
    raise loc.at(end).malformed("native page end: missing end record")


def _implicit_style(variant: Variant, explicit_axes: list[int | None]) -> int | None:
    if variant is Variant.HN_B and explicit_axes[0] in (28, 43) and explicit_axes[1] in (28, 43):
        return 0
    if variant is Variant.C8:
        width, height = explicit_axes
        if width in (22, 34, 38, 40) and height is not None and width == height:
            return 0
    return None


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
