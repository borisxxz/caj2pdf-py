"""Unit tests for native placement, bundled font presets, page typesetting, and routing."""

from __future__ import annotations

import io
import math
import struct

import pypdf
import pytest
from _font_fixture import (
    drawing_font,
    entry_offset,
    finish_checksums,
    get32,
    put16,
    put32,
    symbol_font,
)
from test_hnc8_jpeg import base_jpeg

from caj2pdf_py.core.bundled_fonts import (
    MODE0,
    MODE2,
    ORNAMENTS,
    PACK_SIZE,
    RESOURCES,
    SYMBOLS,
    configure_bundled_fonts,
    configure_cajviewer_fonts,
    verify_font_pack,
)
from caj2pdf_py.core.convert import (
    FONTS_REQUIRE_HNC8,
    ConvertOptions,
    Fonts,
    convert,
    native_font_mode,
    needs_fonts,
)
from caj2pdf_py.core.error import (
    LimitExceededError,
    MalformedError,
    OperationCancelledError,
)
from caj2pdf_py.core.hnc8 import (
    C8_DEFAULT_DECORATION_ALIAS,
    C8FontSource,
    C8GlyphClass,
    C8PageFonts,
    NativeDecorationGlyph,
    NativeSymbolGlyph,
    SymbolFontIdentity,
    empirical_c8_horizontal_decoration,
    empirical_c8_segment,
    is_cjk_coded,
    is_mode_zero_symbol,
    mode_zero_page_geometry,
    source_page_geometry,
)
from caj2pdf_py.core.hnc8.placement import (
    EMPIRICAL_COORDINATE_POINTS_PER_UNIT,
    mode_zero_digit_transform,
    mode_zero_glyph_transform,
    native_digit_transform,
    native_glyph_transform,
    native_letter_transform,
)
from caj2pdf_py.core.iosrc import BytesSource, CancelAfter
from caj2pdf_py.core.limits import Limits
from caj2pdf_py.core.pdf import FontEmbedding


class _UnreadSource:
    def __init__(self, size: int) -> None:
        self._size = size

    def size(self) -> int:
        return self._size

    def read_at(self, offset: int, length: int) -> bytes:
        raise AssertionError(f"preset must not read font bytes ({offset}, {length})")


def _build_minimal_native_doc(
    *,
    variant: bytes = b"C8",
    mode: int = 2,
    text_records: bytes,
    page_w: int = 6120,
    page_h: int = 7920,
    origin_x: int = 100,
    origin_y: int = 100,
    compact_hnb: bool = False,
) -> bytes:
    """Construct a valid minimal 1-page image-less C8 or HN-B document."""
    if variant == b"C8":
        count_off, index_start = 0x08, 0x50
        header = bytearray(index_start)
        header[0:4] = b"\xc8\x00\x00\x00"
        row_size = 20
    else:
        count_off, index_start = 0x90, 0xD8
        header = bytearray(index_start)
        header[0:8] = b"HN\x00\x00\xc8\x00\x00\x00"
        row_size = 12 if compact_hnb else 20
        struct.pack_into("<I", header, 0x88, 0 if compact_hnb else 1)
    struct.pack_into("<I", header, count_off, 1)  # page_count
    struct.pack_into("<I", header, count_off + 4, mode)
    struct.pack_into("<HH", header, count_off + 20, origin_x, origin_y)
    struct.pack_into("<HH", header, count_off + 24, page_w, page_h)
    text_offset = index_start + row_size
    row = bytearray(row_size)
    struct.pack_into("<II", row, 0, text_offset, len(text_records))
    return bytes(header + row + text_records)


def _mixed_page(kind: str, *, mode: int = 2, bilingual: bool = True) -> bytes:
    """One JPEG, then A and 中 or AA. Based on upstream syntheticNativeHnbMixed (MIT)."""
    latin = 0xA3C1 if mode == 0 else 0xA0C1
    second = (135, 0xD6D0) if bilingual else (45, latin)
    records = struct.pack(
        "<24H",
        0x800A, 0xD300, 0xC014, 40, 0xC050, 40, 0xC050, 0xC033,
        0xC037, 0xC000, 0xC06C, 0xC032, 0xC0F2, 0xC07A,
        0x8001, 60, 0x8002, 0x1084, 30, latin, *second, 0x8004, 39,
    )
    jpeg = base_jpeg(1)
    base = 136 if kind == "hn" else 0
    header = bytearray(base + 100)
    offset = len(header) + len(records) + 12
    if kind == "hn":
        struct.pack_into("<4sII", header, 0, b"HN", 200, base)
    struct.pack_into("<IIII", header, base, 0xC8, 0, 1, mode)
    struct.pack_into("<HH", header, base + 32, 260 if bilingual else 100, 200)
    struct.pack_into("<5I", header, base + 80, len(header), len(records), 1, 0, offset + len(jpeg))
    return bytes(header) + records + struct.pack("<III", 2, offset, len(jpeg)) + jpeg


def _labelled_font(codes: list[int]) -> bytes:
    """Reuse `drawing_font` with custom BMP codepoints mapping to glyph 1 (and 2)."""
    buf = drawing_font()
    cmap_off = get32(buf, entry_offset(buf, b"cmap") + 8)
    assert len(codes) <= 2
    for idx, code in enumerate(codes):
        put32(buf, cmap_off + 28 + idx * 12, code)
        put32(buf, cmap_off + 32 + idx * 12, code)
        put32(buf, cmap_off + 36 + idx * 12, idx + 1)
    finish_checksums(buf)
    return bytes(buf)


def test_bundled_fonts_preset_modes_and_bounds() -> None:
    def make_fonts() -> Fonts:
        return Fonts(sources=[C8FontSource(_UnreadSource(sz), 0) for _, sz in RESOURCES])

    fonts = make_fonts()
    configure_bundled_fonts(fonts, 0, Limits())
    assert len(MODE0) == 12
    assert len(SYMBOLS) == 21
    assert len(fonts.glyph_aliases) == 12
    assert len(fonts.symbol_glyphs) == 21
    assert fonts.decoration_glyphs == []
    assert fonts.symbol_font is not None and fonts.symbol_font.postscript_name == "HGFX_CNKI"
    assert fonts.roles is not None and fonts.roles.decoration == (3, C8_DEFAULT_DECORATION_ALIAS)
    assert fonts.embedding is FontEmbedding.FULL

    configure_bundled_fonts(fonts, 2, Limits())
    assert len(MODE2) == 441
    assert len(ORNAMENTS) == 4
    assert len(fonts.glyph_aliases) == 441
    assert fonts.symbol_glyphs == []
    assert fonts.symbol_font is None
    assert len(fonts.decoration_glyphs) == 4
    assert fonts.decoration_font is not None
    assert fonts.decoration_font.checksum_adjustment == 2632420189
    assert fonts.roles is not None and fonts.roles.decoration == (3, "\u5d41")
    keys = [(a.font, a.character) for a in fonts.glyph_aliases]
    assert keys == sorted(keys) and len(set(keys)) == len(keys)

    with pytest.raises(MalformedError):
        configure_bundled_fonts(fonts, 3, Limits())
    fonts.sources.pop()
    with pytest.raises(MalformedError):
        configure_bundled_fonts(fonts, 0, Limits())

    # `configure_cajviewer_fonts` accepts 10 exact HG*_CNKI sources or 11 with patched simsun.
    caj_10 = Fonts(sources=[C8FontSource(_UnreadSource(sz), 0) for _, sz in RESOURCES[:10]])
    configure_cajviewer_fonts(caj_10, 2, Limits())
    assert caj_10.roles is not None and caj_10.roles.cjk_system is None
    caj_11 = Fonts(
        sources=[
            *[C8FontSource(_UnreadSource(sz), 0) for _, sz in RESOURCES[:10]],
            C8FontSource(_UnreadSource(18_316_748), 0),
        ]
    )
    configure_cajviewer_fonts(caj_11, 2, Limits())
    assert caj_11.roles is not None and caj_11.roles.cjk_system == 10

    low = Limits(max_allocation_bytes=32)
    with pytest.raises(LimitExceededError):
        configure_bundled_fonts(make_fonts(), 2, low)
    with pytest.raises(MalformedError):
        verify_font_pack(_UnreadSource(PACK_SIZE - 1), Limits())
    with pytest.raises(LimitExceededError):
        verify_font_pack(_UnreadSource(PACK_SIZE), low)
    with pytest.raises(OperationCancelledError):
        verify_font_pack(_UnreadSource(PACK_SIZE), Limits(), CancelAfter.always())


def test_native_placement_geometry_and_helpers() -> None:
    unit = EMPIRICAL_COORDINATE_POINTS_PER_UNIT
    pg = source_page_geometry((6120, 7920))
    m0 = mode_zero_page_geometry((6120, 7920))
    assert math.isclose(m0.size.width_points - pg.size.width_points, 10.0)
    assert math.isclose(m0.size.height_points - pg.size.height_points, 10.0)

    cjk_t = native_glyph_transform(
        pg, (100, 200), (300, 500), 0x10A5, C8GlyphClass.CJK, (None, None)
    )
    assert math.isclose(cjk_t[0], 42.0 * 75.0 / 301.0)
    assert math.isclose(cjk_t[4], (300 - 100 + 20) * unit)

    dig_t = native_digit_transform(pg, (100, 200), (300, 500), 0x10A5, (None, None))
    assert math.isclose(dig_t[4], cjk_t[4])

    let_t = native_letter_transform(pg, (100, 200), (300, 500), 0x10A5, (None, None), 0xA0C1)
    assert let_t[4] > cjk_t[4]

    m0_t = mode_zero_glyph_transform(m0, (0, 0), (100, 200), 0x1084, C8GlyphClass.CJK, (None, None))
    m0_d = mode_zero_digit_transform(m0, (0, 0), (100, 200), 0x1084, (None, None))
    assert math.isclose(m0_t[4] - m0_d[4], 22.0 * unit)
    assert math.isclose(m0_t[5] - m0_d[5], 18.0 * unit)

    seg = empirical_c8_segment(pg, (100, 100), ((0xC120, 200), (500, 200)), 0xA385)
    assert math.isclose(seg[0][0], (0x0120 - 100 + 20) * unit)
    with pytest.raises(MalformedError):
        empirical_c8_segment(pg, (0, 0), ((0xC100, 10), (20, 10)), 0xA387)

    deco = empirical_c8_horizontal_decoration(
        pg, (0, 0), ((100, 200), (400, 200)), 0x10A5, (None, None)
    )
    assert deco.glyph_count >= 1
    assert deco.clip[2] > 0

    assert is_cjk_coded("中") and is_cjk_coded("：") and not is_cjk_coded("A")
    assert is_mode_zero_symbol(0xA1A1) and not is_mode_zero_symbol(0xA3AF)
    assert SymbolFontIdentity.is_valid_postscript_name("HGFX_CNKI")
    assert not SymbolFontIdentity.is_valid_postscript_name("Bad/Name")


@pytest.mark.parametrize("kind", ["hn", "c8"])
def test_convert_mixed_page_requires_fonts_before_writing(kind: str) -> None:
    source = BytesSource(_mixed_page(kind))
    out = io.BytesIO()
    with pytest.raises(MalformedError, match="requires explicit fonts"):
        convert(source, out)
    assert not out.getvalue()

    fonts = Fonts(
        sources=[
            C8FontSource(BytesSource(_labelled_font([0x42, 0x4E2D])), 0),
            C8FontSource(BytesSource(_labelled_font([0x41, 0x4E2E])), 0),
        ],
        roles=C8PageFonts(cjk=0, latin=1),
    )
    report = convert(source, out, options=ConvertOptions(fonts=fonts))
    assert report.pages_converted == report.images.jpeg == 1
    assert report.substituted_glyphs == 0
    page = pypdf.PdfReader(out, strict=True).pages[0]
    assert "".join(page.extract_text().split()) == "A中"
    assert b"/Im0 Do" in page.get_contents().get_data()
    assert base_jpeg(1) in out.getvalue()


def test_convert_minimal_c8_native_mode2_with_pua_substitution_and_routing() -> None:
    # Build minimal C8 mode-2 page drawing 'A' (0xa0c1) and '中' (0xd6d0) + hairline rule.
    recs = struct.pack(
        "<HHHHHHHHHHHHHH",
        0x8001, 500,          # y = 500
        0x8002, 0x10A5,       # style = field 5
        300, 0xA0C1,          # 'A'
        400, 0xD6D0,          # '中'
        0x8006, 0xA381, 300, 520, 600, 520,  # horizontal rule
    ) + struct.pack("<HH", 0x8004, 0)
    c8_doc = _build_minimal_native_doc(variant=b"C8", mode=2, text_records=recs)

    assert needs_fonts(BytesSource(c8_doc), Limits()) is True
    assert native_font_mode(BytesSource(c8_doc), Limits()) == 2

    font_bytes = bytes(drawing_font())
    fonts = Fonts(
        sources=[C8FontSource(BytesSource(font_bytes), 0)],
        roles=C8PageFonts(cjk=0, latin=0),
    )
    out = io.BytesIO()
    report = convert(BytesSource(c8_doc), out, Limits(), options=ConvertOptions(fonts=fonts))
    assert report.pages_converted == 1
    assert report.substituted_glyphs == 0
    assert report.outline.unverified is True
    text = pypdf.PdfReader(io.BytesIO(out.getvalue())).pages[0].extract_text()
    assert "A" in text and "中" in text

    # Supplying fonts to a non-HN/C8 document raises FONTS_REQUIRE_HNC8.
    pdf_stub = b"%PDF-1.4\n%%EOF\n"
    with pytest.raises(MalformedError) as exc_fmt:
        convert(BytesSource(pdf_stub), io.BytesIO(), Limits(), options=ConvertOptions(fonts=fonts))
    assert exc_fmt.value.reason == FONTS_REQUIRE_HNC8

    # HN-B mode-2 `0xa661` (U+E6C7) substitutes U+0403 with ActualText when unmapped.
    hnb_recs = struct.pack("<HHHHHHHH", 0x8001, 500, 0x8002, 0x10A5, 300, 0xA661, 0x8004, 0)
    hnb_doc = _build_minimal_native_doc(
        variant=b"HN", mode=2, text_records=hnb_recs, compact_hnb=True
    )
    sub_font = _labelled_font([0x0403, 0x4E2D])
    out2 = io.BytesIO()
    rep2 = convert(
        BytesSource(hnb_doc),
        out2,
        Limits(),
        options=ConvertOptions(
            include_bookmarks=False,
            fonts=Fonts(
                sources=[C8FontSource(BytesSource(sub_font), 0)],
                roles=C8PageFonts(cjk=0, latin=0),
            ),
        ),
    )
    assert rep2.substituted_glyphs == 1
    assert rep2.outline.unverified is False
    stream = pypdf.PdfReader(io.BytesIO(out2.getvalue())).pages[0].get_contents().get_data()
    assert b"/ActualText <FEFFE6C7>" in stream

    # Verify unused imports / simple dataclass smoke.
    assert NativeSymbolGlyph(0xA1A1, " ").code == 0xA1A1
    assert NativeDecorationGlyph(1, "\u25ba").value == 1
    assert len(symbol_font()) > 0
    buf = bytearray(4)
    put16(buf, 0, 1)
    assert buf[:2] == b"\x00\x01"
