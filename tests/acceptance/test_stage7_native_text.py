"""Stage 7 acceptance tests: real C8 & HN-B native text pages and URI links.

All 8 C8/HN-B matrix samples (6 native text + 2 image-only) are located strictly
by SHA-256 via `conformance.py`. Skips gracefully if local CAJViewer fonts are
not installed (zero fonts are bundled with `caj2pdf-py`).
"""

from __future__ import annotations

import io
from pathlib import Path

import pypdf
import pypdfium2 as pdfium
import pytest
from conformance import MatrixSample, load_matrix, locate

from caj2pdf_py.batch.engine import default_converter
from caj2pdf_py.batch.models import Job, detect_default_font_dir
from caj2pdf_py.cli import EXIT_SUCCESS, parse, run
from caj2pdf_py.core.convert import ConvertOptions, convert, native_font_mode
from caj2pdf_py.core.iosrc import NEVER_CANCEL, BytesSource, FileSource
from caj2pdf_py.core.limits import Limits
from caj2pdf_py.core.pdf import FontEmbedding, PdfIndex, PdfRange
from caj2pdf_py.fonts import open_fonts_from_dir

Corpus = tuple[list[MatrixSample], dict[str, Path]]

# (label, sha256_prefix, mode, pages, text_glyphs, links_per_page, (t0, jpeg, t3), text_needle)
_NATIVE_SAMPLES: tuple[
    tuple[str, str, int, int, int, list[int], tuple[int, int, int], str], ...
] = (
    ("issue-100", "3f3b9b57d692", 2, 4, 5969, [0, 0, 0, 0], (0, 0, 0), "财经问题"),
    ("issue-63", "63870d12f206", 0, 4, 7929, [0, 0, 0, 0], (0, 0, 0), "任务型教学法"),
    ("issue-65", "e1b17805a87f", 2, 6, 8084, [0, 0, 0, 0, 0, 0], (0, 2, 0), "伽利略"),
    ("issue-66", "90e7b47716c3", 2, 6, 6638, [13, 1, 1, 1, 0, 7], (2, 0, 1), "IDL"),
    ("issue-90-21", "1b9aa912e0bc", 2, 4, 6579, [0, 0, 0, 0], (7, 1, 0), "双频带通滤波器"),
    ("issue-90-24", "03770ea1cdeb", 2, 5, 7721, [0, 0, 0, 0, 0], (9, 2, 0), "三频滤波器"),
)

_IMAGE_C8_SAMPLES: tuple[tuple[str, str], ...] = (
    ("issue-33", "35951c377579"),
    ("issue-58", "8974d024e0cb"),
)


def _find_by_prefix(located: dict[str, Path], prefix: str) -> Path:
    for sha, path in located.items():
        if sha.startswith(prefix):
            return path
    pytest.skip(f"sample {prefix} is not available locally")


@pytest.fixture(scope="module")
def corpus() -> Corpus:
    samples = load_matrix()
    if samples is None:
        pytest.skip("caj2pdf-rust clone is unavailable")
    located = locate(samples)
    if not located:
        pytest.skip("local sample corpus is unavailable")
    return samples, located


@pytest.fixture(scope="module")
def font_dir() -> Path:
    found = detect_default_font_dir()
    if not found:
        pytest.skip("external CAJViewer fonts are not installed locally")
    return Path(found)


@pytest.mark.full
@pytest.mark.parametrize(
    ("label", "prefix", "exp_mode", "exp_pages", "exp_glyphs", "exp_links", "exp_imgs", "needle"),
    _NATIVE_SAMPLES,
)
def test_native_text_samples_convert_with_exact_glyphs_and_links(
    corpus: Corpus,
    font_dir: Path,
    label: str,
    prefix: str,
    exp_mode: int,
    exp_pages: int,
    exp_glyphs: int,
    exp_links: list[int],
    exp_imgs: tuple[int, int, int],
    needle: str,
) -> None:
    _, located = corpus
    sample_path = _find_by_prefix(located, prefix)
    limits = Limits()
    with FileSource(sample_path) as src:
        mode = native_font_mode(src, limits)
        assert mode == exp_mode, label
        with open_fonts_from_dir(font_dir, mode, limits, embedding=FontEmbedding.SUBSET) as of:
            out = io.BytesIO()
            report = convert(src, out, limits, options=ConvertOptions(fonts=of.fonts))

    pdf_bytes = out.getvalue()
    assert report.pages_converted == exp_pages
    assert report.substituted_glyphs == 0
    assert report.outline.unverified is True
    assert (report.images.type0, report.images.jpeg, report.images.type3) == exp_imgs

    idx = PdfIndex.open(BytesSource(pdf_bytes), PdfRange(0, len(pdf_bytes)), limits, NEVER_CANCEL)
    assert not idx.repair_objects

    reader = pypdf.PdfReader(io.BytesIO(pdf_bytes))
    assert len(reader.pages) == exp_pages
    link_counts = [len(p["/Annots"].get_object()) if "/Annots" in p else 0 for p in reader.pages]
    assert link_counts == exp_links

    tj_count = sum(
        p.get_contents().get_data().count(b"> Tj ET\n") for p in reader.pages  # type: ignore[union-attr]
    )
    deco_count = sum(
        p.get_contents().get_data().count(b"/Artifact BMC\n") for p in reader.pages  # type: ignore[union-attr]
    )
    assert tj_count - deco_count == exp_glyphs

    if label == "issue-66":
        assert reader.metadata is not None
        assert reader.metadata.get("/CNKI_DOI") == "CNKI:SUN:FZDZ.0.2001-04-007"
        assert reader.metadata.get("/CNKI_URL") == "http://gongjushu.cnki.net"
        annots_p1 = reader.pages[0]["/Annots"].get_object()
        for ref in annots_p1:
            uri = ref.get_object()["/A"]["/URI"]
            assert uri.startswith(("http://", "https://"))

    doc = pdfium.PdfDocument(pdf_bytes)
    try:
        assert len(doc) == exp_pages
        full_text = "".join(
            "".join(doc[i].get_textpage().get_text_bounded().split()) for i in range(exp_pages)
        )
        assert needle in full_text
    finally:
        doc.close()


@pytest.mark.full
def test_image_c8_samples_stay_byte_identical_with_fonts(
    corpus: Corpus,
    font_dir: Path,
    tmp_path: Path,
) -> None:
    _, located = corpus
    limits = Limits()
    for label, prefix in _IMAGE_C8_SAMPLES:
        sample_path = _find_by_prefix(located, prefix)
        with FileSource(sample_path) as src:
            plain = io.BytesIO()
            convert(src, plain, limits)
            with open_fonts_from_dir(font_dir, 2, limits, embedding=FontEmbedding.SUBSET) as of:
                with_fonts = io.BytesIO()
                convert(src, with_fonts, limits, options=ConvertOptions(fonts=of.fonts))
        assert plain.getvalue() == with_fonts.getvalue(), label

    # H2 regression: CLI `--fonts <CAJViewer dir>` on image-only C8 stays byte-identical.
    img_sample = _find_by_prefix(located, "35951c377579")
    cli_plain = tmp_path / "img_plain.pdf"
    cli_fonts = tmp_path / "img_fonts.pdf"
    assert (
        run(
            parse(["convert", str(img_sample), "-o", str(cli_plain), "--no-bookmarks"]),
            None,
            io.BytesIO(),
            io.BytesIO(),
            NEVER_CANCEL,
        )
        == EXIT_SUCCESS
    )
    assert (
        run(
            parse(
                [
                    "convert",
                    str(img_sample),
                    "-o",
                    str(cli_fonts),
                    "--no-bookmarks",
                    "--fonts",
                    str(font_dir),
                ]
            ),
            None,
            io.BytesIO(),
            io.BytesIO(),
            NEVER_CANCEL,
        )
        == EXIT_SUCCESS
    )
    assert cli_plain.read_bytes() == cli_fonts.read_bytes()


@pytest.mark.full
def test_cli_and_batch_convert_real_native_sample(
    corpus: Corpus,
    font_dir: Path,
    tmp_path: Path,
) -> None:
    _, located = corpus
    sample_path = _find_by_prefix(located, "3f3b9b57d692")  # issue-100 (4p HN-B mode 2)
    out_cli = tmp_path / "cli.pdf"
    stderr = io.BytesIO()
    cmd = parse(
        ["convert", str(sample_path), "-o", str(out_cli), "--fonts", str(font_dir)]
    )
    assert run(cmd, None, io.BytesIO(), stderr, NEVER_CANCEL) == EXIT_SUCCESS
    assert b"C8/HN-B bookmarks are not verified" in stderr.getvalue()
    assert len(pypdf.PdfReader(str(out_cli)).pages) == 4

    out_batch = tmp_path / "batch.pdf"
    job = Job(
        id="s7-1",
        source_path=str(sample_path),
        source_name=sample_path.name,
        source_size=sample_path.stat().st_size,
        format="HN",
        created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z",
    )
    default_converter(
        job, out_batch, Limits(), NEVER_CANCEL, lambda _p: None, font_dir=str(font_dir)
    )
    assert len(pypdf.PdfReader(str(out_batch)).pages) == 4
