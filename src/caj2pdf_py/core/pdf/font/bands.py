"""Recognize horizontally constant TrueType ornament glyphs.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/pdf/font/bands.rs` (MIT licence).

Only small, simple, instruction-free rectangle contours spanning `[<=0, >=em]`
qualify. Other glyphs retain ordinary repeated placement.
"""

from __future__ import annotations

import struct
from typing import TYPE_CHECKING

from ...error import invalid
from ...iosrc import Cancellation
from ...limits import Limits

if TYPE_CHECKING:
    from . import OpenTypeFont

_MAX_GLYPH_BYTES = 512
_MAX_CONTOURS = 8


def detect_horizontal_bands(
    font: OpenTypeFont,
    character: str,
    limits: Limits,
    cancellation: Cancellation,
) -> bool:
    """Return True iff `character` is a proven horizontal-band rectangle glyph."""
    if font.is_cff():
        return False
    glyph = font.glyph(character)
    face = font.face()
    em = face.units_per_em
    bearing = face.glyph_hor_side_bearing(glyph.id)
    if bearing is None:
        return False
    is_long = face.loca_is_long
    entry = 4 if is_long else 2
    loca_span = font.outlines[1]
    assert loca_span is not None
    locations, location_bytes = loca_span
    at = glyph.id * entry
    if at + 2 * entry > location_bytes:
        raise invalid("TrueType glyph locations are truncated")
    offsets = font.fetch(locations + at, 2 * entry, limits, cancellation)
    if is_long:
        first, last = struct.unpack(">II", offsets)
    else:
        raw_first, raw_last = struct.unpack(">HH", offsets)
        first, last = raw_first * 2, raw_last * 2
    glyf_span = font.outlines[0]
    assert glyf_span is not None
    outline, outline_bytes = glyf_span
    if first > last or last > outline_bytes:
        raise invalid("invalid TrueType glyph location")
    length = last - first
    if not (10 <= length <= _MAX_GLYPH_BYTES):
        return False
    data = font.fetch(outline + first, length, limits, cancellation)
    return bool(rectangles(data, em, bearing))


def rectangles(data: bytes, em: int, bearing: int) -> bool | None:
    """Validate at most 8 disjoint rectangle contours spanning `[<=0, >=em]`.

    Returns `None` on truncated input, `False` on unproven geometry, and `True`
    when every contour is a verified horizontal band.
    """
    pos = 0
    end = len(data)

    def read_byte() -> int | None:
        nonlocal pos
        if pos >= end:
            return None
        val = data[pos]
        pos += 1
        return val

    def read_word() -> int | None:
        nonlocal pos
        if pos + 2 > end:
            return None
        val = int(struct.unpack_from(">h", data, pos)[0])
        pos += 2
        return val

    raw_contours = read_word()
    if raw_contours is None or raw_contours < 0:
        return None
    contours = raw_contours
    if not (1 <= contours <= _MAX_CONTOURS):
        return False
    b0 = read_word()
    b1 = read_word()
    b2 = read_word()
    b3 = read_word()
    if b0 is None or b1 is None or b2 is None or b3 is None:
        return None
    bounds = (b0, b1, b2, b3)
    if bounds[0] != bearing:
        return False
    for contour in range(contours):
        end_pt = read_word()
        if end_pt is None:
            return None
        if end_pt != 4 * contour + 3:
            return False
    instructions = read_word()
    if instructions is None:
        return None
    if instructions != 0:
        return False

    count = 4 * contours
    flags: list[int] = [0] * count
    at = 0
    while at < count:
        flag = read_byte()
        if flag is None:
            return None
        if (flag & 1) == 0 or (flag & 0x80) != 0:
            return False
        if (flag & 8) == 0:
            run = 1
        else:
            repeat = read_byte()
            if repeat is None:
                return None
            run = 1 + repeat
        if at + run > count:
            return False
        for i in range(at, at + run):
            flags[i] = flag
        at += run

    xs = [0] * count
    ys = [0] * count
    for axis, coords in enumerate((xs, ys)):
        value = 0
        short = 2 << axis
        same = 16 << axis
        for i, flag in enumerate(flags):
            if (flag & short) != 0:
                mag = read_byte()
                if mag is None:
                    return None
                delta = mag if (flag & same) != 0 else -mag
            elif (flag & same) != 0:
                delta = 0
            else:
                word = read_word()
                if word is None:
                    return None
                delta = word
            value += delta
            coords[i] = value

    if bounds != (min(xs), min(ys), max(xs), max(ys)):
        return False

    vertical: list[tuple[int, int]] = []
    for c in range(contours):
        base = c * 4
        cxs = xs[base : base + 4]
        cys = ys[base : base + 4]
        x0, x1 = min(cxs), max(cxs)
        y0, y1 = min(cys), max(cys)
        if x0 > 0 or x1 < em or y0 >= y1:
            return False
        # Opposite winding in overlapping contours could create holes; only
        # separated bands have a coverage proof independent of winding.
        if any(y0 < b and a < y1 for a, b in vertical):
            return False
        vertical.append((y0, y1))
        seen = 0
        for i in range(4):
            px, py = cxs[i], cys[i]
            if px not in (x0, x1) or py not in (y0, y1):
                return False
            corner = int(px == x1) + 2 * int(py == y1)
            seen |= 1 << corner
            nx, ny = cxs[(i + 1) % 4], cys[(i + 1) % 4]
            if px != nx and py != ny:
                return False
        if seen != 15:
            return False
    return True


__all__ = ["detect_horizontal_bands", "rectangles"]
