"""Acceptance: decoded type-0 images must match the hashes of the reference catalogue."""

from __future__ import annotations

import concurrent.futures
import os

import oracle as catalogue
import pytest

from caj2pdf_py.core.jbig1 import decode_type0, decode_type0_reference, dib_hashes

QUICK_IMAGES = 50


def _check(item: tuple) -> tuple[str, bool, bool]:
    path, image, label = item
    result = decode_type0(catalogue.payload(path, image))
    raw, visible = dib_hashes(result)
    ok_raw = raw == image["raw_stride_sha256"]
    ok_visible = visible == image["visible_bits_sha256"]
    return label, ok_raw, ok_visible


def _images():
    items = catalogue.all_images()
    if not items:
        pytest.skip(
            "set CAJ2PDF_RUST_REPO and CAJ2PDF_SAMPLES_DIR "
            "(or local_paths.json) to run acceptance tests"
        )
    return items


def test_catalogue_samples_are_available():
    items = _images()
    oracle = catalogue.load_oracle()
    # 27 documents are catalogued; 21 of them contain type-0 images.
    assert len(catalogue.locate_samples(oracle["samples"])) == 27
    assert len({path for path, _, _ in items}) == 21
    assert len(items) == 1400


def test_smallest_images_match_both_hashes():
    items = sorted(_images(), key=lambda item: item[1]["length"])[:QUICK_IMAGES]
    results = [_check(item) for item in items]
    bad = [label for label, ok_raw, ok_visible in results if not (ok_raw and ok_visible)]
    assert not bad, f"{len(bad)} of {len(items)} images differ: {bad[:5]}"


def test_reference_decoder_matches_the_smallest_images():
    items = sorted(_images(), key=lambda item: item[1]["length"])[:5]
    for path, image, label in items:
        raw, visible = dib_hashes(decode_type0_reference(catalogue.payload(path, image)))
        assert (raw, visible) == (
            image["raw_stride_sha256"],
            image["visible_bits_sha256"],
        ), label


@pytest.mark.full
def test_every_catalogued_image_matches_both_hashes():
    items = _images()
    catalogued = sum(len(sample["images"]) for sample in catalogue.load_oracle()["samples"])
    # The run is only meaningful when every catalogued image was checked.
    assert len(items) == catalogued == 1400
    workers = max(1, min(8, (os.cpu_count() or 2) - 1))
    if workers > 1:
        with concurrent.futures.ProcessPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(_check, items, chunksize=8))
    else:
        results = [_check(item) for item in items]
    bad = [label for label, ok_raw, ok_visible in results if not (ok_raw and ok_visible)]
    assert not bad, f"{len(bad)} of {len(items)} images differ: {bad[:10]}"
