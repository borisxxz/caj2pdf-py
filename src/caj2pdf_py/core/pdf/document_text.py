"""Embedded OpenType font resources and incremental mixed-content PDF pages.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/pdf/document/text.rs` (MIT licence).
"""

from __future__ import annotations

import struct
import zlib
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import Enum, auto
from typing import TYPE_CHECKING

from ..error import U16_MAX, invalid
from ..iosrc import Cancellation
from ..limits import Limits
from .document_links import LinkAnnotation, write_link_annotations
from .font import (
    CHANGED,
    CharacterMap,
    Characters,
    FontEmbedding,
    FontProgram,
    GlyphCharacters,
    OpenTypeFont,
    has_code,
    mark_code,
)
from .types import MAX_PDF_INTEGER, ObjectId
from .writer import PdfWriter

if TYPE_CHECKING:
    from .document import ImageObject, PdfDocument

BMP_BITMAP_BYTES = 8192
MAX_PAGE_FONTS = 128
DEFLATE_PENDING_BYTES = 4096
_DEFLATE_CHUNK_BYTES = 16 * 1024
_DEFLATE_RESERVATION_BYTES = 512 * 1024


class _GlyphTextKind(Enum):
    CHARACTER = auto()
    DECORATION = auto()
    REPLACEMENT = auto()
    ALIAS = auto()
    MAPPED = auto()


class Deflate:
    """Reusable batched zlib compressor matching `document.rs:255-299`."""

    __slots__ = ("_chunk_limit", "_compressor", "_pending")

    def __init__(self, limits: Limits) -> None:
        limits.check_allocation(_DEFLATE_RESERVATION_BYTES)
        self._chunk_limit = max(1, min(limits.io_chunk_bytes, _DEFLATE_CHUNK_BYTES))
        self._compressor = zlib.compressobj(
            zlib.Z_DEFAULT_COMPRESSION, zlib.DEFLATED, zlib.MAX_WBITS
        )
        self._pending = bytearray()

    def _drain(self, writer: PdfWriter, compressed: bytes) -> None:
        if not compressed:
            return
        step = self._chunk_limit
        for pos in range(0, len(compressed), step):
            writer.write_stream_bytes(compressed[pos : pos + step])

    def _write_raw(self, writer: PdfWriter, data: bytes | bytearray | memoryview) -> None:
        writer.write_stream_bytes(b"")
        view = memoryview(data).cast("B")
        for pos in range(0, len(view), _DEFLATE_CHUNK_BYTES):
            writer.write_stream_bytes(b"")
            compressed = self._compressor.compress(bytes(view[pos : pos + _DEFLATE_CHUNK_BYTES]))
            self._drain(writer, compressed)

    def put(self, writer: PdfWriter, data: bytes) -> None:
        if not data:
            return
        if len(self._pending) + len(data) < DEFLATE_PENDING_BYTES:
            self._pending.extend(data)
            return
        if self._pending:
            take = DEFLATE_PENDING_BYTES - len(self._pending)
            self._pending.extend(data[:take])
            self._write_raw(writer, self._pending)
            self._pending.clear()
            data = data[take:]
        if len(data) >= DEFLATE_PENDING_BYTES:
            full = len(data) - (len(data) % DEFLATE_PENDING_BYTES)
            self._write_raw(writer, memoryview(data)[:full])
            data = data[full:]
        if data:
            self._pending.extend(data)

    def finish(self, writer: PdfWriter) -> None:
        writer.write_stream_bytes(b"")
        if self._pending:
            self._write_raw(writer, self._pending)
            self._pending.clear()
        writer.write_stream_bytes(b"")
        self._drain(writer, self._compressor.flush(zlib.Z_FINISH))
        self._compressor = zlib.compressobj(
            zlib.Z_DEFAULT_COMPRESSION, zlib.DEFLATED, zlib.MAX_WBITS
        )


class _FontStream:
    __slots__ = ("_deflate", "_writer")

    def __init__(self, writer: PdfWriter, deflate: Deflate) -> None:
        self._writer = writer
        self._deflate = deflate

    def put(self, data: bytes) -> None:
        self._deflate.put(self._writer, data)

    def finish(self) -> None:
        self._deflate.finish(self._writer)
        self._writer.end_stream()


class _FontEncoding:
    __slots__ = ("bitmap", "char_map")

    def __init__(
        self,
        *,
        bitmap: bytearray | None = None,
        char_map: CharacterMap | None = None,
    ) -> None:
        self.bitmap = bitmap
        self.char_map = char_map

    def characters(self) -> Characters:
        if self.bitmap is not None:
            return Characters.unicode(self.bitmap)
        assert self.char_map is not None
        return Characters.mapped(self.char_map.entries)

    def code(
        self,
        glyph: str,
        kind: _GlyphTextKind,
        text_char: str | None,
        limits: Limits,
    ) -> int:
        if self.bitmap is not None:
            if kind is _GlyphTextKind.MAPPED:
                raise invalid("separate glyph/text selection requires a mapped PDF font")
            cp = ord(glyph)
            mark_code(self.bitmap, cp)
            return cp
        assert self.char_map is not None
        semantic = text_char if (kind is _GlyphTextKind.MAPPED and text_char is not None) else glyph
        return self.char_map.code(GlyphCharacters(glyph=glyph, text=semantic), limits)


@dataclass
class FontObject:
    """Opaque handle to a registered PDF font (`document/text.rs:71-108`)."""

    object_id: ObjectId
    slot: int
    _characters: bytes
    _horizontal_bands: list[str | None] = field(default_factory=lambda: [None] * 5)

    def supports(self, character: str) -> bool:
        code = ord(character)
        return code <= 0xFFFF and has_code(self._characters, code)

    def has_horizontal_bands(self, character: str) -> bool:
        return character in self._horizontal_bands

    def detect_horizontal_bands(
        self,
        font: OpenTypeFont,
        characters: Sequence[str],
        limits: Limits,
        cancellation: Cancellation,
    ) -> None:
        if len(characters) > len(self._horizontal_bands):
            raise invalid("too many ornament glyph probes")
        for idx, ch in enumerate(characters):
            if self.supports(ch) and font.horizontal_bands(ch, limits, cancellation):
                self._horizontal_bands[idx] = ch


@dataclass
class PendingFont:
    """Document-owned state of a registered font until `embed_font*` writes it."""

    ids: tuple[ObjectId, ObjectId, ObjectId, ObjectId, ObjectId]
    mapping: tuple[ObjectId, ObjectId] | None
    name: str
    fingerprint: bytes
    encoding: _FontEncoding
    embedded: bool = False


def ensure_fonts_embedded(fonts: Sequence[PendingFont]) -> None:
    if any(not f.embedded for f in fonts):
        raise invalid("PDF font was added but its subset was not embedded")


def _allocate_bitmap(limits: Limits) -> bytearray:
    limits.check_allocation(BMP_BITMAP_BYTES)
    return bytearray(BMP_BITMAP_BYTES)


def _format_utf16be_hex(character: str) -> bytes:
    if len(character) != 1 or 0xD800 <= ord(character) <= 0xDFFF:
        raise invalid("PDF Unicode text requires valid non-surrogate Unicode scalars")
    return character.encode("utf-16-be").hex().upper().encode("ascii")


def _format_f32_decimal(value: float) -> str:
    """Format an IEEE-754 single-precision float matching Rust `f32` `Display`."""
    from .document import format_decimal

    if value == 0.0:
        return "0"
    packed = struct.pack(">f", value)
    for digits in range(1, 10):
        cand = f"{value:.{digits}g}"
        if struct.pack(">f", float(cand)) == packed:
            return format_decimal(float(cand))
    return format_decimal(value)


def register_font(
    doc: PdfDocument,
    font: OpenTypeFont,
    *,
    mapped: bool,
) -> FontObject:
    """Register `font` in `doc` and populate its 8 KiB BMP coverage bitmap."""
    doc._ensure_intact()
    name = font.postscript_name().replace("#", "#23")
    face = font.face()
    if face.cmap is None:
        raise invalid("invalid required TrueType metadata table")
    characters = _allocate_bitmap(doc._writer.limits)
    num_glyphs = face.number_of_glyphs
    bmp_ids = face.cmap.bmp_glyph_ids()
    for code, gid in enumerate(bmp_ids):
        if gid <= 0 or (0xD800 <= code <= 0xDFFF):
            continue
        if gid >= num_glyphs:
            raise invalid("font character map references an invalid glyph")
        if face.glyph_hor_advance(gid) is None:
            raise invalid("font glyph has no horizontal advance")
        mark_code(characters, code)

    is_cff = font.is_cff()
    if mapped:
        encoding = _FontEncoding(char_map=CharacterMap(U16_MAX - (1 if is_cff else 0)))
    else:
        encoding = _FontEncoding(bitmap=_allocate_bitmap(doc._writer.limits))

    doc._writer.prepare_objects(5 + (0 if is_cff else 2))
    ids = (
        doc._writer.reserve_object(),
        doc._writer.reserve_object(),
        doc._writer.reserve_object(),
        doc._writer.reserve_object(),
        doc._writer.reserve_object(),
    )
    mapping = None if is_cff else (doc._writer.reserve_object(), doc._writer.reserve_object())
    slot = len(doc._fonts)
    doc._fonts.append(
        PendingFont(
            ids=ids,
            mapping=mapping,
            name=name,
            fingerprint=font.fingerprint(),
            encoding=encoding,
            embedded=False,
        )
    )
    return FontObject(object_id=ids[4], slot=slot, _characters=bytes(characters))


def _write_shared_unicode_cmap(doc: PdfDocument, deflate: Deflate) -> ObjectId:
    if doc._to_unicode is not None:
        return doc._to_unicode
    doc._writer.prepare_objects(2)
    unicode_id = doc._writer.reserve_object()
    length_id = doc._writer.reserve_object()
    doc._writer.begin_stream(unicode_id, length_id, b"/Filter /FlateDecode")
    stream = _FontStream(doc._writer, deflate)
    parts: list[str] = [
        "/CIDInit /ProcSet findresource begin\n"
        "12 dict begin\n"
        "begincmap\n"
        "/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def\n"
        "/CMapName /CajUnicode def\n"
        "/CMapType 2 def\n"
        "1 begincodespacerange\n"
        "<0000> <FFFF>\n"
        "endcodespacerange\n"
    ]
    for first in range(0, 256, 32):
        blocks = [hi for hi in range(first, first + 32) if not (0xD8 <= hi <= 0xDF)]
        parts.append(f"{len(blocks)} beginbfrange\n")
        for hi in blocks:
            parts.append(f"<{hi:02X}00> <{hi:02X}FF> <{hi:02X}00>\n")
        parts.append("endbfrange\n")
    parts.append("endcmap\nCMapName currentdict /CMap defineresource pop\nend\nend\n")
    stream.put("".join(parts).encode("ascii"))
    stream.finish()
    doc._to_unicode = unicode_id
    return unicode_id


def _write_font_unicode_cmap(doc: PdfDocument, slot: int, deflate: Deflate) -> ObjectId:
    char_map = doc._fonts[slot].encoding.char_map
    if char_map is None:
        return _write_shared_unicode_cmap(doc, deflate)
    doc._writer.prepare_objects(2)
    unicode_id = doc._writer.reserve_object()
    length_id = doc._writer.reserve_object()
    doc._writer.begin_stream(unicode_id, length_id, b"/Filter /FlateDecode")
    stream = _FontStream(doc._writer, deflate)
    stream.put(
        b"/CIDInit /ProcSet findresource begin\n"
        b"12 dict begin\n"
        b"begincmap\n"
        b"/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def\n"
        b"/CMapName /CajMappedUnicode def\n"
        b"/CMapType 2 def\n"
        b"1 begincodespacerange\n"
        b"<0000> <FFFF>\n"
        b"endcodespacerange\n"
    )
    entries = char_map.entries
    for block_start in range(0, len(entries), 100):
        chunk = entries[block_start : block_start + 100]
        lines = [f"{len(chunk)} beginbfchar\n"]
        for idx, pair in enumerate(chunk):
            cid = block_start + idx + 1
            hex_text = _format_utf16be_hex(pair.text).decode("ascii")
            lines.append(f"<{cid:04X}> <{hex_text}>\n")
        lines.append("endbfchar\n")
        stream.put("".join(lines).encode("ascii"))
    stream.put(b"endcmap\nCMapName currentdict /CMap defineresource pop\nend\nend\n")
    stream.finish()
    return unicode_id


def _count_font_input(doc: PdfDocument, delta: int) -> None:
    if delta <= 0:
        return
    total = min(doc._input_bytes_read.value + delta, (1 << 64) - 1)
    doc._writer.limits.check_input_size(total)
    doc._input_bytes_read.value = total


def embed_font_with_embedding(
    doc: PdfDocument,
    handle: FontObject,
    font: OpenTypeFont,
    embedding: FontEmbedding,
) -> None:
    """Embed a registered font as a subset or complete TrueType program."""
    from .document import format_decimal

    doc._ensure_intact()
    doc._writer.ensure_idle()
    pending = doc._get_pending_font(handle)
    if pending.embedded:
        raise invalid("PDF font subset is already embedded")
    if font.fingerprint() != pending.fingerprint:
        raise invalid(CHANGED)

    file_id, file_len_id, desc_id, descendant_id, obj_id = pending.ids
    mapping = pending.mapping
    used = pending.encoding.characters()
    limits = doc._writer.limits
    cancel = doc._writer.cancellation

    before = font.subset_bytes_read
    if embedding is FontEmbedding.FULL and not used.is_empty():
        plan = FontProgram.from_full(font.plan_full(MAX_PDF_INTEGER, limits, cancel))
    else:
        plan = font.subset(used, MAX_PDF_INTEGER, limits, cancel)
    _count_font_input(doc, font.subset_bytes_read - before)

    pdf_name = plan.name(pending.name)
    deflate = doc._take_deflate()
    before = font.subset_bytes_read
    doc._image_page_failed = True

    unicode_id = _write_font_unicode_cmap(doc, handle.slot, deflate)
    if plan.cff is None:
        program_hdr = f"/Length1 {plan.length()}"
        file_key = "FontFile2"
        subtype = "CIDFontType2"
    else:
        program_hdr = "/Subtype /CIDFontType0C"
        file_key = "FontFile3"
        subtype = "CIDFontType0"

    doc._writer.begin_stream(
        file_id,
        file_len_id,
        f"{program_hdr}\n/Filter /FlateDecode".encode("ascii"),
    )
    font_stream = _FontStream(doc._writer, deflate)
    font.write(plan, font_stream, limits, cancel)
    font_stream.finish()
    _count_font_input(doc, font.subset_bytes_read - before)

    face = font.face()
    cid_map_clause = ""
    if mapping is not None:
        map_id, map_len_id = mapping
        doc._writer.begin_stream(map_id, map_len_id, b"/Filter /FlateDecode")
        map_stream = _FontStream(doc._writer, deflate)
        last = used.last_code()
        if last is not None:
            subset_plan = plan.truetype
            # Emit 2-byte big-endian glyph IDs in 4 KiB batches.
            batch = bytearray()
            for code in range(last + 1):
                ch = used.glyph(code)
                if ch is None:
                    gid = 0
                elif subset_plan is not None:
                    gid = subset_plan.glyph(face, ch)
                else:
                    gid = face.glyph_index(ch) or 0
                batch.extend(struct.pack(">H", gid))
                if len(batch) >= 4096:
                    map_stream.put(bytes(batch))
                    batch.clear()
            if batch:
                map_stream.put(bytes(batch))
        map_stream.finish()
        cid_map_clause = f" /CIDToGIDMap {map_id.number} 0 R"

    scale = 1000.0 / float(face.units_per_em)
    bbox = face.global_bounding_box
    flags = 4 | (1 if face.is_monospaced() else 0) | (64 if face.is_italic() else 0)
    cap_h = face.capital_height()
    cap_val = face.ascender() if cap_h is None else cap_h
    desc_body = (
        f"<< /Type /FontDescriptor /FontName /{pdf_name} /Flags {flags} "
        f"/FontBBox [{format_decimal(bbox.x_min * scale)} {format_decimal(bbox.y_min * scale)} "
        f"{format_decimal(bbox.x_max * scale)} {format_decimal(bbox.y_max * scale)}] "
        f"/ItalicAngle {_format_f32_decimal(face.italic_angle())} "
        f"/Ascent {format_decimal(face.ascender() * scale)} "
        f"/Descent {format_decimal(face.descender() * scale)} "
        f"/CapHeight {format_decimal(cap_val * scale)} /StemV 0 "
        f"/{file_key} {file_id.number} 0 R >>"
    ).encode("ascii")
    doc._writer.write_object(desc_id, desc_body)

    doc._writer.begin_object(descendant_id)
    doc._writer.write_bytes(
        (
            f"<< /Type /Font /Subtype /{subtype} /BaseFont /{pdf_name} "
            f"/CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> "
            f"/FontDescriptor {desc_id.number} 0 R{cid_map_clause} /DW 1000 /W ["
        ).encode("ascii")
    )
    num_glyphs = face.number_of_glyphs
    for first in range(0, 65536, 256):
        drawn = [c for c in range(first, first + 256) if used.contains(c)]
        if not drawn:
            continue
        low = drawn[0]
        high = drawn[-1]
        tokens = [f" {low} ["]
        for code in range(low, high + 1):
            ch = used.glyph(code)
            width_val = 1000.0
            if ch is not None:
                w_gid = face.glyph_index(ch)
                if w_gid is not None and w_gid != 0:
                    if w_gid >= num_glyphs:
                        raise invalid("font character map references an invalid glyph")
                    adv = face.glyph_hor_advance(w_gid)
                    if adv is None:
                        raise invalid("font glyph has no horizontal advance")
                    width_val = float(adv) * scale
            tokens.append(f" {format_decimal(width_val)}")
        tokens.append(" ]")
        doc._writer.write_bytes("".join(tokens).encode("ascii"))
    doc._writer.write_bytes(b" ] >>")
    doc._writer.end_object()

    type0_body = (
        f"<< /Type /Font /Subtype /Type0 /BaseFont /{pdf_name} /Encoding /Identity-H "
        f"/DescendantFonts [{descendant_id.number} 0 R] /ToUnicode {unicode_id.number} 0 R >>"
    ).encode("ascii")
    doc._writer.write_object(obj_id, type0_body)

    pending.embedded = True
    doc._deflate = deflate
    doc._image_page_failed = False


class ContentPageWriter:
    """One open incremental mixed-content page (`document/text.rs:553-955`)."""

    __slots__ = (
        "_content",
        "_deflate",
        "_document",
        "_failed",
        "_fonts",
        "_height",
        "_images",
        "_multiply_images",
        "_page",
        "_width",
    )

    def __init__(
        self,
        document: PdfDocument,
        fonts: Sequence[FontObject],
        images: Sequence[ImageObject],
        width: str,
        height: str,
        content_id: ObjectId,
        page_id: ObjectId,
        deflate: Deflate,
    ) -> None:
        self._document = document
        self._fonts = tuple(fonts)
        self._images = tuple(images)
        self._width = width
        self._height = height
        self._content = content_id
        self._page = page_id
        self._deflate = deflate
        self._multiply_images = False
        self._failed = False

    def _emit(self, data: bytes) -> None:
        self._deflate.put(self._document._writer, data)

    def _start_draw(self) -> None:
        if self._failed:
            raise invalid("PDF content page cannot continue after a failed draw")
        self._failed = True
        self._document._writer.write_stream_bytes(b"")

    def glyph(
        self,
        font: int,
        character: str,
        transform: tuple[float, float, float, float, float, float],
    ) -> None:
        self._draw_glyph(font, character, transform, None, None, _GlyphTextKind.CHARACTER, None)

    def glyph_with_gray(
        self,
        font: int,
        character: str,
        transform: tuple[float, float, float, float, float, float],
        gray: int,
    ) -> None:
        self._draw_glyph(font, character, transform, gray, None, _GlyphTextKind.CHARACTER, None)

    def mapped_glyph(
        self,
        font: int,
        glyph_character: str,
        text: str,
        transform: tuple[float, float, float, float, float, float],
        gray: int,
    ) -> None:
        self._draw_glyph(
            font, glyph_character, transform, gray, None, _GlyphTextKind.MAPPED, text
        )

    def glyph_with_replacement_text(
        self,
        font: int,
        alias: str,
        transform: tuple[float, float, float, float, float, float],
        gray: int,
        character: str,
    ) -> None:
        self._draw_glyph(
            font, alias, transform, gray, None, _GlyphTextKind.REPLACEMENT, character
        )

    def glyph_with_alias_text(
        self,
        font: int,
        alias: str,
        transform: tuple[float, float, float, float, float, float],
        gray: int,
        character: str,
    ) -> None:
        self._draw_glyph(font, alias, transform, gray, None, _GlyphTextKind.ALIAS, character)

    def glyph_with_clip(
        self,
        font: int,
        character: str,
        transform: tuple[float, float, float, float, float, float],
        clip: tuple[float, float, float, float],
    ) -> None:
        self._draw_glyph(font, character, transform, None, clip, _GlyphTextKind.CHARACTER, None)

    def decoration_glyph(
        self,
        font: int,
        character: str,
        transform: tuple[float, float, float, float, float, float],
        clip: tuple[float, float, float, float],
    ) -> None:
        self._draw_glyph(font, character, transform, None, clip, _GlyphTextKind.DECORATION, None)

    def _draw_glyph(
        self,
        font: int,
        character: str,
        transform: tuple[float, float, float, float, float, float],
        gray: int | None,
        clip: tuple[float, float, float, float] | None,
        kind: _GlyphTextKind,
        text_char: str | None,
    ) -> None:
        from .document import format_decimal, format_decimals

        self._start_draw()
        if font < 0 or font >= len(self._fonts):
            raise invalid("PDF page font index is out of range")
        resource = self._fonts[font]
        if not resource.supports(character):
            raise invalid("PDF font has no supported BMP glyph for the character")
        code = self._document._fonts[resource.slot].encoding.code(
            character, kind, text_char, self._document._writer.limits
        )
        matrix = format_decimals(transform)
        if gray is not None or clip is not None:
            self._emit(b"q ")
        if clip is not None:
            left, bottom, width, height = clip
            format_decimals((left, bottom, width, height, left + width, bottom + height))
            if width <= 0.0 or height <= 0.0:
                raise invalid("PDF glyph clipping extents must be positive")
            self._emit(
                (
                    f"{format_decimal(left)} {format_decimal(bottom)} "
                    f"{format_decimal(width)} {format_decimal(height)} re W n\n"
                ).encode("ascii")
            )
        if gray is not None:
            self._emit(f"{gray / 255.0:.6f} g\n".encode("ascii"))
        if kind is _GlyphTextKind.DECORATION:
            self._emit(b"/Artifact BMC\n/Span << /ActualText () >> BDC\n")
        elif kind in (_GlyphTextKind.REPLACEMENT, _GlyphTextKind.ALIAS):
            assert text_char is not None
            self._emit(b"/Span << /ActualText <FEFF")
            self._emit(_format_utf16be_hex(text_char))
            self._emit(b"> >> BDC\n")
        self._emit(f"BT /F{font} 1 Tf\n{matrix} Tm <{code:04X}> Tj ET\n".encode("ascii"))
        if kind is _GlyphTextKind.DECORATION:
            self._emit(b"EMC\nEMC\n")
        elif kind in (_GlyphTextKind.REPLACEMENT, _GlyphTextKind.ALIAS):
            self._emit(b"EMC\n")
            if kind is _GlyphTextKind.REPLACEMENT:
                self._document._substituted_glyphs += 1
        if gray is not None or clip is not None:
            self._emit(b"Q\n")
        self._failed = False

    def image(
        self,
        index: int,
        transform: tuple[float, float, float, float, float, float],
    ) -> None:
        self._draw_image(index, transform, overlay=False)

    def image_is_bilevel(self, index: int) -> bool:
        return 0 <= index < len(self._images) and self._images[index].is_bilevel

    def bilevel_overlay(
        self,
        index: int,
        transform: tuple[float, float, float, float, float, float],
    ) -> None:
        self._draw_image(index, transform, overlay=True)

    def _draw_image(
        self,
        index: int,
        transform: tuple[float, float, float, float, float, float],
        *,
        overlay: bool,
    ) -> None:
        from .document import format_decimals

        self._start_draw()
        if index < 0 or index >= len(self._images):
            raise invalid("PDF page image index is out of range")
        if overlay and not self.image_is_bilevel(index):
            raise invalid("PDF image overlay requires a bilevel resource")
        matrix = format_decimals(transform)
        self._emit(b"q\n")
        if overlay:
            self._multiply_images = True
            self._emit(b"/BilevelOverlay gs\n")
        self._emit(f"{matrix} cm /Im{index} Do Q\n".encode("ascii"))
        self._failed = False

    def segment(
        self,
        start: tuple[float, float],
        end: tuple[float, float],
        width: float,
    ) -> None:
        from .document import format_decimal, format_decimals

        self._start_draw()
        format_decimals((start[0], start[1], end[0], end[1], width, 0.0))
        if width < 0.0:
            raise invalid("PDF stroke width must be nonnegative")
        cmd = (
            f"q {format_decimal(width)} w "
            f"{format_decimal(start[0])} {format_decimal(start[1])} m "
            f"{format_decimal(end[0])} {format_decimal(end[1])} l S Q\n"
        ).encode("ascii")
        self._emit(cmd)
        self._failed = False

    def stroke_polyline(
        self,
        points: Sequence[tuple[float, float]],
        width: float,
        gray: int,
    ) -> None:
        from .document import format_decimals

        self._start_draw()
        if not (2 <= len(points) <= 8) or width < 0.0:
            raise invalid("PDF polyline requires two to eight points and nonnegative width")
        w_text = format_decimals((width,))
        self._emit(f"q 0 J 0 j 10 M {w_text} w {gray / 255.0:.6f} G\n".encode("ascii"))
        for idx, pt in enumerate(points):
            op = "m" if idx == 0 else "l"
            self._emit(f"{format_decimals(pt)} {op}\n".encode("ascii"))
        self._emit(b"S Q\n")
        self._failed = False

    def fill_polygon(self, points: Sequence[tuple[float, float]]) -> None:
        from .document import format_decimals

        self._start_draw()
        if not (3 <= len(points) <= 8):
            raise invalid("PDF polygon must have three to eight vertices")
        self._emit(b"q 0 g\n")
        for idx, pt in enumerate(points):
            op = "m" if idx == 0 else "l"
            self._emit(f"{format_decimals(pt)} {op}\n".encode("ascii"))
        self._emit(b"h f Q\n")
        self._failed = False

    def finish(self) -> int:
        return self.finish_with_links(())

    def finish_with_links(self, links: Sequence[LinkAnnotation]) -> int:
        if self._failed:
            raise invalid("PDF content page cannot finish after a failed draw")
        self._failed = True
        doc = self._document
        self._deflate.finish(doc._writer)
        doc._writer.end_stream()
        doc._deflate = self._deflate
        annots_id = write_link_annotations(doc._writer, links)
        if doc._leaf is None:
            raise invalid("PDF page-tree leaf is missing")
        parent = doc._leaf.obj_id
        doc._writer.begin_object(self._page)
        doc._writer.write_bytes(
            (
                f"<< /Type /Page /Parent {parent.number} 0 R "
                f"/MediaBox [0 0 {self._width} {self._height}] /Resources << /Font <<"
            ).encode("ascii")
        )
        for idx, font in enumerate(self._fonts):
            doc._writer.write_bytes(f" /F{idx} {font.object_id.number} 0 R".encode("ascii"))
        doc._writer.write_bytes(b" >> /XObject <<")
        for idx, img in enumerate(self._images):
            doc._writer.write_bytes(f" /Im{idx} {img.object_id.number} 0 R".encode("ascii"))
        if self._multiply_images:
            doc._writer.write_bytes(
                b" >> /ExtGState << /BilevelOverlay << /Type /ExtGState /BM /Multiply >>"
            )
        doc._writer.write_bytes(
            f" >> >> /Contents {self._content.number} 0 R".encode("ascii")
        )
        if annots_id is not None:
            doc._writer.write_bytes(f" /Annots {annots_id.number} 0 R".encode("ascii"))
        doc._writer.write_bytes(b" >>")
        doc._writer.end_object()
        index = doc._register_page(self._page)
        doc._image_page_failed = False
        return index


__all__ = [
    "BMP_BITMAP_BYTES",
    "DEFLATE_PENDING_BYTES",
    "MAX_PAGE_FONTS",
    "ContentPageWriter",
    "Deflate",
    "FontObject",
    "PendingFont",
    "embed_font_with_embedding",
    "ensure_fonts_embedded",
    "register_font",
]
