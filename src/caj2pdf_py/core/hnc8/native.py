"""Framing and character decoding for raw C8 and HN-B native-page records.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/hnc8/native.rs` (MIT licence).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from ..bookmarks import decode_gb18030_two_byte
from ..error import Caj2pdfError
from .container import Hnc8Reader, Location, Span, Variant, read_fixed
from .text import RawTextCoordinate


@dataclass(frozen=True, slots=True)
class NativeControl:
    """Four-byte control record (`NativeRecord::Control`)."""

    tag: int
    value: int


@dataclass(frozen=True, slots=True)
class NativeExtendedControl:
    """Eight-byte control record (`81ff/1..=3`, `80cc/0204`, HN-B `c052/a385`)."""

    tag: int
    value: int
    words: tuple[int, int]


@dataclass(frozen=True, slots=True)
class NativeGlyph:
    """Glyph code with active run context (`NativeRecord::Glyph`)."""

    x: int
    y: int
    style: int
    code: int


@dataclass(frozen=True, slots=True)
class NativeDrawing:
    """Two-point drawing record (`8006`, `8007`, `8008`, `8010`, `8090`)."""

    tag: int
    style: int
    points: tuple[tuple[int, int], tuple[int, int]]


@dataclass(frozen=True, slots=True)
class NativeImage:
    """Thirteen 16-bit words after the `800a` image marker (`NativeRecord::Image`)."""

    words: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class NativeImageReference:
    """`810a/d300` zero-flag image record with raw name span."""

    coordinate: RawTextCoordinate
    reference: Span


@dataclass(frozen=True, slots=True)
class NativeEncodedString:
    """`80cc/01xx` encoded-string record locating validated `e020..=e07e` (+ opt `e000`)."""

    value: int
    payload: Span


@dataclass(frozen=True, slots=True)
class NativeEnd:
    """Final `8004` end record (`value=None` for bare 2-byte HN-B end)."""

    value: int | None


NativeRecord = (
    NativeControl
    | NativeExtendedControl
    | NativeGlyph
    | NativeDrawing
    | NativeImage
    | NativeImageReference
    | NativeEncodedString
    | NativeEnd
)


class NativeRecordVisitor(Protocol):
    """Receives framed native records in source order."""

    def visit(self, offset: int, record: NativeRecord) -> None: ...


_MODE2_SYMBOLS: dict[int, str] = {
    0xA0A6: "＆",
    0xA0AD: "－",
    0xA0AE: "．",
    0xA0AF: "／",
    0xA0BA: ":",
    0xAAB1: "∙",
    0xAAB2: "-",
    0xAAB3: "∗",
    0xACA3: "►",
}

_MODE0_GB_PUNCT: frozenset[int] = frozenset(
    {
        0xA1A2,
        0xA1A3,
        0xA1AA,
        0xA1AE,
        0xA1AF,
        0xA1B0,
        0xA1B1,
        0xA3A8,
        0xA3A9,
        0xA3AB,
        0xA3AC,
        0xA3AD,
        0xA3AE,
        0xA3AF,
        0xA3BA,
        0xA3BB,
        0xA3BF,
        0xA3DB,
        0xA3DD,
    }
)


def _is_control(ch: str) -> bool:
    cp = ord(ch)
    return cp <= 0x1F or 0x7F <= cp <= 0x9F


def decode_native_character(code: int) -> str | None:
    """Decode the admitted mode-2 C8/HN-B native character (`native.rs:76-96`)."""
    mapped = _MODE2_SYMBOLS.get(code)
    if mapped is not None:
        return mapped
    lead = (code >> 8) & 0xFF
    second = code & 0xFF
    if lead == 0xA0:
        if second < 0x80:
            return None
        ascii_byte = second - 0x80
        ch = chr(ascii_byte)
        return ch if (ch.isascii() and ch.isalnum()) else None
    decoded = decode_gb18030_two_byte(lead, second)
    if decoded is None:
        return None
    cp = ord(decoded)
    if _is_control(decoded) or 0xE000 <= cp <= 0xF8FF:
        return None
    return decoded


def decode_native_character_for_mode(mode: int, code: int) -> str | None:
    """Decode a native glyph code under `mode` (`native.rs:105-142`)."""
    if mode == 2:
        return decode_native_character(code)
    if mode != 0:
        return None
    if 0xA980 <= code <= 0xA999:
        return chr(ord("A") + (code - 0xA980))
    if 0xA99A <= code <= 0xA9B3:
        return chr(ord("a") + (code - 0xA99A))
    if 0xA3C1 <= code <= 0xA3DA:
        return chr(ord("A") + (code - 0xA3C1))
    if 0xA3E1 <= code <= 0xA3FA:
        return chr(ord("a") + (code - 0xA3E1))
    if 0xA3B0 <= code <= 0xA3B9:
        return chr(ord("0") + (code - 0xA3B0))
    if code == 0xA1A1:
        return " "
    if code == 0x9FF5:
        return "／"
    if code == 0xA3A7:
        return "’"
    if code == 0xAAB1:
        return "."
    if code == 0xAAB2:
        return "-"
    if code in _MODE0_GB_PUNCT:
        return decode_gb18030_two_byte((code >> 8) & 0xFF, code & 0xFF)
    if 0xB0A1 <= code <= 0xF7FE and 0xA1 <= (code & 0xFF) <= 0xFE:
        decoded = decode_gb18030_two_byte((code >> 8) & 0xFF, code & 0xFF)
        if decoded is not None and "\u4e00" <= decoded <= "\u9fff":
            return decoded
    return None


def decode_native_image_coordinate(words: Sequence[int]) -> RawTextCoordinate | None:
    """Decode the `d300` coordinate words of `NativeImage` (`native.rs:155-169`)."""
    if len(words) != 13:
        return None
    if words[0] != 0xD300 or (words[1] & 0xC000) != 0xC000 or (words[3] & 0xC000) != 0xC000:
        return None
    width = words[3] & 0x3FFF
    if width == 0 or words[4] == 0:
        return None
    return RawTextCoordinate(
        x=words[1] & 0x3FFF,
        y=words[2],
        width=width,
        height=words[4],
    )


def _word(data: bytes | bytearray, at: int) -> int:
    return int.from_bytes(data[at : at + 2], "little")


def _hnb_tag_admitted(tag: int, value: int) -> bool:
    if tag in (0x8001, 0x8002, 0x8004, 0x8072, 0x8073, 0x8074, 0xC053):
        return True
    if tag == 0x801D:
        return value in (0, 3, 4)
    if tag == 0x801C:
        return value == 4
    if tag == 0x8067:
        return value in (5, 6, 7, 9, 18)
    if tag == 0x8069:
        return value == 0x1084
    if tag == 0x80CE:
        return value in (0, 1)
    if tag in (0x8070, 0x8071):
        return value in (0x001C, 0x0024, 0x002B)
    if tag == 0x8024:
        return value in (0x2800, 0x2815, 0x281D)
    if tag == 0xFFFF:
        return value == 5
    if tag == 0x8006:
        return value in (0xA381, 0xA383, 0xA385)
    if tag == 0xC052:
        return value == 0xA385
    if tag == 0x800A:
        return value == 0xD300
    return False


def _implicit_style(variant: Variant, explicit_axes: list[int | None]) -> int | None:
    if variant is Variant.HN_B and explicit_axes[0] in (28, 43) and explicit_axes[1] in (28, 43):
        return 0
    if variant is Variant.C8:
        width, height = explicit_axes
        if width in (22, 34, 38, 40) and height is not None and width == height:
            return 0
    return None


def _native_bytes(
    reader: Hnc8Reader,
    offset: int,
    end: int,
    length: int,
    loc: Location,
) -> bytes:
    if length > end - offset:
        raise loc.at(offset).truncated("native record", length, end - offset)
    return read_fixed(
        reader.source,
        reader.limits,
        reader.cancellation,
        offset,
        length,
        loc.at(offset),
        "native record",
    )


def visit_native_records(reader: Hnc8Reader, visitor: NativeRecordVisitor) -> int:
    """Visit admitted C8 or HN-B raw native records without allocating (`native.rs:184-483`)."""
    header = reader.header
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
    if header.variant not in (Variant.C8, Variant.HN_B):
        raise loc.unsupported("native record variant")
    if reader.cancellation.is_cancelled():
        raise loc.cancelled()
    if page.text.offset < header.page_index.offset + header.page_index.length:
        raise loc.malformed("native text span: overlaps protected container index")

    end = page.text.offset + page.text.length
    position = page.text.offset
    count = 0
    images = 0
    y: int | None = None
    style: int | None = None
    explicit_axes: list[int | None] = [None, None]
    variant = header.variant
    is_hnb = variant is Variant.HN_B

    while position < end:
        at = loc.at(position)
        bare_end = is_hnb and (end - position) == 2
        length = 2 if bare_end else 4
        head = _native_bytes(reader, position, end, length, at)
        tag = _word(head, 0)
        if bare_end and tag != 0x8004:
            raise at.truncated("native record", 4, 2)
        value = 0 if bare_end else _word(head, 2)

        if is_hnb and tag >= 0x8000 and not _hnb_tag_admitted(tag, value):
            raise at.unsupported("HN-B native record tag/value")

        record: NativeRecord
        if tag == 0x8001:
            y = value
            record = NativeControl(tag, value)
        elif tag == 0x8002:
            style = value
            explicit_axes = [None, None]
            record = NativeControl(tag, value)
        elif tag == 0x801D and value in (0, 3, 4, 28, 31):
            record = NativeControl(tag, value)
        elif tag == 0x8067 and (
            value in (0, 4, 5, 6, 7, 8, 9, 11) or (is_hnb and value == 18)
        ):
            record = NativeControl(tag, value)
        elif tag in (0x8070, 0x8071) and value in (1, 4, 22, 34, 36, 38, 40):
            record = NativeControl(tag, value)
        elif tag == 0x801C and 2 <= value <= 4:
            record = NativeControl(tag, value)
        elif tag == 0x80CE and value <= 1:
            record = NativeControl(tag, value)
        elif tag == 0x8024 and value in (0x2800, 0x2815, 0x281C, 0x281D):
            record = NativeControl(tag, value)
        elif is_hnb and tag in (0x8069, 0x8070, 0x8071, 0x8072, 0x8073, 0xC053, 0xFFFF):
            record = NativeControl(tag, value)
        elif tag == 0x8021 and value in (0x2000, 0x2009):
            record = NativeControl(tag, value)
        elif tag == 0x80D3 and value <= 2:
            record = NativeControl(tag, value)
        elif tag in (0x80D0, 0x80D2, 0x80D5, 0x9002) and value == 0:
            record = NativeControl(tag, value)
        elif tag == 0x80D1 and value == 1:
            record = NativeControl(tag, value)
        elif (
            (tag == 0x81FF and 1 <= value <= 3)
            or (tag == 0x80CC and value == 0x0204)
            or (is_hnb and tag == 0xC052 and value == 0xA385)
        ):
            length = 8
            tail = _native_bytes(reader, position + 4, end, 4, at)
            record = NativeExtendedControl(tag, value, (_word(tail, 0), _word(tail, 2)))
        elif tag == 0x80CC and 0x0102 <= value <= 0x01FF:
            length = (value & 0xFF) * 2
            consumed = 4
            while consumed < length:
                step = min(length - consumed, 28)
                chunk = _native_bytes(reader, position + consumed, end, step, at)
                for idx in range(0, step, 2):
                    w = _word(chunk, idx)
                    terminal_nul = w == 0xE000 and consumed + idx + 2 == length
                    if not (0xE020 <= w <= 0xE07E) and not terminal_nul:
                        raise at.at(position + consumed + idx).unsupported(
                            "native encoded-string word"
                        )
                consumed += step
            record = NativeEncodedString(value, Span(position + 4, length - 4))
        elif tag in (0x8072, 0x8073, 0x8074, 0xC053, 0xC054):
            record = NativeControl(tag, value)
        elif tag == 0xFFFF and value == 5:
            record = NativeControl(tag, value)
        elif (
            (tag == 0x8006 and value in (0xA381, 0xA383, 0xA385, 0xA387, 0xA38B, 0xA38D))
            or (tag == 0x8010 and value in (1, 2, 46, 117))
            or tag == 0x8090
            or (
                variant is Variant.C8
                and (
                    (tag == 0x8007 and value in (0xA380, 0xA382))
                    or (tag == 0x8008 and value == 0xA380)
                )
            )
        ):
            length = 12
            tail = _native_bytes(reader, position + 4, end, 8, at)
            record = NativeDrawing(
                tag,
                value,
                ((_word(tail, 0), _word(tail, 2)), (_word(tail, 4), _word(tail, 6))),
            )
        elif tag == 0x800A and value == 0xD300:
            length = 28
            tail = _native_bytes(reader, position + 4, end, 24, at)
            if images == page.image_count:
                raise at.malformed("native image records: exceed declared image count")
            images += 1
            words = (value,) + tuple(_word(tail, i) for i in range(0, 24, 2))
            record = NativeImage(words)
        elif tag == 0x810A and value == 0xD300:
            tail = _native_bytes(reader, position + 4, end, 12, at)
            flags = _word(tail, 8)
            if flags != 0:
                raise at.at(position + 12).unsupported("native image-reference flags")
            coordinate = RawTextCoordinate(
                x=_word(tail, 0),
                y=_word(tail, 2),
                width=_word(tail, 4),
                height=_word(tail, 6),
            )
            name_bytes = _word(tail, 10)
            length = (16 + name_bytes + 3) & ~3
            consumed = 16
            while consumed < length:
                step = min(length - consumed, 28)
                chunk = _native_bytes(reader, position + consumed, end, step, at)
                for idx, byte_val in enumerate(chunk):
                    if consumed + idx >= 16 + name_bytes and byte_val != 0:
                        raise at.at(position + consumed + idx).malformed(
                            "native image reference: nonzero terminator or padding"
                        )
                consumed += step
            if (name_bytes % 4) == 0 and end - position >= length + 4:
                extra = _native_bytes(reader, position + length, end, 4, at)
                if extra == b"\x00\x00\x00\x00":
                    length += 4
            if images == page.image_count:
                raise at.malformed("native image records: exceed declared image count")
            images += 1
            record = NativeImageReference(coordinate, Span(position + 16, name_bytes))
        elif tag == 0x8004:
            if not is_hnb and position + length != end:
                raise at.malformed("native page end: trailing bytes in indexed text span")
            if images != page.image_count:
                raise at.malformed("native image records: differ from declared image count")
            record = NativeEnd(None if bare_end else value)
        elif tag < 0x8000:
            run_style = style if style is not None else _implicit_style(variant, explicit_axes)
            if is_hnb and run_style is None:
                raise at.unsupported("HN-B implicit native glyph style")
            if y is None or run_style is None:
                raise at.malformed("native glyph: missing run position or style")
            record = NativeGlyph(tag, y, run_style, value)
        else:
            raise at.unsupported("native record tag/value")

        if tag in (0x8070, 0x8071):
            explicit_axes[tag - 0x8070] = value
        try:
            visitor.visit(position, record)
        except Caj2pdfError as error:
            raise at.locate(error) from None
        if reader.cancellation.is_cancelled():
            raise at.cancelled()
        count += 1
        position += length
        if isinstance(record, NativeEnd):
            return count

    raise loc.at(end).malformed("native page end: missing end record")


__all__ = [
    "NativeControl",
    "NativeDrawing",
    "NativeEncodedString",
    "NativeEnd",
    "NativeExtendedControl",
    "NativeGlyph",
    "NativeImage",
    "NativeImageReference",
    "NativeRecord",
    "NativeRecordVisitor",
    "decode_native_character",
    "decode_native_character_for_mode",
    "decode_native_image_coordinate",
    "visit_native_records",
]
