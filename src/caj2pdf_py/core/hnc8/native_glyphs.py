"""Validated per-font BMP glyph alias tables for native-text rendering.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/hnc8/native_glyphs.rs` (MIT licence).
"""

from __future__ import annotations

import bisect
from collections.abc import Sequence
from dataclasses import dataclass

from ..error import invalid, limit
from ..limits import Limits

C8_MAX_FONTS = 11
"""Maximum font roles supplied to native-text composition (`native_page.rs`)."""

MAX_NATIVE_FONT_GLYPHS = C8_MAX_FONTS * 65536
"""Maximum ordinary glyph aliases: one per BMP character per font role."""

# Rust 64-bit `size_of::<NativeFontGlyphAlias>()`: usize (8) + char (4) + char (4) = 16.
SIZE_OF_NATIVE_FONT_GLYPH_ALIAS = 16


@dataclass(frozen=True, slots=True)
class NativeFontGlyphAlias:
    """Maps `(font_index, semantic_character)` to a source-font BMP cmap character."""

    font: int
    character: str
    glyph: str


def validate_aliases(
    aliases: Sequence[NativeFontGlyphAlias],
    fonts: int,
    limits: Limits,
) -> None:
    """Verify bounds, valid font indices, BMP scalars, and strictly sorted unique keys."""
    if len(aliases) > MAX_NATIVE_FONT_GLYPHS:
        raise limit("native font glyph aliases", MAX_NATIVE_FONT_GLYPHS, len(aliases))
    limits.check_allocation(len(aliases) * SIZE_OF_NATIVE_FONT_GLYPH_ALIAS)
    previous: tuple[int, str] | None = None
    for entry in aliases:
        key = (entry.font, entry.character)
        if (
            entry.font < 0
            or entry.font >= fonts
            or len(entry.character) != 1
            or len(entry.glyph) != 1
            or ord(entry.character) > 0xFFFF
            or 0xD800 <= ord(entry.character) <= 0xDFFF
            or ord(entry.glyph) > 0xFFFF
            or 0xD800 <= ord(entry.glyph) <= 0xDFFF
            or (previous is not None and previous >= key)
        ):
            raise invalid(
                "font glyph aliases require valid font indices, BMP characters "
                "and strictly sorted unique keys"
            )
        previous = key


def aliases_for_font(
    aliases: Sequence[NativeFontGlyphAlias],
    font: int,
) -> Sequence[NativeFontGlyphAlias]:
    """Return the contiguous subslice of sorted `aliases` belonging to `font`."""
    start = bisect.bisect_left(aliases, font, key=lambda e: e.font)
    end = bisect.bisect_right(aliases, font, key=lambda e: e.font)
    return aliases[start:end]


def lookup_alias(
    aliases: Sequence[NativeFontGlyphAlias],
    font: int,
    character: str,
) -> str | None:
    """Binary-search sorted `aliases` for `(font, character)`."""
    target = (font, character)
    idx = bisect.bisect_left(aliases, target, key=lambda e: (e.font, e.character))
    if idx < len(aliases) and (aliases[idx].font, aliases[idx].character) == target:
        return aliases[idx].glyph
    return None


__all__ = [
    "C8_MAX_FONTS",
    "MAX_NATIVE_FONT_GLYPHS",
    "SIZE_OF_NATIVE_FONT_GLYPH_ALIAS",
    "NativeFontGlyphAlias",
    "aliases_for_font",
    "lookup_alias",
    "validate_aliases",
]
