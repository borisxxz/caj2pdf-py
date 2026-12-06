"""Bounded URI link annotations with self-contained Form XObject appearances.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/pdf/document/links.rs` (MIT licence).
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

from ..error import invalid, limit
from .types import ObjectId
from .writer import PdfWriter

MAX_LINKS = 8192
MAX_URI_BYTES = 4096
_GAP = 1.5
_WEIGHT = 0.5
_STEPS: tuple[float, ...] = (6.75, 2.25, 2.25, 2.25, 2.25, 2.25)
_MAX_PAGE_POINTS = 14_400.0
# Rust `size_of::<ObjectId>()` is 4 bytes.
_SIZE_OF_OBJECT_ID = 4


@dataclass(frozen=True, slots=True)
class LinkAnnotation:
    """One bottom-left PDF link rectangle, underline RGB color, and ASCII URI."""

    rect: tuple[float, float, float, float]
    rgb: tuple[int, int, int]
    uri: str

    def validate(self) -> None:
        left, bottom, right, top = self.rect
        bound = 2.0 * _MAX_PAGE_POINTS
        if (
            any(not math.isfinite(v) or abs(v) > bound for v in self.rect)
            or left >= right
            or bottom >= top
            or right - left > bound
        ):
            raise invalid("PDF link rectangle is invalid")
        if not self.uri or len(self.uri) > MAX_URI_BYTES or not self.uri.isascii():
            raise invalid("PDF link URI is invalid")
        if any(ord(ch) <= 0x20 or ord(ch) == 127 for ch in self.uri):
            raise invalid("PDF link URI is invalid")


def write_link_annotations(
    writer: PdfWriter,
    links: Sequence[LinkAnnotation],
) -> ObjectId | None:
    """Emit appearance streams, `/Link` annotations, and their `/Annots` array."""
    count = len(links)
    if count == 0:
        return None
    if count > MAX_LINKS:
        raise limit("PDF page links", MAX_LINKS, MAX_LINKS + 1)
    for link in links:
        link.validate()
    writer.limits.check_allocation(count * _SIZE_OF_OBJECT_ID)
    writer.prepare_objects(3 * count + 1)

    ids: list[ObjectId] = []
    for link in links:
        left, bottom, right, top = link.rect
        # Match Rust `f64::round()` (half away from zero) for positive `right - left`.
        scaled = (right - left) * 1_000_000.0
        floored = math.floor(scaled)
        width = (floored + 1 if scaled - floored >= 0.5 else floored) / 1_000_000.0
        height = top - bottom + _GAP
        appearance = writer.reserve_object()
        length_id = writer.reserve_object()
        annotation = writer.reserve_object()
        form_dict = (
            f"/Type /XObject /Subtype /Form /FormType 1 "
            f"/BBox [0 0 {width:.6f} {height:.6f}] /Resources << >>"
        ).encode("ascii")
        writer.begin_stream(appearance, length_id, form_dict)
        r, g, b = link.rgb
        writer.write_stream_bytes(
            f"q {r / 255.0:.6f} {g / 255.0:.6f} {b / 255.0:.6f} rg\n".encode("ascii")
        )
        # Explicit filled dashes avoid viewer hairline/dash-array differences.
        x = 0.0
        step = 0
        while x < width:
            end = min(x + _STEPS[step % len(_STEPS)], width)
            if step % 2 == 0:
                writer.write_stream_bytes(
                    f"{x:.6f} 0 {end - x:.6f} {_WEIGHT} re f\n".encode("ascii")
                )
            x = end
            step += 1
        writer.write_stream_bytes(b"Q\n")
        writer.end_stream()

        uri_hex = link.uri.encode("ascii").hex().upper()
        annot_head = (
            f"<< /Type /Annot /Subtype /Link "
            f"/Rect [{left:.6f} {bottom - _GAP:.6f} {right:.6f} {top:.6f}] "
            f"/Border [0 0 0] /AP << /N {appearance.number} 0 R >> "
            f"/A << /S /URI /URI <"
        ).encode("ascii")
        writer.begin_object(annotation)
        writer.write_bytes(annot_head)
        for pos in range(0, len(uri_hex), 256):
            writer.write_bytes(uri_hex[pos : pos + 256].encode("ascii"))
        writer.write_bytes(b"> >> >>")
        writer.end_object()
        ids.append(annotation)

    array_id = writer.reserve_object()
    writer.begin_object(array_id)
    writer.write_bytes(b"[")
    for obj_id in ids:
        writer.write_bytes(f" {obj_id.number} 0 R".encode("ascii"))
    writer.write_bytes(b" ]")
    writer.end_object()
    return array_id


__all__ = ["MAX_LINKS", "MAX_URI_BYTES", "LinkAnnotation", "write_link_annotations"]
