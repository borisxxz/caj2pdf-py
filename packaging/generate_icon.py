"""Generate a clean multi-resolution `caj2pdf.ico` icon using Python stdlib only."""

from __future__ import annotations

import math
import struct
import zlib
from pathlib import Path


def _png_bytes(width: int, height: int, rgba: bytes) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    stride = width * 4
    raw = b"".join(b"\x00" + rgba[y * stride : (y + 1) * stride] for y in range(height))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw, 9))
        + chunk(b"IEND", b"")
    )


def _rounded_rect_alpha(x: float, y: float, w: float, h: float, r: float) -> float:
    dx = max(abs(x - w * 0.5) - (w * 0.5 - r), 0.0)
    dy = max(abs(y - h * 0.5) - (h * 0.5 - r), 0.0)
    dist = math.hypot(dx, dy) - r
    return max(0.0, min(1.0, 0.5 - dist))


def _blend(
    dst: tuple[float, float, float, float], src: tuple[float, float, float, float]
) -> tuple[float, float, float, float]:
    sr, sg, sb, sa = src
    dr, dg, db, da = dst
    out_a = sa + da * (1.0 - sa)
    if out_a <= 1e-6:
        return (0.0, 0.0, 0.0, 0.0)
    return (
        (sr * sa + dr * da * (1.0 - sa)) / out_a,
        (sg * sa + dg * da * (1.0 - sa)) / out_a,
        (sb * sa + db * da * (1.0 - sa)) / out_a,
        out_a,
    )


def _render_icon(size: int) -> bytes:
    buf = bytearray(size * size * 4)
    s = float(size)
    margin = s * 0.06
    bg_w = s - 2 * margin
    radius = s * 0.20

    # Document sheet coordinates inside the blue rounded square.
    doc_l, doc_r = s * 0.24, s * 0.76
    doc_t, doc_b = s * 0.18, s * 0.82
    fold = s * 0.16

    for py in range(size):
        cy = py + 0.5
        t_grad = max(0.0, min(1.0, (cy - margin) / max(bg_w, 1.0)))
        # Deep crisp slate-blue gradient (#2563EB -> #1E3A8A).
        bg_r = 37.0 + (30.0 - 37.0) * t_grad
        bg_g = 99.0 + (58.0 - 99.0) * t_grad
        bg_b = 235.0 + (138.0 - 235.0) * t_grad
        for px in range(size):
            cx = px + 0.5
            a_bg = _rounded_rect_alpha(cx - margin, cy - margin, bg_w, bg_w, radius)
            color: tuple[float, float, float, float] = (bg_r, bg_g, bg_b, a_bg)

            if a_bg > 0.0:
                # White folded document polygon.
                in_box = doc_l <= cx <= doc_r and doc_t <= cy <= doc_b
                cut_line = (cx - (doc_r - fold)) + (doc_t - cy)
                if in_box and cut_line <= 0.5:
                    a_doc = max(0.0, min(1.0, 0.5 - cut_line))
                    color = _blend(color, (248.0, 250.0, 252.0, a_doc))
                    # Folded corner triangle highlight.
                    if cx >= doc_r - fold and cy <= doc_t + fold and cut_line <= 0.0:
                        color = _blend(color, (191.0, 219.0, 254.0, 0.92))
                    # Crimson/amber accent ribbon near bottom (representing PDF output).
                    band_t, band_b = s * 0.60, s * 0.72
                    if doc_l + s * 0.06 <= cx <= doc_r - s * 0.06 and band_t <= cy <= band_b:
                        color = _blend(color, (220.0, 38.0, 38.0, 1.0))
                    # Stylized text lines above the ribbon.
                    line_l = doc_l + s * 0.07
                    line_h = max(1.0, s * 0.036)
                    for row_idx, frac_r in enumerate((0.53, 0.68, 0.62)):
                        ly = s * (0.33 + row_idx * 0.085)
                        if line_l <= cx <= s * frac_r and ly <= cy <= ly + line_h:
                            color = _blend(color, (30.0, 64.0, 175.0, 0.85))

            off = (py * size + px) * 4
            buf[off] = max(0, min(255, int(round(color[0]))))
            buf[off + 1] = max(0, min(255, int(round(color[1]))))
            buf[off + 2] = max(0, min(255, int(round(color[2]))))
            buf[off + 3] = max(0, min(255, int(round(color[3]))))
    return _png_bytes(size, size, bytes(buf))


def write_ico(target: Path, sizes: tuple[int, ...] = (16, 32, 48, 256)) -> None:
    """Write a PNG-compressed Windows `.ico` file containing `sizes`."""
    images = [_render_icon(sz) for sz in sizes]
    header = struct.pack("<HHH", 0, 1, len(images))
    entries = bytearray()
    offset = 6 + 16 * len(images)
    for sz, png in zip(sizes, images, strict=True):
        dim = 0 if sz >= 256 else sz
        entries.extend(struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(png), offset))
        offset += len(png)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(header + bytes(entries) + b"".join(images))


if __name__ == "__main__":
    out = Path(__file__).resolve().parent / "caj2pdf.ico"
    write_ico(out)
    print(f"wrote {out} ({out.stat().st_size} bytes)")
