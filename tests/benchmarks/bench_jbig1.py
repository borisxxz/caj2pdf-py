"""Benchmark: decode the largest catalogued image and report time and memory.

Run with:  uv run python tests/benchmarks/bench_jbig1.py
"""

from __future__ import annotations

import sys
import time
import tracemalloc
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "acceptance"))

import oracle as catalogue  # noqa: E402

from caj2pdf_py.core.jbig1 import decode_type0, dib_hashes  # noqa: E402


def main() -> None:
    items = catalogue.all_images()
    if not items:
        raise SystemExit("set CAJ2PDF_RUST_REPO and CAJ2PDF_SAMPLES_DIR first")
    path, image, label = max(items, key=lambda item: item[1]["width"] * item[1]["height"])
    payload = catalogue.payload(path, image)
    print(f"image {image['width']}x{image['height']}, {len(payload)} payload bytes")

    started = time.perf_counter()
    result = decode_type0(payload)
    compile_and_first = time.perf_counter() - started
    print(f"first call (includes numba compilation): {compile_and_first:.2f} s")

    tracemalloc.start()
    started = time.perf_counter()
    for _ in range(3):
        result = decode_type0(payload)
    warm = (time.perf_counter() - started) / 3
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    raw, visible = dib_hashes(result)
    print(f"warm decode: {warm:.2f} s per image; traced peak memory: {peak / 2**20:.1f} MiB")
    print(
        f"hashes match catalogue: raw {raw == image['raw_stride_sha256']}, "
        f"visible {visible == image['visible_bits_sha256']}"
    )


if __name__ == "__main__":
    main()
