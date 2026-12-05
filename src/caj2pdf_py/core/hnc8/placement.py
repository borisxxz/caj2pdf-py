"""Empirical page MediaBox and image CTM geometry for HN/C8 composition.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/hnc8/placement.rs` (MIT licence).
"""

from __future__ import annotations

import math
from dataclasses import dataclass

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


__all__ = [
    "EMPIRICAL_COORDINATE_POINTS_PER_UNIT",
    "EMPIRICAL_PLACEMENT_TOLERANCE_POINTS",
    "EmpiricalPageGeometry",
    "empirical_image_transform",
    "empirical_page_from_pixels",
    "source_image_transform",
    "source_page_geometry",
]
