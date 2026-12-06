"""Unit tests for PDF Type0/CIDFont embedding, ContentPageWriter, and URI link annotations."""

from __future__ import annotations

import io

import pypdf
import pytest
from _font_fixture import (
    CffOptions,
    band_font,
    collection_font,
    drawing_font,
    named_font,
    otf_font,
)

from caj2pdf_py.core.error import LimitExceededError, MalformedError
from caj2pdf_py.core.iosrc import NEVER_CANCEL, BytesSource
from caj2pdf_py.core.limits import Limits
from caj2pdf_py.core.pdf import (
    BilevelImageSpec,
    FontEmbedding,
    ImageEncoding,
    ImageSpec,
    LinkAnnotation,
    OpenTypeFont,
    PageSpec,
    PdfDocument,
    PdfIndex,
    PdfRange,
)
from caj2pdf_py.core.pdf.font import CHANGED


def _decompress_first_page_stream(pdf_bytes: bytes) -> bytes:
    reader = pypdf.PdfReader(io.BytesIO(pdf_bytes))
    contents = reader.pages[0].get_contents()
    assert contents is not None
    return bytes(contents.get_data())


def test_truetype_subset_content_page_and_text_extraction() -> None:
    raw = named_font("Caj#Name")
    src = BytesSource(raw)
    font = OpenTypeFont.read(src, 0, Limits())

    out = io.BytesIO()
    doc = PdfDocument(out, Limits())
    handle = doc.add_font(font)
    assert handle.supports("A")
    assert handle.supports("中")
    assert not handle.supports("B")

    bw = doc.begin_bilevel_image(BilevelImageSpec(8, 2, 1))
    bw.write(b"\xff\x00")
    img = bw.finish()

    page = doc.begin_content_page(PageSpec(595.0, 842.0), [handle], [img])
    assert page.image_is_bilevel(0)
    page.glyph(0, "A", (12.0, 0.0, 0.0, 12.0, 72.0, 700.0))
    page.glyph_with_gray(0, "中", (12.0, 0.0, 0.0, 12.0, 84.0, 700.0), 127)
    page.glyph_with_alias_text(0, "A", (12.0, 0.0, 0.0, 12.0, 96.0, 700.0), 0, "X")
    page.glyph_with_replacement_text(
        0, "A", (12.0, 0.0, 0.0, 12.0, 108.0, 700.0), 0, "\ue6c7"
    )
    page.decoration_glyph(
        0, "A", (10.0, 0.0, 0.0, 10.0, 72.0, 680.0), (72.0, 0.0, 50.0, 842.0)
    )
    page.bilevel_overlay(0, (20.0, 0.0, 0.0, -10.0, 72.0, 660.0))
    page.segment((72.0, 650.0), (200.0, 650.0), 0.0)
    page.stroke_polyline(((72.0, 640.0), (80.0, 630.0), (90.0, 645.0)), 0.5, 0)
    page.fill_polygon(((100.0, 640.0), (110.0, 640.0), (105.0, 650.0)))
    links = [
        LinkAnnotation(
            rect=(72.0, 695.0, 140.0, 712.0),
            rgb=(0, 0, 255),
            uri="https://example.com/a?x=1&y=2",
        )
    ]
    assert page.finish_with_links(links) == 0

    # Finishing before embedding font must fail.
    with pytest.raises(MalformedError, match="not embedded"):
        doc.finish()

    doc.embed_font(handle, font)
    summary = doc.finish()
    assert summary.pages_converted == 1
    assert summary.substituted_glyphs == 1

    pdf_bytes = out.getvalue()
    assert b"+Caj#23Name" in pdf_bytes
    assert b"/BilevelOverlay << /Type /ExtGState /BM /Multiply >>" in pdf_bytes
    assert b"/CIDFontType2" in pdf_bytes
    assert b"/CIDToGIDMap" in pdf_bytes

    # Clean re-index with zero pending repairs.
    idx = PdfIndex.open(
        BytesSource(pdf_bytes), PdfRange(0, len(pdf_bytes)), Limits(), NEVER_CANCEL
    )
    assert not idx.repair_objects

    stream = _decompress_first_page_stream(pdf_bytes)
    assert b"/Artifact BMC\n/Span << /ActualText () >> BDC\n" in stream
    assert b"/Span << /ActualText <FEFFE6C7> >> BDC\n" in stream
    assert b"/BilevelOverlay gs\n" in stream
    assert b"q 0 J 0 j 10 M 0.5 w 0.000000 G\n" in stream
    assert b"h f Q\n" in stream

    reader = pypdf.PdfReader(io.BytesIO(pdf_bytes))
    p0 = reader.pages[0]
    text = p0.extract_text()
    assert "A" in text and "中" in text
    annots = p0["/Annots"]
    assert len(annots) == 1
    annot = annots[0].get_object()
    assert annot["/Subtype"] == "/Link"
    assert annot["/A"]["/URI"] == "https://example.com/a?x=1&y=2"
    ap_data = annot["/AP"]["/N"].get_object().get_data()
    assert b"0.000000 0.000000 1.000000 rg" in ap_data
    assert b"0.5 re f" in ap_data


def test_mapped_font_supplementary_tounicode_and_full_embedding() -> None:
    coll = collection_font()
    font = OpenTypeFont.read(BytesSource(coll), 0, Limits())
    out = io.BytesIO()
    doc = PdfDocument(out, Limits())
    handle = doc.add_mapped_font(font)
    page = doc.begin_content_page(PageSpec(200.0, 200.0), [handle], [])
    page.mapped_glyph(0, "A", "\U00020000", (12.0, 0.0, 0.0, 12.0, 10.0, 100.0), 0)
    page.glyph(0, "中", (12.0, 0.0, 0.0, 12.0, 24.0, 100.0))
    page.finish()
    doc.embed_font_with_embedding(handle, font, FontEmbedding.FULL)
    summary = doc.finish()
    assert summary.substituted_glyphs == 0
    pdf_bytes = out.getvalue()
    # Full embedding keeps exact PostScript name (no 6-letter subset prefix).
    assert b"/BaseFont /CajFixture " in pdf_bytes
    assert b"+CajFixture" not in pdf_bytes
    # Mapped ToUnicode encodes supplementary scalar via UTF-16BE surrogate pair D840DC00.
    reader = pypdf.PdfReader(io.BytesIO(pdf_bytes))
    f0 = reader.pages[0]["/Resources"]["/Font"]["/F0"].get_object()
    cmap_bytes = f0["/ToUnicode"].get_object().get_data()
    assert b"/CajMappedUnicode" in cmap_bytes
    assert b"<0001> <D840DC00>" in cmap_bytes
    assert b"<0002> <4E2D>" in cmap_bytes
    # Verify non-compressed FontFile2 bytes unpack with valid checksum.
    ff2 = f0["/DescendantFonts"][0].get_object()["/FontDescriptor"].get_object()["/FontFile2"]
    raw_ff2 = ff2.get_object().get_data()
    assert len(raw_ff2) == ff2.get_object()["/Length1"]


def test_cff_subset_embedding_and_full_refusal() -> None:
    raw = otf_font(CffOptions(cid=True))
    font = OpenTypeFont.read(BytesSource(raw), 0, Limits())
    out = io.BytesIO()
    doc = PdfDocument(out, Limits())
    handle = doc.add_font(font)
    page = doc.begin_content_page(PageSpec(200.0, 200.0), [handle], [])
    page.glyph(0, "A", (12.0, 0.0, 0.0, 12.0, 10.0, 100.0))
    page.finish()
    # Planning error for used CFF under Full embedding allows retry with Subset.
    with pytest.raises(MalformedError, match="TrueType outlines"):
        doc.embed_font_with_embedding(handle, font, FontEmbedding.FULL)
    doc.embed_font(handle, font)
    doc.finish()
    pdf_bytes = out.getvalue()
    assert b"/CIDFontType0" in pdf_bytes
    assert b"/CIDFontType0C" in pdf_bytes
    assert b"/FontFile3" in pdf_bytes
    assert b"/CIDToGIDMap" not in pdf_bytes
    # Re-ensure unused CFF with Full embedding succeeds as a small subset.
    out2 = io.BytesIO()
    doc2 = PdfDocument(out2, Limits())
    h2 = doc2.add_font(font)
    p2 = doc2.begin_content_page(PageSpec(100.0, 100.0), [h2], [])
    p2.finish()
    doc2.embed_font_with_embedding(h2, font, FontEmbedding.FULL)
    doc2.finish()


def test_font_validation_overlay_guard_and_link_validation() -> None:
    font = OpenTypeFont.read(BytesSource(band_font(inset=False, is_long=True)), 0, Limits())
    out = io.BytesIO()
    doc = PdfDocument(out, Limits())
    handle = doc.add_font(font)
    handle.detect_horizontal_bands(font, ["A", "中"], Limits(), doc._writer.cancellation)
    assert handle.has_horizontal_bands("A")
    assert not handle.has_horizontal_bands("中")
    with pytest.raises(MalformedError, match="too many ornament"):
        handle.detect_horizontal_bands(font, ["A"] * 6, Limits(), doc._writer.cancellation)

    # Different font fingerprint rejected at embed time.
    other = OpenTypeFont.read(BytesSource(named_font("OtherFont")), 0, Limits())
    with pytest.raises(MalformedError) as exc_ch:
        doc.embed_font(handle, other)
    assert exc_ch.value.reason == CHANGED

    # Non-bilevel overlay rejected.
    gray_img = doc.add_image(
        BytesSource(b"\x80"), 0, 1, ImageSpec(1, 1, ImageEncoding.GRAY8)
    )
    page = doc.begin_content_page(PageSpec(100.0, 100.0), [handle], [gray_img])
    with pytest.raises(MalformedError, match="bilevel resource"):
        page.bilevel_overlay(0, (10.0, 0.0, 0.0, -10.0, 0.0, 10.0))

    # Link validation rejects bad rect/URI and >8192 count.
    with pytest.raises(MalformedError, match="rectangle"):
        LinkAnnotation((10.0, 0.0, 10.0, 5.0), (0, 0, 0), "https://a.test").validate()
    with pytest.raises(MalformedError, match="URI"):
        LinkAnnotation((0.0, 0.0, 10.0, 5.0), (0, 0, 0), "https://a.test/ bad").validate()

    out3 = io.BytesIO()
    doc3 = PdfDocument(out3, Limits())
    p3 = doc3.begin_content_page(PageSpec(100.0, 100.0), [], [])
    too_many = [LinkAnnotation((0.0, 0.0, 1.0, 1.0), (0, 0, 0), "https://a.test")] * 8193
    with pytest.raises(LimitExceededError) as exc_l:
        p3.finish_with_links(too_many)
    assert exc_l.value.resource == "PDF page links"


def test_shared_tounicode_cmap_excludes_surrogates() -> None:
    font = OpenTypeFont.read(BytesSource(drawing_font()), 0, Limits())
    out = io.BytesIO()
    doc = PdfDocument(out, Limits())
    h1 = doc.add_font(font)
    h2 = doc.add_font(font)
    p = doc.begin_content_page(PageSpec(100.0, 100.0), [h1, h2], [])
    p.glyph(0, "A", (10.0, 0.0, 0.0, 10.0, 1.0, 1.0))
    p.glyph(1, "中", (10.0, 0.0, 0.0, 10.0, 12.0, 1.0))
    p.finish()
    doc.embed_font(h1, font)
    doc.embed_font(h2, font)
    doc.finish()
    reader = pypdf.PdfReader(io.BytesIO(out.getvalue()))
    fonts_dict = reader.pages[0]["/Resources"]["/Font"]
    tu1 = fonts_dict["/F0"].get_object().raw_get("/ToUnicode")
    tu2 = fonts_dict["/F1"].get_object().raw_get("/ToUnicode")
    assert tu1 == tu2
    cmap_data = tu1.get_object().get_data()
    assert b"<D800>" not in cmap_data
    assert b"<DF00>" not in cmap_data
    assert b"<0000> <00FF> <0000>" in cmap_data
    assert b"<FF00> <FFFF> <FF00>" in cmap_data
