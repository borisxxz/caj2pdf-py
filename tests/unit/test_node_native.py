"""Offline Node/WASM integration using only generated document and font data."""

import json
import shutil
import struct
import subprocess
from pathlib import Path

import pypdf
import pypdfium2 as pdfium
import pytest
from _font_fixture import drawing_font
from test_caj_convert import _build_caj
from test_hnc8_jpeg import base_jpeg
from test_hnc8_native_page import _labelled_font, _mixed_page
from test_hnc8_placement_compose import _build_hna_container, _build_hnb_container, _raw_tagged_text

ROOT = Path(__file__).resolve().parents[2]
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(
    NODE is None or not (ROOT / "wasm/pkg/caj2pdf_wasm.wasm").is_file(),
    reason="requires Node.js 22+ and a local wasm/pkg build",
)


def _convert(source: Path, target: Path, *options: str, pipe: bool = False):
    assert NODE is not None
    return subprocess.run(
        [
            NODE, ROOT / "node/example.mjs", "convert",
            "-" if pipe else source.name, target.name, *options,
        ],
        cwd=source.parent,
        input=source.read_bytes() if pipe else None,
        capture_output=True,
        timeout=30,
    )


def test_node_mixed_hnb_protects_text_files_and_fonts(tmp_path: Path) -> None:
    source, target = tmp_path / "mixed.hn", tmp_path / "out.pdf"
    font = tmp_path / "local font.ttf"
    original = _mixed_page("hn", bilingual=False)
    source.write_bytes(original)
    args = ["--font-cjk", font.name, "--font-latin", font.name]

    for pipe in (False, True):
        missing = _convert(source, target, pipe=pipe)
        assert missing.returncode == 1 and not missing.stdout
        assert b"--font-cjk" in missing.stderr and b"--font-latin" in missing.stderr
        assert not target.exists()
    font.write_bytes(b"invalid")
    assert _convert(source, target, *args).returncode == 1 and not target.exists()
    font.write_bytes(drawing_font())
    for path in (font, source):
        assert _convert(source, path, *args).returncode == 1
    assert source.read_bytes() == original and font.read_bytes() == drawing_font()
    assert set(tmp_path.iterdir()) == {source, font}

    completed = _convert(source, target, *args, "--no-bookmarks", pipe=True)
    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout)["pagesConverted"] == 1
    page = pypdf.PdfReader(target, strict=True).pages[0]
    assert "".join(page.extract_text().split()) == "AA"
    assert b"/Im0 Do" in page.get_contents().get_data()
    assert set(tmp_path.iterdir()) == {source, font, target}


@pytest.mark.parametrize("kind", ["hn", "c8"])
def test_node_mixed_page_preserves_both_font_roles_and_jpeg(tmp_path: Path, kind: str) -> None:
    source, target = tmp_path / f"mixed.{kind}", tmp_path / "out.pdf"
    source.write_bytes(_mixed_page(kind))
    cjk, latin = tmp_path / "中.ttf", tmp_path / "Latin A.ttf"
    # Each font is deliberately missing the other role's required glyph.
    cjk.write_bytes(_labelled_font([0x42, 0x4E2D]))
    latin.write_bytes(_labelled_font([0x41, 0x4E2E]))
    original = {p: p.read_bytes() for p in (source, cjk, latin)}
    missing = _convert(source, target)
    assert missing.returncode == 1 and b"--font-cjk" in missing.stderr
    assert not target.exists()
    args = ["--font-cjk", cjk.name, "--font-latin", latin.name]
    completed = _convert(source, target, *args)
    assert completed.returncode == 0, completed.stderr
    report = json.loads(completed.stdout)
    assert report["format"] == kind and report["substitutedGlyphs"] == "0"
    reader = pypdf.PdfReader(target, strict=True)
    with pdfium.PdfDocument(target) as doc:
        assert len(doc) == len(reader.pages) == report["pagesConverted"] == 1
        assert "".join(reader.pages[0].extract_text().split()) == "A中"
        page = doc[0]
        assert "".join(page.get_textpage().get_text_bounded().split()) == "A中"
        (image,) = page.get_objects(filter=[pdfium.raw.FPDF_PAGEOBJ_IMAGE])
        assert image.get_px_size() == (9, 7)
        assert bytes(image.get_data()) == base_jpeg(1)

    original[target] = target.read_bytes()
    assert _convert(source, target, *args, pipe=True).returncode == 1
    assert {p: p.read_bytes() for p in tmp_path.iterdir()} == original


def test_node_unknown_mode_allows_only_image_only_hnb(tmp_path: Path) -> None:
    source, target = tmp_path / "unknown.hn", tmp_path / "out.pdf"
    pages = [[(2, base_jpeg(1))]] * 2
    source.write_bytes(_build_hnb_container(pages, mode=1))
    images = tmp_path / "images.pdf"
    result = _convert(source, images)
    assert result.returncode == 0, result.stderr
    assert len(pypdf.PdfReader(images, strict=True).pages) == 2

    text = struct.pack("<8H", 0x8001, 60, 0x8002, 0x1084, 30, 0xD6D0, 0x8004, 39)
    source.write_bytes(_build_hnb_container(pages, mode=1, texts=[b"", text]))
    font = tmp_path / "font.ttf"
    font.write_bytes(drawing_font())
    for args in ([], ["--font-cjk", font.name, "--font-latin", font.name]):
        result = _convert(source, target, *args)
        assert result.returncode == 1 and not result.stdout
        assert "文字模式" in result.stderr.decode()
        assert set(tmp_path.iterdir()) == {source, font, images}


def test_node_unsupported_mode_zero_mixed_page_leaves_no_pdf(tmp_path: Path) -> None:
    source, target = tmp_path / "mixed.hn", tmp_path / "out.pdf"
    source.write_bytes(_mixed_page("hn", mode=0))
    font = tmp_path / "font.ttf"
    font.write_bytes(drawing_font())
    result = _convert(source, target, "--font-cjk", font.name, "--font-latin", font.name)
    assert result.returncode == 1 and not result.stdout
    assert "HN-B 模式 0" in result.stderr.decode()
    assert set(tmp_path.iterdir()) == {source, font}


@pytest.mark.parametrize("kind", ["caj", "hn"])
def test_node_bookmark_levels_and_destinations(tmp_path: Path, kind: str) -> None:
    outline = [
        ("第一章", 1, 1), ("第一节", 2, 2), ("细目 A", 3, 3), ("第二节", 4, 2), ("附录", 5, 1),
    ]
    source = tmp_path / f"outline.{kind}"
    if kind == "caj":
        rows = [
            (i, f"{i} 0 obj\n<< /Type /Page /Parent 8 0 R /Resources << >> >>\nendobj\n".encode())
            for i in range(3, 8)
        ]
        source.write_bytes(_build_caj(rows, bookmarks=outline))
    else:
        page = (_raw_tagged_text([(0, 0, 742, 1484)]), [(2, base_jpeg(1))])
        source.write_bytes(_build_hna_container([page] * len(outline), bookmarks=outline))
    for target, args, expected in (
        (tmp_path / "with.pdf", [], outline),
        (tmp_path / "without.pdf", ["--no-bookmarks"], []),
    ):
        result = _convert(source, target, *args)
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["bookmarksWritten"] == len(expected)
        with pdfium.PdfDocument(target) as doc:
            assert len(doc) == len(outline)
            assert [
                (e.get_title(), e.get_dest().get_index() + 1, e.level + 1) for e in doc.get_toc()
            ] == expected
