"""Incremental composition of raw C8 and HN-B native text pages.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/hnc8/native_page.rs` (MIT licence).
"""

from __future__ import annotations

import bisect
from collections.abc import Sequence
from dataclasses import dataclass

from ..bookmarks import decode_gb18030_two_byte
from ..error import Caj2pdfError, invalid
from ..pdf import ContentPageWriter, FontObject, ImageObject, LinkAnnotation, PdfDocument
from ..pdf.font import is_valid_postscript_name
from .appinfo_links import Link
from .container import Header, Hnc8Reader, Location, Variant
from .native import (
    NativeControl,
    NativeDrawing,
    NativeEncodedString,
    NativeEnd,
    NativeExtendedControl,
    NativeGlyph,
    NativeImage,
    NativeImageReference,
    NativeRecord,
    decode_native_character,
    decode_native_character_for_mode,
    decode_native_image_coordinate,
    visit_native_records,
)
from .native_glyphs import C8_MAX_FONTS, NativeFontGlyphAlias, lookup_alias, validate_aliases
from .placement import (
    EMPIRICAL_COORDINATE_POINTS_PER_UNIT,
    C8GlyphClass,
    EmpiricalPageGeometry,
    empirical_c8_horizontal_decoration,
    empirical_c8_segment,
    mode_zero_digit_transform,
    mode_zero_glyph_transform,
    mode_zero_page_geometry,
    native_digit_transform,
    native_glyph_transform,
    native_letter_transform,
    source_page_geometry,
)
from .text import RawTextCoordinate

C8_DEFAULT_DECORATION_ALIAS = "\u25ba"
"""Nonsemantic decoration alias used when no decoration role is supplied."""

_MODE0_SYMBOLS: frozenset[int] = frozenset(
    {
        0x9FF5,
        0xA1A1,
        0xA1A2,
        0xA1A3,
        0xA1AA,
        0xA1AE,
        0xA1AF,
        0xA1B0,
        0xA1B1,
        0xA3A7,
        0xA3AB,
        0xA3AC,
        0xA3AD,
        0xA3AE,
        0xA3BA,
        0xA3BB,
        0xA3BF,
        0xA3DB,
        0xA3DD,
        0xAAB1,
        0xAAB2,
    }
)

_MODE2_LATIN_ZERO_BASELINE: frozenset[int] = frozenset(
    {
        0xA0A6,
        0xA0AE,
        0xA0AF,
        0xA0BA,
        0xAAB1,
        0xAAB2,
        0xA1AA,
        0xA1AB,
        0xA1AD,
        0xA1AE,
        0xA1AF,
        *range(0xA2D9, 0xA2E0),
        0xA3A3,
        0xA3A5,
        0xA3A7,
        *range(0xA3AB, 0xA3BA),
        *range(0xA3BB, 0xA3C1),
        0xA3DC,
        *range(0xA3FB, 0xA3FE),
    }
)

_MODE2_ORDINARY_LATIN_FIXED: frozenset[int] = frozenset({0xA1C6, 0xA1C8, 0xA9AA, 0xAAB3, 0xACA3})
_MODE2_C8_SYMBOLS: frozenset[int] = frozenset(
    {0xA1C1, 0xA1DE, 0xA1E4, 0xA6B8, 0xA6C4, 0xA6C5, 0xA6C8}
)
_MODE2_HNB_SYMBOLS: frozenset[int] = frozenset(
    {
        0xA0AD,
        0xA1B4,
        0xA1B5,
        0xA1C0,
        0xA1C1,
        0xA1C3,
        0xA1E4,
        0xA2F2,
        0xA6B8,
        0xA6C4,
        0xA6CC,
        0xA6D2,
        0xA661,
    }
)
_PUNCT_OFFSET_CODES: frozenset[int] = frozenset(
    {0xA1A4, 0xA1AF, 0xA1B0, 0xA1B1, 0xA3A8, 0xA3A9, 0xA3DB, 0xA3DD}
)
_BRACKET_CODES: frozenset[int] = frozenset({0xA1B2, 0xA1B3, 0xA1B6, 0xA1B7})
_CJK_SYSTEM_EXACT_STYLES: frozenset[int] = frozenset(
    {0, 0x6084, 0x64C6, 0x9C84, 0xA4A5, 0xB94C, 0xE58C}
)
_PAREN_OFFSETS: tuple[tuple[int, int, int, int, int], ...] = (
    (18, 16, 3, 24, 1),
    (19, 18, 1, 27, -1),
    (22, 21, 0, 30, -3),
    (26, 25, -4, 36, -7),
    (30, 28, -7, 41, -10),
    (35, 33, -10, 48, -15),
    (39, 37, -14, 54, -18),
)
_DOT_QUOTE_X_OFFSETS: tuple[int, ...] = (7, 7, 8, 10, 11, 13, 15)


@dataclass(frozen=True, slots=True)
class C8PageFonts:
    """Font role indices into the font resources passed to native composition."""

    cjk: int
    latin: int
    alternate_latin: int | None = None
    decoration: tuple[int, str] | None = None
    symbols: int | None = None
    latin_state3: int | None = None
    latin_state28: int | None = None
    latin_state31: int | None = None
    cjk_sans: int | None = None
    cjk_kai: int | None = None
    cjk_system: int | None = None


@dataclass(frozen=True, slots=True)
class NativeSymbolGlyph:
    """Caller-selected `symbols`-font BMP cmap alias for an HN-B mode-0 symbol code."""

    code: int
    glyph: str


@dataclass(frozen=True, slots=True)
class NativeDecorationGlyph:
    """Explicit `8010` ornament value (`1|2|46|117`) and `decoration`-font BMP alias."""

    value: int
    glyph: str


@dataclass(frozen=True, slots=True)
class SymbolFontIdentity:
    """Expected `head.checkSumAdjustment` and PostScript name for a measured font."""

    checksum_adjustment: int
    postscript_name: str

    @staticmethod
    def is_valid_postscript_name(name: str) -> bool:
        return is_valid_postscript_name(name)


def validate_decoration_glyphs(
    glyphs: Sequence[NativeDecorationGlyph],
    roles: C8PageFonts,
) -> None:
    """Validate ornament alias entries (`native_page.rs:82-104`)."""
    if len(glyphs) > 4 or (len(glyphs) > 0 and roles.decoration is None):
        raise invalid("decoration glyphs require a decoration font and at most four entries")
    seen: set[int] = set()
    for entry in glyphs:
        if (
            entry.value not in (1, 2, 46, 117)
            or len(entry.glyph) != 1
            or ord(entry.glyph) > 0xFFFF
            or 0xD800 <= ord(entry.glyph) <= 0xDFFF
            or entry.value in seen
        ):
            raise invalid("decoration glyphs require unique admitted values and BMP aliases")
        seen.add(entry.value)


def is_mode_zero_symbol(code: int) -> bool:
    """Whether HN-B mode-0 draws `code` with the `symbols` role (`native_page.rs:125-142`)."""
    return code in _MODE0_SYMBOLS


def is_cjk_coded(character: str) -> bool:
    """Whether fallback routes `character` to `cjk` (`native_page.rs:149-158`)."""
    cp = ord(character)
    return (
        0x2E80 <= cp <= 0x9FFF
        or 0xF900 <= cp <= 0xFAFF
        or 0xFE10 <= cp <= 0xFE1F
        or 0xFE30 <= cp <= 0xFE6F
        or 0xFF00 <= cp <= 0xFFEF
    )


def admits_native_mode(header: Header) -> bool:
    """Whether native composition admits the container's variant and mode."""
    if header.variant is Variant.C8:
        return header.native_mode == 2
    if header.variant is Variant.HN_B:
        return header.native_mode in (0, 2)
    return False


def _is_ascii_alnum(ch: str) -> bool:
    return ch.isascii() and ch.isalnum()


def _is_han_range(ch: str) -> bool:
    return "\u3400" <= ch <= "\u9fff"


def _is_c8_fullwidth_letter(code: int) -> bool:
    return (0xA3C1 <= code <= 0xA3DA) or (0xA3E1 <= code <= 0xA3FA)


def _as_ctm(values: list[float]) -> tuple[float, float, float, float, float, float]:
    return (values[0], values[1], values[2], values[3], values[4], values[5])


class _PageWriter:
    __slots__ = (
        "_axes",
        "_cjk_mode",
        "_cjk_style_override",
        "_decoration_glyphs",
        "_fonts",
        "_geometry",
        "_glyph_aliases",
        "_gray",
        "_image",
        "_image_overlay",
        "_latin",
        "_legacy",
        "_non_image_painted",
        "_origin",
        "_page",
        "_roles",
        "_skew",
        "_style",
        "_symbol_glyphs",
        "_top_first",
        "_variant",
    )

    def __init__(
        self,
        *,
        page: ContentPageWriter,
        fonts: Sequence[FontObject],
        roles: C8PageFonts,
        symbol_glyphs: Sequence[NativeSymbolGlyph],
        decoration_glyphs: Sequence[NativeDecorationGlyph],
        glyph_aliases: Sequence[NativeFontGlyphAlias],
        geometry: EmpiricalPageGeometry,
        origin: tuple[int, int],
        top_first: Sequence[bool],
        variant: Variant,
        legacy: bool,
    ) -> None:
        self._page = page
        self._fonts = fonts
        self._roles = roles
        sym_map: dict[int, str] = {}
        for sym in symbol_glyphs:
            sym_map.setdefault(sym.code, sym.glyph)
        self._symbol_glyphs = sym_map
        deco_map: dict[int, str] = {}
        for deco in decoration_glyphs:
            deco_map.setdefault(deco.value, deco.glyph)
        self._decoration_glyphs = deco_map
        self._glyph_aliases = glyph_aliases
        self._geometry = geometry
        self._origin = origin
        self._top_first = top_first
        self._image = 0
        self._non_image_painted = False
        self._image_overlay: bool | None = None
        self._style: int | None = None
        self._cjk_style_override: int | None = None
        self._axes: tuple[int | None, int | None] = (None, None)
        self._latin: int | None = roles.latin
        self._skew = 0.0
        self._gray = 68
        self._cjk_mode = False
        self._variant = variant
        self._legacy = legacy

    def visit(self, offset: int, record: NativeRecord) -> None:
        del offset
        if self._legacy:
            self._visit_mode_zero(record)
            return
        if isinstance(record, (NativeGlyph, NativeDrawing)):
            self._non_image_painted = True
        is_c8 = self._variant is Variant.C8
        is_hnb = self._variant is Variant.HN_B

        if isinstance(record, NativeControl):
            tag = record.tag
            value = record.value
            if tag == 0x8001:
                return
            if is_c8 and (
                (tag == 0x8021 and value in (0x2000, 0x2009))
                or (tag in (0x80D0, 0x80D2, 0x80D5, 0x9002) and value == 0)
                or (tag == 0x80D3 and value <= 2)
                or (tag == 0x80D1 and value == 1)
            ):
                return
            if tag == 0x8024:
                if value == 0x2800:
                    self._skew = 0.0
                    return
                if value == 0x281D:
                    self._skew = 0.24
                    return
                if is_c8 and value == 0x281C:
                    self._skew = 0.225
                    return
                if value == 0x2815:
                    self._skew = 0.105
                    return
            elif tag == 0x8002:
                self._style = value
                self._cjk_style_override = None
                self._axes = (None, None)
                return
            elif tag == 0x801C and 2 <= value <= 4:
                self._cjk_style_override = value << 10
                return
            elif tag in (0x8070, 0x8071) and (
                (is_c8 and value in (1, 4, 22, 34, 36, 38, 40))
                or (is_hnb and value in (28, 36, 43))
            ):
                if tag == 0x8070:
                    self._axes = (value, self._axes[1])
                else:
                    self._axes = (self._axes[0], value)
                return
            elif tag == 0x801D:
                if value == 0:
                    self._latin = self._roles.latin
                    return
                if value == 4:
                    self._latin = self._roles.alternate_latin
                    return
                if value == 3:
                    self._latin = self._roles.latin_state3
                    return
                if is_c8 and value == 28:
                    self._latin = self._roles.latin_state28
                    return
                if is_c8 and value == 31:
                    self._latin = self._roles.latin_state31
                    return
            elif tag == 0x8067 and value in (0, 4, 5, 6, 7, 8, 9, 11):
                return
            elif tag == 0x80CE:
                if is_c8 and value == 0:
                    self._cjk_mode = True
                    return
                if value == 1:
                    self._cjk_mode = False
                    return
            elif tag in (0x8073, 0x8074, 0xC053, 0xC054):
                return
            elif tag == 0x8072 and (is_hnb or value in (0, 0x1042, 0xA3A8, 0xA0F2, 0xD2E5)):
                return
            elif is_hnb and (
                (tag == 0x8067 and value == 18) or (tag == 0x8069 and value == 0x1084)
            ):
                return
            elif tag == 0xFFFF and value == 5:
                return
            raise invalid("unverified C8 native rendering record")

        if isinstance(record, NativeEncodedString) and is_c8:
            return
        if isinstance(record, NativeExtendedControl):
            if is_c8 and record.tag == 0x80CC and record.value == 0x0204:
                return
            if (
                is_c8
                and record.tag == 0x81FF
                and 1 <= record.value <= 3
                and record.words == (0, 200)
            ):
                self._gray = 0
                return
            if is_hnb and record.tag == 0xC052 and record.value == 0xA385:
                return
            raise invalid("unverified C8 native rendering record")
        if isinstance(record, NativeEnd):
            return
        if isinstance(record, NativeGlyph):
            self._visit_mode_two_glyph(record)
            return

        if self._skew != 0.0:
            raise invalid("unverified drawing or image in skewed text state")

        if isinstance(record, NativeDrawing):
            self._visit_mode_two_drawing(record)
            return
        if isinstance(record, NativeImage):
            if is_hnb and self._non_image_painted and not self._page.image_is_bilevel(self._image):
                raise invalid("unverified HN-B image after text or drawing")
            coordinate = decode_native_image_coordinate(record.words)
            if coordinate is None:
                raise invalid("unsupported C8 native image coordinates")
            if any((w & 0xFF00) != 0xC000 for w in record.words[5:]):
                raise invalid("unverified C8 native image payload")
            self._draw_image(coordinate)
            return
        if isinstance(record, NativeImageReference) and is_c8:
            self._draw_image(record.coordinate)
            return
        raise invalid("unverified C8 native rendering record")

    def _visit_mode_two_glyph(self, record: NativeGlyph) -> None:
        x, y, style, code = record.x, record.y, record.style, record.code
        is_c8 = self._variant is Variant.C8
        is_hnb = self._variant is Variant.HN_B
        font_style = style
        if (
            is_hnb
            and (style & 0xFC00) == 0x0400
            and 2 <= ((style >> 5) & 31) <= 8
            and 2 <= (style & 31) <= 8
        ):
            style = (style & 0x03FF) | 0x1000
        if is_c8:
            if style == 0x6084:
                style = 0x1084
            elif style == 0x0508:
                style = 0x1108
            elif style == 0x64C6:
                style = 0x10C6
        if is_hnb and self._axes == (None, None) and style in (0x1001, 0x1020):
            raise invalid("unverified HN-B mode-2 zero-field glyph style")

        if is_c8 and code == 0x006C:
            character = "l"
        elif is_c8 and code == 0x0070:
            character = "p"
        elif is_hnb and code == 0xA661:
            character = "\ue6c7"
        else:
            decoded = decode_native_character(code)
            if decoded is None:
                raise invalid("unsupported C8 native character")
            character = decoded

        if style in (0x096B, 0xB94C) and not is_c8:
            raise invalid("unverified C8 title style")
        if style in (0xE58C, 0x114A, 0x154A, 0xB94C) and self._axes == (None, None):
            if not _is_han_range(character):
                raise invalid("unverified large native glyph class")

        axis_offset = self._mode_two_axis_offset(style, code)
        if code in _BRACKET_CODES and axis_offset is None:
            hnb_allowed = (
                is_hnb
                and self._axes == (None, None)
                and (
                    style == 0x10A5
                    or (
                        style in (0x08A5, 0x0CA5, 0x1084, 0x0884)
                        and code in (0xA1B2, 0xA1B3)
                    )
                )
            )
            if not hnb_allowed:
                raise invalid("unverified native bracket geometry")
        if self._axes != (None, None) and axis_offset is None and code in _PUNCT_OFFSET_CODES:
            raise invalid("unverified explicit-axis punctuation offsets")
        if code in _PUNCT_OFFSET_CODES and self._axes == (None, None) and axis_offset is None:
            if not (2 <= ((style >> 5) & 31) <= 8 and 2 <= (style & 31) <= 8):
                raise invalid("unverified native punctuation size fields")

        latin = self._latin
        cjk_alias: str | None = None
        if self._cjk_mode and (code >> 8) == 0xA0 and _is_ascii_alnum(character):
            cjk_alias = decode_gb18030_two_byte((code >> 8) & 0xFF, code & 0xFF)

        if (
            _is_han_range(character)
            or cjk_alias is not None
            or (is_c8 and (code in (0xA1A1, 0xA3A6) or _is_c8_fullwidth_letter(code)))
        ):
            cjk = self._cjk_style_font(font_style)
        else:
            cjk = self._roles.cjk

        font_role: int | None
        baseline_fraction: float | None
        if code in (0x006C, 0x0070):
            glyph_class, font_role, baseline_fraction = C8GlyphClass.CJK, self._roles.cjk, 0.0
        elif self._cjk_mode:
            if not (
                _is_ascii_alnum(character)
                or _is_han_range(character)
                or _is_c8_fullwidth_letter(code)
            ):
                raise invalid("unverified C8 CJK-mode glyph placement")
            glyph_class, font_role, baseline_fraction = C8GlyphClass.CJK, cjk, None
        elif code in _MODE2_LATIN_ZERO_BASELINE:
            glyph_class, font_role, baseline_fraction = C8GlyphClass.CJK, latin, 0.0
        elif code in _MODE2_ORDINARY_LATIN_FIXED:
            glyph_class, font_role, baseline_fraction = C8GlyphClass.CJK, self._roles.latin, 0.0
        elif is_c8 and (
            code == 0xA1CE or (code == 0xA1FA and style == 0x10A5 and self._axes == (None, None))
        ):
            self._latin = self._roles.latin
            glyph_class, font_role, baseline_fraction = C8GlyphClass.CJK, self._latin, 0.0
        elif is_c8 and code in _MODE2_C8_SYMBOLS:
            glyph_class, font_role, baseline_fraction = C8GlyphClass.CJK, latin, 0.0
        elif is_hnb and code in _MODE2_HNB_SYMBOLS:
            glyph_class, font_role, baseline_fraction = C8GlyphClass.CJK, latin, 0.0
        elif is_hnb and code in (0xA1D6, 0xA1DD):
            self._latin = self._roles.latin
            glyph_class, font_role, baseline_fraction = C8GlyphClass.CJK, self._latin, 0.0
        elif is_hnb and code == 0xA6C2 and style == 0x10A5 and self._axes == (None, None):
            glyph_class, font_role, baseline_fraction = C8GlyphClass.CJK, latin, 0.0
        elif code in (0xA1A4, 0xA3BA):
            glyph_class, font_role, baseline_fraction = C8GlyphClass.CJK, latin, 1.0 / 8.0
        elif code in (0xA1B0, 0xA1B1, 0xA1B2, 0xA1B3, 0xA1B6, 0xA1B7, 0xA3A8, 0xA3A9):
            glyph_class, font_role, baseline_fraction = C8GlyphClass.CJK, latin, None
        elif code in (0xA3DB, 0xA3DD):
            glyph_class, font_role, baseline_fraction = C8GlyphClass.CJK, self._roles.latin, None
        elif code in (0xA1A1, 0xA3A6):
            glyph_class, font_role, baseline_fraction = C8GlyphClass.CJK, cjk, None
        elif is_c8 and _is_c8_fullwidth_letter(code):
            glyph_class, font_role, baseline_fraction = C8GlyphClass.CJK, cjk, None
        elif code in (0xA1A2, 0xA1A3):
            glyph_class, font_role, baseline_fraction = C8GlyphClass.LATIN, latin, None
        elif _is_ascii_alnum(character):
            glyph_class, font_role, baseline_fraction = C8GlyphClass.LATIN, latin, None
        elif _is_han_range(character):
            glyph_class, font_role, baseline_fraction = C8GlyphClass.CJK, cjk, None
        else:
            raise invalid("unverified C8 glyph resource or placement class")

        if glyph_class is C8GlyphClass.LATIN and 0xA0B0 <= code <= 0xA0B9:
            transform = native_digit_transform(
                self._geometry, self._origin, (x, y), style, self._axes
            )
        elif glyph_class is C8GlyphClass.LATIN and (
            0xA0C1 <= code <= 0xA0DA or 0xA0E1 <= code <= 0xA0FA
        ):
            transform = native_letter_transform(
                self._geometry, self._origin, (x, y), style, self._axes, code
            )
        else:
            transform = native_glyph_transform(
                self._geometry, self._origin, (x, y), style, glyph_class, self._axes
            )

        unit = EMPIRICAL_COORDINATE_POINTS_PER_UNIT
        if baseline_fraction is not None:
            transform[5] += transform[3] * baseline_fraction - 15.0 * unit
        if code in (0xA1A2, 0xA1A3):
            transform[4] -= transform[0] / 8.0
        if is_hnb and code == 0xA6C2:
            transform[5] -= 25.0 * unit

        if axis_offset is not None:
            dx, dy = axis_offset
            transform[4] += dx * unit
            transform[5] -= dy * unit
        else:
            if code in (0xA1B2, 0xA1B3):
                dx, dy = (21.0, 6.0) if (style & 0x03FF) == 0x0084 else (25.0, 5.0)
                transform[4] += dx * unit
                transform[5] -= dy * unit
            if code in (0xA1B6, 0xA1B7, 0xA3A8):
                cols: tuple[int, int] | None = (0, 2)
            elif code in (0xA1B0, 0xA1B1, 0xA3A9):
                cols = (1, 2)
            elif code in (0xA3DB, 0xA3DD):
                cols = (3, 4)
            else:
                cols = None
            if cols is not None:
                x_col, y_col = cols
                w_idx = ((style >> 5) & 31) - 2
                h_idx = (style & 31) - 2
                book_x = 4 if code == 0xA1B6 else (-6 if code == 0xA1B7 else 0)
                transform[4] += float(_PAREN_OFFSETS[w_idx][x_col] + book_x) * unit
                transform[5] -= float(_PAREN_OFFSETS[h_idx][y_col]) * unit
            if code in (0xA1A4, 0xA1AF):
                w_idx = ((style >> 5) & 31) - 2
                transform[4] += float(_DOT_QUOTE_X_OFFSETS[w_idx]) * unit

        if self._skew != 0.0:
            transform[2] = transform[0] * self._skew

        ctm = _as_ctm(transform)
        if cjk_alias is not None:
            resolved_alias = lookup_alias(self._glyph_aliases, cjk, character) or cjk_alias
            self._page.glyph_with_alias_text(cjk, resolved_alias, ctm, self._gray, character)
            return
        if character == "\ue6c7":
            selected = self._select_font(font_role, character)
            if 0 <= selected < len(self._fonts) and not self._fonts[selected].supports(
                self._glyph(selected, character)
            ):
                sub_char = "\u0403"
                sub_font = self._select_font(self._roles.latin, sub_char)
                sub_glyph = self._glyph(sub_font, sub_char)
                self._page.glyph_with_replacement_text(
                    sub_font, sub_glyph, ctm, self._gray, character
                )
                return
        selected_font = self._select_font(font_role, character)
        self._draw_text(selected_font, character, ctm, self._gray)

    def _mode_two_axis_offset(self, style: int, code: int) -> tuple[float, float] | None:
        is_c8 = self._variant is Variant.C8
        is_hnb = self._variant is Variant.HN_B
        if (is_c8 or style == 0x1021) and self._axes == (None, None) and code in (0xA3DB, 0xA3DD):
            if style == 0x1021:
                return (21.0, 3.0)
            if style == 0x1022:
                return (21.0, 1.0)
            if style == 0x1041:
                return (24.0, 3.0)
            return None
        if is_c8 and style == 0x1084 and self._axes == (None, None) and code in (0xA1B2, 0xA1B3):
            return (21.0, 6.0)
        if is_c8 and style == 0x10A5 and self._axes == (None, None):
            if code == 0xA1B6:
                return (30.0, -4.0)
            if code == 0xA1B7:
                return (20.0, -4.0)
            return None
        if is_hnb:
            if self._axes == (43, 43):
                if code == 0xA3A8:
                    return (27.0, -4.0)
                if code in (0xA1B0, 0xA1B1, 0xA3A9):
                    return (25.0, -4.0)
                if code == 0xA1B6:
                    return (30.0, -4.0)
                if code == 0xA1B7:
                    return (20.0, -4.0)
                if code in (0xA1B2, 0xA1B3):
                    return (25.0, 4.0)
            elif self._axes == (28, 28) and code in (0xA1B2, 0xA1B3):
                return (16.0, 8.0)
            return None
        ax_w, ax_h = self._axes
        if ax_w is not None and ax_w == ax_h:
            table = {
                22: (14.0, 13.0, 6.0, 19.0, 4.0),
                34: (21.0, 20.0, 0.0, 29.0, -3.0),
                40: (25.0, 23.0, -2.0, 34.0, -5.0),
            }.get(ax_w)
            if table is not None:
                op, cl, down, sq, sq_down = table
                if code == 0xA3A8:
                    return (op, down)
                if code == 0xA3A9:
                    return (cl, down)
                if code in (0xA3DB, 0xA3DD):
                    return (sq, sq_down)
        return None

    def _visit_mode_two_drawing(self, record: NativeDrawing) -> None:
        tag = record.tag
        if tag == 0x8090:
            (raw_x, y), (raw_width, height) = record.points
            flags = raw_x & 0xC000
            width = raw_width & 0x3FFF
            if (
                flags not in (0, 0xC000)
                or (raw_width & 0xC000) != flags
                or (y & 0xC000) != 0
                or (height & 0xC000) != 0
                or width < 30
                or height < 45
                or self._axes != (None, None)
            ):
                raise invalid("unverified C8 radical flags, dimensions or axes")
            unit = EMPIRICAL_COORDINATE_POINTS_PER_UNIT
            left, _, _, top = self._geometry.media_box()
            rx = float(raw_x & 0x3FFF) - float(self._origin[0])
            ry = float(y) - float(self._origin[1])
            rw = float(width)
            rh = float(height)
            raw_pts = (
                (rx - 45.0, ry + rh - 25.0),
                (rx - 25.0, ry + rh - 45.0),
                (rx + 10.0, ry + rh),
                (rx + 30.0, ry),
                (rx + rw + 20.0, ry),
            )
            path = tuple((left + px * unit, top - py * unit) for px, py in raw_pts)
            self._page.stroke_polyline(path, 4.0 * unit, self._gray)
            return
        if 0x8006 <= tag <= 0x8008:
            if tag == 0x8008 and any(
                (w & 0xC000) != 0 for pt in record.points for w in pt
            ):
                raise invalid("unverified C8 segment coordinate flags")
            start, end = empirical_c8_segment(
                self._geometry, self._origin, record.points, record.style
            )
            self._draw_segment(start, end)
            return
        if tag == 0x8010 and record.style in (1, 2, 46, 117):
            value = record.style
            if value == 117 and (
                self._variant is not Variant.C8
                or self._axes != (None, None)
                or self._style not in (0x1084, 0x10A5)
            ):
                raise invalid("unverified C8 decoration 117 state")
            if self._roles.decoration is None:
                role: int | None = None
                default_alias = C8_DEFAULT_DECORATION_ALIAS
            else:
                role, default_alias = self._roles.decoration
            explicit_alias = self._decoration_glyphs.get(value)
            if explicit_alias is not None:
                if role is None:
                    raise invalid("missing mapped decoration font")
                font_idx, alias = role, explicit_alias
            else:
                font_idx = self._select_font_with_glyph(role, default_alias, default_alias)
                alias = default_alias
            if self._style is not None:
                eff_style = self._style
            elif self._axes != (None, None):
                eff_style = 0
            else:
                raise invalid("missing C8 decoration style")
            deco = empirical_c8_horizontal_decoration(
                self._geometry, self._origin, record.points, eff_style, self._axes
            )
            if 0 <= font_idx < len(self._fonts) and self._fonts[font_idx].has_horizontal_bands(
                alias
            ):
                fg = deco.first_glyph
                stretched = (2.0 * deco.clip[2], fg[1], fg[2], fg[3], fg[4], fg[5])
                self._page.decoration_glyph(font_idx, alias, stretched, deco.clip)
                return
            fg = deco.first_glyph
            for idx in range(deco.glyph_count):
                tile = (fg[0], fg[1], fg[2], fg[3], fg[4] + float(idx) * fg[0], fg[5])
                self._page.decoration_glyph(font_idx, alias, tile, deco.clip)
            return
        raise invalid("unverified C8 native rendering record")

    def _visit_mode_zero(self, record: NativeRecord) -> None:
        if isinstance(record, NativeEnd):
            return
        if isinstance(record, NativeControl):
            tag = record.tag
            value = record.value
            if (
                tag in (0x8001, 0xC053)
                or (tag == 0x8072 and value in (0, 0xC2C7))
                or (tag == 0x8073 and 41 <= value <= 43)
                or (tag == 0x8074 and value in (0xC8CE, 0xB5C8, 0xB5C4))
                or (tag == 0x80CE and value == 1)
                or (tag == 0x801D and value in (0, 4))
                or (tag == 0x8067 and value == 6)
                or (tag == 0xFFFF and value == 5)
            ):
                return
            if tag == 0x8002:
                self._axes = (None, None)
                return
            if tag == 0x8070 and value == 36:
                self._axes = (36, self._axes[1])
                return
            if tag == 0x8071 and value == 36:
                self._axes = (self._axes[0], 36)
                return
            raise invalid("unverified HN-B mode-0 rendering record")
        if isinstance(record, NativeDrawing) and record.tag == 0x8006 and record.style == 0xA385:
            (x1, y1), (x2, y2) = record.points
            pts = (
                (x1 & 0x3FFF if (x1 & 0xC000) == 0xC000 else x1, y1),
                (x2 & 0x3FFF if (x2 & 0xC000) == 0xC000 else x2, y2),
            )
            p0, p1 = empirical_c8_segment(self._geometry, self._origin, pts, 0xA385)
            dy = 5.0 * EMPIRICAL_COORDINATE_POINTS_PER_UNIT
            self._draw_segment((p0[0], p0[1] + dy), (p1[0], p1[1] + dy))
            return
        if isinstance(record, NativeGlyph):
            x, y, style, code = record.x, record.y, record.style, record.code
            character = decode_native_character_for_mode(0, code)
            if character is None:
                raise invalid("unsupported HN-B mode-0 character")
            if is_mode_zero_symbol(code):
                g_class = (
                    C8GlyphClass.CJK if code in (0xA3BA, 0xA3DB, 0xA3DD) else C8GlyphClass.LATIN
                )
                font_role: int | None = self._roles.symbols
            elif code in (0xA3A8, 0xA3A9):
                g_class, font_role = C8GlyphClass.CJK, self._roles.latin
            elif code == 0xA3AF:
                g_class, font_role = C8GlyphClass.CJK, self._roles.cjk
            elif 0xA980 <= code <= 0xA9B3:
                g_class, font_role = C8GlyphClass.LATIN, self._roles.alternate_latin
            elif (
                0xA3B0 <= code <= 0xA3B9
                or 0xA3C1 <= code <= 0xA3DA
                or 0xA3E1 <= code <= 0xA3FA
            ):
                g_class, font_role = C8GlyphClass.LATIN, self._roles.latin
            else:
                g_class, font_role = C8GlyphClass.CJK, self._cjk_style_font(style)

            if 0xA3B0 <= code <= 0xA3B9:
                transform = mode_zero_digit_transform(
                    self._geometry, self._origin, (x, y), style, self._axes
                )
            else:
                transform = mode_zero_glyph_transform(
                    self._geometry, self._origin, (x, y), style, g_class, self._axes
                )
            if code == 0xAAB2:
                hf = style & 31
                if self._axes == (36, 36) or (hf == 4 and self._axes == (None, None)):
                    left_shift = 33.0
                elif hf == 0 and self._axes == (None, None):
                    left_shift = 31.0
                elif hf == 5 and self._axes == (None, None):
                    left_shift = 34.0
                else:
                    raise invalid("unverified HN-B mode-0 hyphen geometry")
                transform[4] -= left_shift * EMPIRICAL_COORDINATE_POINTS_PER_UNIT

            ctm = _as_ctm(transform)
            sym_glyph = self._symbol_glyphs.get(code)
            if sym_glyph is not None:
                if self._roles.symbols is None:
                    raise invalid("native symbol glyphs require a symbols font role")
                self._page.mapped_glyph(self._roles.symbols, sym_glyph, character, ctm, 68)
            else:
                selected = self._select_font(font_role, character)
                self._draw_text(selected, character, ctm, 68)
            return
        raise invalid("unverified HN-B mode-0 rendering record")

    def _cjk_style_font(self, style: int) -> int:
        eff = style if self._cjk_style_override is None else self._cjk_style_override
        high = eff & 0xFC00
        selected: int | None
        if high == 0x0800:
            selected = self._roles.cjk_sans
        elif high == 0x0C00:
            selected = self._roles.cjk_kai
        elif high in (0x0400, 0x1400) or eff in _CJK_SYSTEM_EXACT_STYLES:
            selected = self._roles.cjk_system
        else:
            selected = None
        return self._roles.cjk if selected is None else selected

    def _glyph(self, font: int, character: str) -> str:
        return lookup_alias(self._glyph_aliases, font, character) or character

    def _select_font(self, role: int | None, character: str) -> int:
        glyph = character if role is None else self._glyph(role, character)
        return self._select_font_with_glyph(role, character, glyph)

    def _select_font_with_glyph(self, role: int | None, character: str, glyph: str) -> int:
        if role is not None:
            if not (0 <= role < len(self._fonts)):
                return role
            if self._fonts[role].supports(glyph):
                return role
        return self._roles.cjk if is_cjk_coded(character) else self._roles.latin

    def _draw_segment(self, start: tuple[float, float], end: tuple[float, float]) -> None:
        if start[0] == end[0] or start[1] == end[1]:
            self._page.stroke_polyline((start, end), 0.0, 127)
        else:
            self._page.segment(start, end, 0.0)

    def _draw_text(
        self,
        font: int,
        character: str,
        ctm: tuple[float, float, float, float, float, float],
        gray: int,
    ) -> None:
        glyph = self._glyph(font, character)
        if glyph == character:
            self._page.glyph_with_gray(font, character, ctm, gray)
        else:
            self._page.mapped_glyph(font, glyph, character, ctm, gray)

    def _draw_image(self, coordinate: RawTextCoordinate) -> None:
        if coordinate.width == 0 or coordinate.height == 0:
            raise invalid("native image extents must be nonzero")
        unit = EMPIRICAL_COORDINATE_POINTS_PER_UNIT
        x = (float(coordinate.x) - float(self._origin[0])) * unit
        y = (
            self._geometry.size.height_points
            - (float(coordinate.y) - float(self._origin[1])) * unit
        )
        width = float(coordinate.width) * unit
        height = float(coordinate.height) * unit
        if self._top_first[self._image]:
            ctm = (width, 0.0, 0.0, height, x, y - height)
        else:
            ctm = (width, 0.0, 0.0, -height, x, y)
        if self._image_overlay is None:
            self._image_overlay = self._non_image_painted
        overlay = self._variant is Variant.HN_B and self._image_overlay
        if overlay:
            self._page.bilevel_overlay(self._image, ctm)
        else:
            self._page.image(self._image, ctm)
        self._image += 1


def write_c8_native_page(
    reader: Hnc8Reader,
    document: PdfDocument,
    fonts: Sequence[FontObject],
    roles: C8PageFonts,
    symbol_glyphs: Sequence[NativeSymbolGlyph],
    decoration_glyphs: Sequence[NativeDecorationGlyph],
    glyph_aliases: Sequence[NativeFontGlyphAlias],
    images: Sequence[ImageObject],
    top_first: Sequence[bool],
    links: Sequence[Link] = (),
) -> int:
    """Emit and finish the current C8/HN-B native text page (`native_page.rs:187-296`)."""
    header = reader.header
    current = reader.current_page
    loc = Location(
        header.variant,
        0 if current is None else current.page.text.offset,
        None if current is None else current.page.page_number,
        None,
    )
    try:
        validate_aliases(glyph_aliases, len(fonts), reader.limits)
        validate_decoration_glyphs(decoration_glyphs, roles)
        if decoration_glyphs and header.native_mode != 2:
            raise invalid("decoration glyphs require native mode 2")
    except Caj2pdfError as err:
        raise loc.locate(err) from None

    if header.variant not in (Variant.C8, Variant.HN_B):
        raise loc.unsupported("native page composition variant")
    if not admits_native_mode(header):
        raise loc.unsupported("native page rendering mode")
    if header.variant is Variant.HN_B and header.native_mode == 0 and images:
        raise loc.locate(invalid("unverified HN-B mode-0 image composition"))
    if current is None:
        raise loc.malformed("no current page")
    if len(images) != current.page.image_count or len(top_first) != len(images):
        raise loc.locate(invalid("native page image resources differ from declared count"))
    if header.page_size is None:
        raise loc.locate(invalid("native page size is missing"))
    legacy = header.native_mode == 0
    try:
        geometry = (
            mode_zero_page_geometry(header.page_size)
            if legacy
            else source_page_geometry(header.page_size)
        )
    except Caj2pdfError as err:
        raise loc.locate(err) from None
    if header.native_origin is None:
        raise loc.locate(invalid("native page origin is missing"))

    try:
        page = document.begin_content_page(geometry.size, fonts, images)
    except Caj2pdfError as err:
        raise loc.locate(err) from None

    writer = _PageWriter(
        page=page,
        fonts=fonts,
        roles=roles,
        symbol_glyphs=symbol_glyphs,
        decoration_glyphs=decoration_glyphs,
        glyph_aliases=glyph_aliases,
        geometry=geometry,
        origin=header.native_origin,
        top_first=top_first,
        variant=header.variant,
        legacy=legacy,
    )
    visit_native_records(reader, writer)

    page_number = current.page.page_number
    first = bisect.bisect_left(links, page_number, key=lambda lk: lk.page)
    last = bisect.bisect_right(links, page_number, key=lambda lk: lk.page)
    page_h = geometry.size.height_points
    annotations = [
        LinkAnnotation(
            rect=(
                lk.rect[0] / 100.0,
                page_h - lk.rect[3] / 100.0,
                lk.rect[2] / 100.0,
                page_h - lk.rect[1] / 100.0,
            ),
            rgb=lk.rgb,
            uri=lk.uri,
        )
        for lk in links[first:last]
    ]
    try:
        return page.finish_with_links(annotations)
    except Caj2pdfError as err:
        raise loc.locate(err) from None


__all__ = [
    "C8_DEFAULT_DECORATION_ALIAS",
    "C8_MAX_FONTS",
    "C8PageFonts",
    "NativeDecorationGlyph",
    "NativeSymbolGlyph",
    "SymbolFontIdentity",
    "admits_native_mode",
    "is_cjk_coded",
    "is_mode_zero_symbol",
    "validate_decoration_glyphs",
    "write_c8_native_page",
]
