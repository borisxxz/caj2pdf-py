"""Empirical page MediaBox and image CTM geometry for HN/C8 composition.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/hnc8/placement.rs` (MIT licence).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum, auto

from ..error import invalid
from ..pdf.document import PageSpec
from .text import RawTextCoordinate

EMPIRICAL_COORDINATE_POINTS_PER_UNIT: float = 72.0 / 742.0
"""Measured points per raw HN-A/C8 coordinate unit (`placement.rs:18`)."""

EMPIRICAL_PLACEMENT_TOLERANCE_POINTS: float = 0.00005
"""Precision tolerance when translating coordinates onto a PDF origin (`placement.rs:21`)."""


@dataclass(frozen=True)
class EmpiricalPageGeometry:
    """Page origin and positive PDF point dimensions (`placement.rs:29-33`)."""

    origin_points: tuple[float, float]
    size: PageSpec

    def media_box(self) -> tuple[float, float, float, float]:
        """Validate and return `(left, bottom, right, top)` (`placement.rs:36-72`)."""
        left, bottom = float(self.origin_points[0]), float(self.origin_points[1])
        width = float(self.size.width_points)
        height = float(self.size.height_points)
        if not (math.isfinite(left) and math.isfinite(bottom)):
            raise invalid("empirical PDF origin must be finite")
        if not (math.isfinite(width) and math.isfinite(height)) or width <= 0.0 or height <= 0.0:
            raise invalid("empirical page dimensions must be finite and positive")
        right = left + width
        top = bottom + height
        if not (math.isfinite(right) and math.isfinite(top)) or right <= left or top <= bottom:
            raise invalid("empirical page rectangle overflows or collapses at the supplied origin")
        if (
            abs((right - left) - width) > EMPIRICAL_PLACEMENT_TOLERANCE_POINTS
            or abs((top - bottom) - height) > EMPIRICAL_PLACEMENT_TOLERANCE_POINTS
        ):
            raise invalid("empirical PDF origin cannot preserve the page dimension precision")
        return left, bottom, right, top


def _pixel_points(pixels: int) -> float:
    """Multiply by `72.0` then divide by `300.0` (never `* 0.24`, `placement.rs:586-590`)."""
    return float(pixels) * 72.0 / 300.0


def empirical_page_from_pixels(
    pixel_width: int,
    pixel_height: int,
    origin_points: tuple[float, float] = (0.0, 0.0),
) -> EmpiricalPageGeometry:
    """Derive 300-DPI page geometry from pixel dimensions (`placement.rs:80-92`)."""
    if pixel_width <= 0 or pixel_height <= 0:
        raise invalid("empirical image dimensions must be positive")
    geom = EmpiricalPageGeometry(
        origin_points=(float(origin_points[0]), float(origin_points[1])),
        size=PageSpec(_pixel_points(pixel_width), _pixel_points(pixel_height)),
    )
    geom.media_box()
    return geom


def source_page_geometry(
    source_size: tuple[int, int],
    origin_points: tuple[float, float] = (0.0, 0.0),
) -> EmpiricalPageGeometry:
    """Derive page geometry from declared HN-A/C8 source units (`placement.rs:122-127`)."""
    w_raw, h_raw = source_size
    if w_raw <= 0 or h_raw <= 0:
        raise invalid("declared source dimensions must be positive")
    geom = EmpiricalPageGeometry(
        origin_points=(float(origin_points[0]), float(origin_points[1])),
        size=PageSpec(
            float(w_raw) * EMPIRICAL_COORDINATE_POINTS_PER_UNIT,
            float(h_raw) * EMPIRICAL_COORDINATE_POINTS_PER_UNIT,
        ),
    )
    geom.media_box()
    return geom


def mode_zero_page_geometry(source_size: tuple[int, int]) -> EmpiricalPageGeometry:
    """HN-B mode-0 page extents add 10 PDF points to both axes (`placement.rs:131-136`)."""
    base = source_page_geometry(source_size)
    return EmpiricalPageGeometry(
        origin_points=base.origin_points,
        size=PageSpec(base.size.width_points + 10.0, base.size.height_points + 10.0),
    )


def _image_transform(
    page: EmpiricalPageGeometry,
    coord_x: int,
    coord_y: int,
    width_points: float,
    height_points: float,
) -> tuple[float, float, float, float, float, float]:
    """Compute base top-origin CTM `[w, 0, 0, -h, x, y]` (`placement.rs:161-185`)."""
    left, bottom, _right, top = page.media_box()
    if coord_x < 0 or coord_x > 0xFFFF or coord_y < 0 or coord_y > 0xFFFF:
        raise ValueError("raw coordinate words must fit u16 (0..65535)")
    x_offset = float(coord_x) * EMPIRICAL_COORDINATE_POINTS_PER_UNIT
    y_offset = float(coord_y) * EMPIRICAL_COORDINATE_POINTS_PER_UNIT
    x = left + x_offset
    y = top - y_offset
    if (
        not (math.isfinite(x) and math.isfinite(y))
        or abs((x - left) - x_offset) > EMPIRICAL_PLACEMENT_TOLERANCE_POINTS
        or abs((top - y) - y_offset) > EMPIRICAL_PLACEMENT_TOLERANCE_POINTS
        or abs((y - bottom) - (page.size.height_points - y_offset))
        > EMPIRICAL_PLACEMENT_TOLERANCE_POINTS
    ):
        raise invalid("empirical PDF origin cannot preserve the selected coordinate precision")
    return (width_points, 0.0, 0.0, -height_points, x, y)


def empirical_image_transform(
    page: EmpiricalPageGeometry,
    pixel_width: int,
    pixel_height: int,
    coordinate_xy: tuple[int, int] = (0, 0),
) -> tuple[float, float, float, float, float, float]:
    """Place a 300-DPI pixel-sized image on `page` (`placement.rs:111-118`)."""
    if pixel_width <= 0 or pixel_height <= 0:
        raise invalid("empirical image dimensions must be positive")
    return _image_transform(
        page,
        coordinate_xy[0],
        coordinate_xy[1],
        _pixel_points(pixel_width),
        _pixel_points(pixel_height),
    )


def source_image_transform(
    page: EmpiricalPageGeometry,
    coordinate: RawTextCoordinate,
) -> tuple[float, float, float, float, float, float]:
    """Place an HN-A/C8 image using its declared source-unit extents (`placement.rs:138-146`)."""
    if coordinate.width <= 0 or coordinate.height <= 0:
        raise invalid("declared source dimensions must be positive")
    w_pt = float(coordinate.width) * EMPIRICAL_COORDINATE_POINTS_PER_UNIT
    h_pt = float(coordinate.height) * EMPIRICAL_COORDINATE_POINTS_PER_UNIT
    return _image_transform(page, coordinate.x, coordinate.y, w_pt, h_pt)


class C8GlyphClass(Enum):
    """Glyph placement classes measured with original C8 font controls (`placement.rs:190-193`)."""

    CJK = auto()
    LATIN = auto()


@dataclass(frozen=True, slots=True)
class EmpiricalC8HorizontalDecoration:
    """Placement of a forward horizontal `8010` decoration (`placement.rs:454-459`)."""

    first_glyph: tuple[float, float, float, float, float, float]
    clip: tuple[float, float, float, float]
    glyph_count: int


_STYLE_STEPS: dict[int, tuple[int, int]] = {
    2: (28, 9),
    3: (31, 9),
    4: (35, 8),
    5: (42, 6),
    6: (48, 5),
    7: (56, 3),
    8: (63, 1),
    9: (72, -1),
    10: (84, -4),
}

_UPPER_FACTORS: tuple[int, ...] = (
    8, 8, 8, 8, 10, 8, 8, 8, 17, 17, 8, 10, 5, 8, 8, 9, 8, 8, 11, 8, 6, 6, 1, 7, 7, 9,
)
_LOWER_FACTORS: tuple[int, ...] = (
    15, 13, 15, 13, 15, 17, 13, 13, 20, 20, 13, 20, 4, 14, 14, 13, 13, 18, 17, 18, 14, 12, 7,
    13, 13, 13,
)

_EXACT_STYLE_FLAGS: frozenset[int] = frozenset(
    {0x04E7, 0x14E7, 0x0484, 0x1484, 0x9C84, 0x04C6, 0x14C6, 0x14A5, 0xA4A5}
)
_SMALL_STYLES: frozenset[int] = frozenset({0x1000, 0x1001, 0x1020, 0x1021, 0x1022, 0x1041})
_LARGE_STYLES: frozenset[int] = frozenset({0xE58C, 0x114A, 0x154A, 0xB94C})
_MODE0_STYLES: frozenset[int] = frozenset(
    {0, 0x0484, 0x0884, 0x1084, 0x9C84, 0x0CA4, 0x10A4, 0x10A5, 0x04E7, 0x0CE7}
)
_SEGMENT_STYLES: frozenset[int] = frozenset(
    {0xA380, 0xA381, 0xA382, 0xA383, 0xA385, 0xA387, 0xA38B, 0xA38D}
)


def _round_half_away_pos(value: float) -> int:
    """Match Rust `f64::round() as u32` for positive finite values."""
    floored = math.floor(value)
    return floored + 1 if value - floored >= 0.5 else floored


def _c8_style_metrics(style: int) -> tuple[float, float, float]:
    if (style & 0xFC00) != 0x1000:
        raise invalid("unverified C8 glyph style flags")
    w_pair = _STYLE_STEPS.get((style >> 5) & 31)
    h_pair = _STYLE_STEPS.get(style & 31)
    if w_pair is None or h_pair is None:
        raise invalid("unverified C8 glyph size field")
    return (
        float(w_pair[0]) * 75.0 / 301.0,
        float(h_pair[0]) * 75.0 / 301.0,
        float(h_pair[1]),
    )


def native_glyph_transform(
    page: EmpiricalPageGeometry,
    source_origin: tuple[int, int],
    position: tuple[int, int],
    style: int,
    glyph_class: C8GlyphClass,
    axes: tuple[int | None, int | None],
) -> list[float]:
    """Evaluate empirical C8/HN-B mode-2 text matrix (`placement.rs:213-288`)."""
    left, _, _, top = page.media_box()
    ax_w, ax_h = axes
    if ax_w is not None or ax_h is not None:
        if ax_w == 1 and ax_h == 1 and glyph_class is C8GlyphClass.CJK:
            raw_w, raw_h, latin_offset = 1.0, 1.0, 0.0
        elif ax_w == 4 and ax_h == 4:
            raw_w, raw_h, latin_offset = 4.0, 4.0, 15.0
        elif ax_w == 22 and ax_h == 22:
            raw_w, raw_h, latin_offset = 22.0, 22.0, 11.0
        elif ax_w == 34 and ax_h == 34:
            raw_w, raw_h, latin_offset = 34.0, 34.0, 8.0
        elif ax_w == 36 and ax_h == 36:
            raw_w, raw_h, latin_offset = 36.0, 36.0, 8.0
        elif ax_w == 38 and ax_h == 38:
            raw_w, raw_h, latin_offset = 38.0, 38.0, 7.0
        elif ax_w == 40 and ax_h == 40:
            raw_w, raw_h, latin_offset = 40.0, 40.0, 7.0
        elif ax_w in (28, 43) and ax_h in (28, 43):
            raw_w = float(ax_w)
            raw_h = float(ax_h)
            latin_offset = 9.0 if ax_h == 28 else 6.0
        else:
            raise invalid("unverified native explicit glyph axes")
        width = raw_w * 75.0 / 301.0
        height = raw_h * 75.0 / 301.0
    elif style in _SMALL_STYLES:
        wf = (style >> 5) & 31
        raw_w = 21.0 if wf == 0 else (24.0 if wf == 1 else 28.0)
        hf = style & 31
        if hf == 0:
            raw_h, latin_offset = 21.0, 11.0
        elif hf == 1:
            raw_h, latin_offset = 24.0, 10.0
        else:
            raw_h, latin_offset = 28.0, 9.0
        width = raw_w * 75.0 / 301.0
        height = raw_h * 75.0 / 301.0
    elif style == 0x096B and glyph_class is C8GlyphClass.CJK:
        width = 95.0 * 75.0 / 301.0
        height = 95.0 * 75.0 / 301.0
        latin_offset = 0.0
    elif style in _LARGE_STYLES and glyph_class is C8GlyphClass.CJK:
        raw_w = 109.0 if style == 0xE58C else 84.0
        raw_h = 109.0 if style in (0xE58C, 0xB94C) else 84.0
        width = raw_w * 75.0 / 301.0
        height = raw_h * 75.0 / 301.0
        latin_offset = 0.0
    else:
        if (style & 0xFC00) not in (0x0800, 0x0C00, 0x1000) and style not in _EXACT_STYLE_FLAGS:
            raise invalid("unverified C8 glyph style flags")
        width, height, latin_offset = _c8_style_metrics((style & 0x03FF) | 0x1000)

    unit = EMPIRICAL_COORDINATE_POINTS_PER_UNIT
    x = left + (float(position[0]) - float(source_origin[0]) + 20.0) * unit
    y = top - (float(position[1]) - float(source_origin[1]) - 15.0) * unit - height
    if glyph_class is C8GlyphClass.LATIN:
        x += width / 8.0
        y -= latin_offset * unit
    return [width, 0.0, 0.0, height, x, y]


def native_digit_transform(
    page: EmpiricalPageGeometry,
    source_origin: tuple[int, int],
    position: tuple[int, int],
    style: int,
    axes: tuple[int | None, int | None],
) -> list[float]:
    """Mode-2 A0 digit transform sharing the CJK horizontal origin (`placement.rs:293-314`)."""
    transform = native_glyph_transform(
        page, source_origin, position, style, C8GlyphClass.LATIN, axes
    )
    left, _, _, top = page.media_box()
    unit = EMPIRICAL_COORDINATE_POINTS_PER_UNIT
    transform[4] = left + (float(position[0]) - float(source_origin[0]) + 20.0) * unit
    transform[5] = top - (float(position[1]) - float(source_origin[1])) * unit - transform[3]
    return transform


def native_letter_transform(
    page: EmpiricalPageGeometry,
    source_origin: tuple[int, int],
    position: tuple[int, int],
    style: int,
    axes: tuple[int | None, int | None],
    code: int,
) -> list[float]:
    """Mode-2 A0 Latin alphabet transform with measured integer origins (`placement.rs:319-362`)."""
    if 0xA0C1 <= code <= 0xA0DA:
        factor = _UPPER_FACTORS[code - 0xA0C1]
    elif 0xA0E1 <= code <= 0xA0FA:
        factor = _LOWER_FACTORS[code - 0xA0E1]
    else:
        raise invalid("unverified native alphabet code")
    transform = native_glyph_transform(
        page, source_origin, position, style, C8GlyphClass.LATIN, axes
    )
    width = _round_half_away_pos(transform[0] * 301.0 / 75.0)
    height = _round_half_away_pos(transform[3] * 301.0 / 75.0)
    x_offset = 20 + (width * factor * 5 + 64) // 128
    y_offset = (height * 30 + 64) // 128
    left, _, _, top = page.media_box()
    unit = EMPIRICAL_COORDINATE_POINTS_PER_UNIT
    transform[4] = left + (float(position[0]) - float(source_origin[0]) + float(x_offset)) * unit
    transform[5] = (
        top - (float(position[1]) - float(source_origin[1]) - float(y_offset)) * unit - transform[3]
    )
    return transform


def mode_zero_glyph_transform(
    page: EmpiricalPageGeometry,
    source_origin: tuple[int, int],
    position: tuple[int, int],
    style: int,
    glyph_class: C8GlyphClass,
    axes: tuple[int | None, int | None],
) -> list[float]:
    """HN-B mode-0 CJK and Latin placement (`placement.rs:367-415`)."""
    if axes == (None, None) and style in (0, 0x1000):
        left, _, _, top = page.media_box()
        unit = EMPIRICAL_COORDINATE_POINTS_PER_UNIT
        em = 21.0 * 75.0 / 301.0
        baseline = 10.0 if glyph_class is C8GlyphClass.LATIN else 0.0
        return [
            em,
            0.0,
            0.0,
            em,
            left + (float(position[0]) - float(source_origin[0]) + 20.0) * unit,
            top - (float(position[1]) - float(source_origin[1]) + baseline) * unit - em,
        ]
    if style not in _MODE0_STYLES and not (glyph_class is C8GlyphClass.CJK and style == 0x154A):
        raise invalid("unverified HN-B mode-0 glyph style")
    transform = native_glyph_transform(
        page, source_origin, position, style, C8GlyphClass.CJK, axes
    )
    baseline = 10.0 if glyph_class is C8GlyphClass.LATIN else 0.0
    transform[5] -= (15.0 + baseline) * EMPIRICAL_COORDINATE_POINTS_PER_UNIT
    return transform


def mode_zero_digit_transform(
    page: EmpiricalPageGeometry,
    source_origin: tuple[int, int],
    position: tuple[int, int],
    style: int,
    axes: tuple[int | None, int | None],
) -> list[float]:
    """HN-B mode-0 digit placement (`placement.rs:420-447`)."""
    if axes == (36, 36):
        left_shift, down_shift = 22.0, 18.0
    elif axes == (None, None) and style in (0, 0x1000):
        left_shift, down_shift = 21.0, 15.0
    elif axes == (None, None) and style in (0x0484, 0x0884, 0x1084, 0x9C84, 0x0CA4, 0x10A4):
        left_shift, down_shift = 22.0, 18.0
    elif axes == (None, None) and style == 0x10A5:
        left_shift, down_shift = 22.0, 20.0
    else:
        raise invalid("unverified HN-B mode-0 digit geometry")
    transform = mode_zero_glyph_transform(
        page, source_origin, position, style, C8GlyphClass.CJK, axes
    )
    transform[4] -= left_shift * EMPIRICAL_COORDINATE_POINTS_PER_UNIT
    transform[5] -= down_shift * EMPIRICAL_COORDINATE_POINTS_PER_UNIT
    return transform


def empirical_c8_horizontal_decoration(
    page: EmpiricalPageGeometry,
    source_origin: tuple[int, int],
    points: tuple[tuple[int, int], tuple[int, int]],
    style: int,
    axes: tuple[int | None, int | None],
) -> EmpiricalC8HorizontalDecoration:
    """Placement for forward horizontal `8010` decorations (`placement.rs:472-510`)."""
    left, bottom, _, top = page.media_box()
    ax_w, ax_h = axes
    if ax_w is None and ax_h is None and 2 <= ((style >> 5) & 31) <= 8 and 2 <= (style & 31) <= 8:
        width, height, _ = _c8_style_metrics(style)
    elif ax_w in (34, 40) and ax_w == ax_h:
        em = float(ax_w) * 75.0 / 301.0
        width, height = em, em
    else:
        raise invalid("unverified C8 decoration dimensions")
    (x1, y1), (x2, y2) = points
    if x2 <= x1 or y1 != y2:
        raise invalid("unverified C8 decoration direction or empty span")
    unit = EMPIRICAL_COORDINATE_POINTS_PER_UNIT
    x = left + (float(x1) - float(source_origin[0])) * unit
    y = top - (float(y1) - float(source_origin[1])) * unit - height / 2.0
    span = float(x2 - x1) * unit
    glyph_count = math.ceil(span / width)
    return EmpiricalC8HorizontalDecoration(
        first_glyph=(width, 0.0, 0.0, height, x, y),
        clip=(x, bottom, span, page.size.height_points),
        glyph_count=glyph_count,
    )


def empirical_c8_segment(
    page: EmpiricalPageGeometry,
    source_origin: tuple[int, int],
    points: tuple[tuple[int, int], tuple[int, int]],
    style: int,
) -> tuple[tuple[float, float], tuple[float, float]]:
    """Endpoints for native `8006`/`8007`/`8008` segments (`placement.rs:524-551`)."""
    left, _, _, top = page.media_box()
    if style not in _SEGMENT_STYLES:
        raise invalid("unverified C8 segment style")
    (x1, y1), (x2, y2) = points
    if style in (0xA387, 0xA38D) and any((w & 0xC000) != 0 for w in (x1, y1, x2, y2)):
        raise invalid("unverified C8 segment coordinate flags")
    if style == 0xA385 and (x1 & 0xC000) == 0xC000:
        x1 &= 0x3FFF
    unit = EMPIRICAL_COORDINATE_POINTS_PER_UNIT
    ox, oy = float(source_origin[0]), float(source_origin[1])
    return (
        (left + (float(x1) - ox + 20.0) * unit, top - (float(y1) - oy + 20.0) * unit),
        (left + (float(x2) - ox + 20.0) * unit, top - (float(y2) - oy + 20.0) * unit),
    )


__all__ = [
    "EMPIRICAL_COORDINATE_POINTS_PER_UNIT",
    "EMPIRICAL_PLACEMENT_TOLERANCE_POINTS",
    "C8GlyphClass",
    "EmpiricalC8HorizontalDecoration",
    "EmpiricalPageGeometry",
    "empirical_c8_horizontal_decoration",
    "empirical_c8_segment",
    "empirical_image_transform",
    "empirical_page_from_pixels",
    "mode_zero_digit_transform",
    "mode_zero_glyph_transform",
    "mode_zero_page_geometry",
    "native_digit_transform",
    "native_glyph_transform",
    "native_letter_transform",
    "source_image_transform",
    "source_page_geometry",
]
