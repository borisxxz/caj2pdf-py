"""Explicit glyph/text pairs with stable, bounded PDF CIDs.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/pdf/font/encoding.rs` (MIT licence).
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass

from ...error import limit
from ...limits import Limits

# Rust `size_of::<GlyphCharacters>()` (two `char` scalars = 8 bytes) and `size_of::<u16>()` (2).
_SIZE_OF_GLYPH_CHARACTERS = 8
_SIZE_OF_U16 = 2


def has_code(bitmap: bytes | bytearray, code: int) -> bool:
    """Whether BMP `code` is set in a 65,536-bit character bitmap."""
    return (bitmap[code >> 3] & (1 << (code & 7))) != 0


def mark_code(bitmap: bytearray, code: int) -> None:
    """Set BMP `code` in a 65,536-bit character bitmap."""
    bitmap[code >> 3] |= 1 << (code & 7)


def _next_power_of_two(n: int) -> int:
    if n <= 1:
        return 1
    return 1 << (n - 1).bit_length()


@dataclass(frozen=True, slots=True)
class GlyphCharacters:
    """One `(glyph, semantic text)` character pair assigned a PDF CID."""

    glyph: str
    text: str


class CharacterMap:
    """First-use CID table matching Rust `CharacterMap` capacity accounting.

    Zero is reserved for `.notdef`. Lookup uses a Python `dict`, while
    `_entries_cap` and `_slots_cap` track the exact power-of-two Vec/hash-slot
    capacities checked against `Limits.max_allocation_bytes` in `encoding.rs`.
    """

    __slots__ = ("_entries_cap", "_index", "_slots_cap", "entries", "maximum")

    def __init__(self, maximum: int) -> None:
        self.entries: list[GlyphCharacters] = []
        self._index: dict[GlyphCharacters, int] = {}
        self._entries_cap = 0
        self._slots_cap = 0
        self.maximum = maximum

    def code(self, pair: GlyphCharacters, limits: Limits) -> int:
        existing = self._index.get(pair)
        if existing is not None:
            return existing
        nxt = len(self.entries) + 1
        if nxt > self.maximum:
            raise limit("PDF mapped font CIDs", self.maximum, nxt)
        entries_target = max(_next_power_of_two(nxt), 4)
        slots_target = max(_next_power_of_two(2 * nxt), 8)
        # Include the old buffers while either allocation is being replaced.
        entries_bytes = (
            max(entries_target, self._entries_cap)
            + (self._entries_cap if entries_target > self._entries_cap else 0)
        ) * _SIZE_OF_GLYPH_CHARACTERS
        slots_bytes = (
            max(slots_target, self._slots_cap)
            + (self._slots_cap if slots_target > self._slots_cap else 0)
        ) * _SIZE_OF_U16
        total_bytes = entries_bytes + slots_bytes
        limits.check_allocation(total_bytes)
        if self._entries_cap < entries_target:
            self._entries_cap = entries_target
        if self._slots_cap < slots_target:
            self._slots_cap = slots_target
        self.entries.append(pair)
        self._index[pair] = nxt
        return nxt


class Characters:
    """Source character selected by each used PDF CID (Unicode bitmap or mapped pairs)."""

    __slots__ = ("_bitmap", "_entries")

    def __init__(
        self,
        *,
        bitmap: bytes | bytearray | None = None,
        entries: list[GlyphCharacters] | None = None,
    ) -> None:
        self._bitmap = bitmap
        self._entries = entries

    @classmethod
    def unicode(cls, bitmap: bytes | bytearray) -> Characters:
        return cls(bitmap=bitmap)

    @classmethod
    def mapped(cls, entries: list[GlyphCharacters]) -> Characters:
        return cls(entries=entries)

    def contains(self, code: int) -> bool:
        if self._bitmap is not None:
            return 0 <= code < len(self._bitmap) * 8 and has_code(self._bitmap, code)
        assert self._entries is not None
        return 0 < code <= len(self._entries)

    def glyph(self, code: int) -> str | None:
        if self._bitmap is not None:
            if not self.contains(code):
                return None
            if 0xD800 <= code <= 0xDFFF or code > 0x10FFFF:
                return None
            return chr(code)
        assert self._entries is not None
        if 1 <= code <= len(self._entries):
            return self._entries[code - 1].glyph
        return None

    def codes(self) -> Iterator[int]:
        if self._bitmap is not None:
            bitmap = self._bitmap
            for byte_idx, byte_val in enumerate(bitmap):
                if byte_val == 0:
                    continue
                base = byte_idx << 3
                for bit in range(8):
                    if byte_val & (1 << bit):
                        yield base + bit
        else:
            assert self._entries is not None
            yield from range(1, len(self._entries) + 1)

    def count(self) -> int:
        if self._bitmap is not None:
            return sum(b.bit_count() for b in self._bitmap)
        assert self._entries is not None
        return len(self._entries)

    def is_empty(self) -> bool:
        if self._bitmap is not None:
            return not any(self._bitmap)
        assert self._entries is not None
        return len(self._entries) == 0

    def last_code(self) -> int | None:
        if self._bitmap is not None:
            bitmap = self._bitmap
            for byte_idx in range(len(bitmap) - 1, -1, -1):
                byte_val = bitmap[byte_idx]
                if byte_val:
                    return (byte_idx << 3) + (byte_val.bit_length() - 1)
            return None
        assert self._entries is not None
        return len(self._entries) if self._entries else None


__all__ = ["CharacterMap", "Characters", "GlyphCharacters", "has_code", "mark_code"]
