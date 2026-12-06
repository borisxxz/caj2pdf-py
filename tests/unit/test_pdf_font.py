"""Unit tests for ranged OpenType font loading, bands, full embedding, and subsetting."""

from __future__ import annotations

import struct
from pathlib import Path

import pytest
from _font_fixture import (
    CffOptions,
    band_font,
    build_collection,
    build_sfnt,
    collection_font,
    drawing_font,
    entry_offset,
    find_table,
    metadata_font,
    otf_font,
    put16,
    put32,
    unpack_tables,
)

from caj2pdf_py.core.error import (
    ErrorKind,
    LimitExceededError,
    MalformedError,
    OperationCancelledError,
    TruncatedError,
    invalid,
)
from caj2pdf_py.core.iosrc import BytesSource, CancelAfter, FileSource
from caj2pdf_py.core.limits import Limits
from caj2pdf_py.core.pdf.font import (
    CHANGED,
    MAX_FONT_METADATA_BYTES,
    CharacterMap,
    Characters,
    FontGlyph,
    GlyphCharacters,
    Measure,
    OpenTypeFont,
    mark_code,
    permits_subset_embedding,
    rectangles,
    table_span,
    write_full,
)


class _GuardedSource:
    """Short-reading source that asserts outlines remain untouched and tracks max request."""

    def __init__(self, data: bytearray, outline: int | None = None, short: int = 2) -> None:
        self.data = data
        self.outline = outline
        self.short = short
        self.requested = 0
        self.flip: int | None = None
        self.fail = False

    def size(self) -> int:
        return len(self.data)

    def read_at(self, offset: int, length: int) -> bytes:
        if self.fail:
            raise invalid("outline source failed")
        if self.outline is not None:
            assert offset + length <= self.outline, "outline payload must remain unread"
        self.requested = max(self.requested, length)
        count = min(length, self.short, max(0, len(self.data) - offset))
        chunk = bytearray(self.data[offset : offset + count])
        if self.flip is not None and offset <= self.flip < offset + count:
            chunk[self.flip - offset] ^= 1
        return bytes(chunk)


class _BytesSink:
    def __init__(self) -> None:
        self.data = bytearray()

    def put(self, data: bytes) -> None:
        self.data.extend(data)


def _unicode_used(*chars: str) -> Characters:
    bm = bytearray(8192)
    for ch in chars:
        mark_code(bm, ord(ch))
    return Characters.unicode(bm)


# ---------------------------------------------------------------------------
# Metadata loading & validation (`pdf/font/tests.rs`)
# ---------------------------------------------------------------------------


def test_ranged_metadata_maps_unicode_without_reading_outlines() -> None:
    for chunk in (1, 3, 256):
        raw, outline = metadata_font()
        src = _GuardedSource(raw, outline=outline, short=2)
        limits = Limits(io_chunk_bytes=chunk)
        font = OpenTypeFont.read(src, 0, limits)
        assert font.outlines[0] == (outline, 2 * 1024 * 1024)
        assert font.outlines[2:] == [None, None, None, None]
        assert font.units_per_em() == 1000
        assert font.glyph("A") == FontGlyph(id=1, advance=600)
        assert font.glyph("中") == FontGlyph(id=2, advance=1000)
        with pytest.raises(MalformedError):
            font.glyph("B")
        assert sum(len(t) for t in font.tables) < 1024
        assert src.requested <= chunk


def test_postscript_names_are_bounded_and_validated() -> None:
    for case in range(6):
        raw, outline = metadata_font()
        src = _GuardedSource(raw, outline=outline)
        font = OpenTypeFont.read(src, 0, Limits())
        assert font.postscript_name() == "CajFixture"
        name = bytearray(font.tables[7])
        if case == 0:
            put16(name, 6, 1)  # Mac platform (non-Unicode)
        elif case == 1:
            put16(name, 14, 0)
        elif case == 2:
            put16(name, 14, 1)
        elif case == 3:
            name.extend(b"\x00" * (146 - len(name)))
            put16(name, 14, 128)
        elif case == 4:
            put16(name, 18, 0xD800)
        else:
            put16(name, 18, ord("/"))
        font.tables[7] = bytes(name)
        font.invalidate_cache()
        with pytest.raises(MalformedError, match="PostScript name"):
            font.postscript_name()


def test_metadata_and_directory_fail_closed() -> None:
    def mut_os2_fs(buf: bytearray, val: int) -> None:
        i = entry_offset(buf, b"OS/2")
        at, _ = table_span(bytes(buf[i : i + 16]))
        put16(buf, at + 8, val)

    def rename_tag(buf: bytearray, old: bytes, new: bytes) -> None:
        pos = entry_offset(buf, old)
        buf[pos : pos + 4] = new

    mutations = [
        lambda b: b.__setitem__(0, 1),
        lambda b: put16(b, 4, 0),
        lambda b: put16(b, 4, 129),
        lambda b: b.__setitem__(slice(28, 32), b[12:16]),
        lambda b: put32(b, 20, 0),
        lambda b: put32(b, 20, 201),
        lambda b: put32(b, 24, 0xFFFFFFFF),
        lambda b: b.__setitem__(slice(36, 40), b[20:24]),
        lambda b: rename_tag(b, b"glyf", b"gxxx"),
        lambda b: rename_tag(b, b"glyf", b"fvar"),
        lambda b: rename_tag(b, b"post", b"pxxx"),
        lambda b: put32(b, entry_offset(b, b"head") + 12, 0),
        lambda b: put32(b, entry_offset(b, b"cmap") + 12, 0),
        lambda b: mut_os2_fs(b, 2),
        lambda b: mut_os2_fs(b, 0x200),
        lambda b: mut_os2_fs(b, 0x108),
        lambda b: rename_tag(b, b"OS/2", b"OS/3"),
    ]
    for idx, mut in enumerate(mutations):
        raw, outline = metadata_font()
        mut(raw)
        src = _GuardedSource(raw, outline=outline)
        with pytest.raises(MalformedError):
            OpenTypeFont.read(src, 0, Limits())
            pytest.fail(f"mutation {idx} should fail")


def test_least_restrictive_embedding_bit_applies() -> None:
    for fs_type in (0, 4, 8, 12, 6):
        raw, outline = metadata_font()
        i = entry_offset(raw, b"OS/2")
        at, _ = table_span(bytes(raw[i : i + 16]))
        put16(raw, at + 8, fs_type)
        OpenTypeFont.read(_GuardedSource(raw, outline=outline), 0, Limits())

    for version in (0, 1, 2, 3, 5):
        assert not permits_subset_embedding(version, 2)
        assert not permits_subset_embedding(version, 3)
        for bits in (0x100, 0x200, 0x300):
            assert permits_subset_embedding(version, bits) is (version < 2)

    raw, outline = metadata_font()
    i = entry_offset(raw, b"OS/2")
    at, _ = table_span(bytes(raw[i : i + 16]))
    put16(raw, at, 1)
    put16(raw, at + 8, 0x304)
    OpenTypeFont.read(_GuardedSource(raw, outline=outline), 0, Limits())


def test_budget_cancellation_and_cmap_count_limits() -> None:
    raw, outline = metadata_font()
    src = _GuardedSource(raw, outline=outline)
    with pytest.raises(OperationCancelledError):
        OpenTypeFont.read(src, 0, Limits(), CancelAfter.always())
    assert src.requested == 0

    with pytest.raises(LimitExceededError) as exc_in:
        OpenTypeFont.read(src, 0, Limits(max_input_bytes=12))
    assert exc_in.value.resource == "input bytes"

    with pytest.raises(LimitExceededError) as exc_alloc:
        OpenTypeFont.read(src, 0, Limits(io_chunk_bytes=1, max_allocation_bytes=32))
    assert exc_alloc.value.resource == "allocation bytes"

    short_src = _GuardedSource(raw[:11], outline=outline)
    with pytest.raises(TruncatedError):
        OpenTypeFont.read(short_src, 0, Limits())

    # Oversized metadata rejected without reading outline.
    raw2, outline2 = metadata_font()
    put32(raw2, entry_offset(raw2, b"glyf") + 12, 0)
    post = entry_offset(raw2, b"post")
    put32(raw2, post + 8, outline2)
    put32(raw2, post + 12, MAX_FONT_METADATA_BYTES + 1)
    with pytest.raises(LimitExceededError) as exc_meta:
        OpenTypeFont.read(_GuardedSource(raw2, outline=outline2), 0, Limits())
    assert exc_meta.value.resource == "font metadata bytes"

    # >16 cmap subtables rejected.
    tbls = unpack_tables(drawing_font())
    old_cmap = bytes(find_table(tbls, b"cmap"))
    mapping = old_cmap[12:52]
    big_cmap = bytearray(4 + 17 * 8)
    put16(big_cmap, 2, 17)
    for i in range(17):
        put16(big_cmap, 4 + i * 8, 3)
        put16(big_cmap, 6 + i * 8, 10)
        put32(big_cmap, 8 + i * 8, len(big_cmap))
    big_cmap.extend(mapping)
    tbls = [(t, big_cmap if t == b"cmap" else d) for t, d in tbls]
    with pytest.raises(LimitExceededError) as exc_cmap:
        OpenTypeFont.read(BytesSource(build_sfnt(tbls)), 0, Limits())
    assert exc_cmap.value.resource == "font character maps"


def test_face_count_and_collection_selection() -> None:
    assert OpenTypeFont.face_count(BytesSource(drawing_font()), Limits()) == 1
    assert OpenTypeFont.face_count(BytesSource(collection_font()), Limits()) == 2
    with pytest.raises(MalformedError, match="face 0"):
        OpenTypeFont.read(BytesSource(drawing_font()), 1, Limits())
    with pytest.raises(MalformedError, match="out of range"):
        OpenTypeFont.read(BytesSource(collection_font()), 2, Limits())


# ---------------------------------------------------------------------------
# CharacterMap (`pdf/font/encoding.rs`)
# ---------------------------------------------------------------------------


def test_character_map_growth_and_exact_allocation_accounting() -> None:
    cmap = CharacterMap(0xFFFF)
    limits = Limits()
    for val in range(512):
        pair = GlyphCharacters(glyph="A", text=chr(0x10000 + val))
        assert cmap.code(pair, limits) == val + 1
    for val in reversed(range(512)):
        pair = GlyphCharacters(glyph="A", text=chr(0x10000 + val))
        assert cmap.code(pair, limits) == val + 1
    assert cmap.code(GlyphCharacters(glyph="B", text="\U00010000"), limits) == 513

    # Available capacity must not count nonexistent reallocation (encoding.rs:235).
    tight_map = CharacterMap(0xFFFF)
    tight = Limits(max_allocation_bytes=144)
    for code in range(ord("A"), ord("H") + 1):
        tight_map.code(GlyphCharacters(glyph="A", text=chr(code)), tight)
    assert len(tight_map.entries) == 8
    with pytest.raises(LimitExceededError):
        tight_map.code(GlyphCharacters(glyph="A", text="I"), tight)
    assert len(tight_map.entries) == 8

    # CID ceiling enforced cleanly.
    small = CharacterMap(2)
    assert small.code(GlyphCharacters("A", "A"), limits) == 1
    assert small.code(GlyphCharacters("A", "B"), limits) == 2
    with pytest.raises(LimitExceededError) as exc_cid:
        small.code(GlyphCharacters("A", "C"), limits)
    assert exc_cid.value.resource == "PDF mapped font CIDs"


# ---------------------------------------------------------------------------
# Horizontal bands (`pdf/font/bands/tests.rs`)
# ---------------------------------------------------------------------------


def test_horizontal_bands_short_reads_and_geometry_rejection() -> None:
    for is_long in (False, True):
        for inset in (False, True):
            src = _GuardedSource(band_font(inset=inset, is_long=is_long), short=2)
            limits = Limits(io_chunk_bytes=7)
            font = OpenTypeFont.read(src, 0, limits)
            before = font.subset_bytes_read
            assert font.horizontal_bands("A", limits) is (not inset)
            assert font.subset_bytes_read - before <= 520
            assert not font.horizontal_bands("中", limits)
            assert src.requested <= 7

    # Cancellation & source failure propagate.
    src = _GuardedSource(band_font(inset=False, is_long=False))
    font = OpenTypeFont.read(src, 0, Limits())
    with pytest.raises(OperationCancelledError):
        font.horizontal_bands("A", Limits(), CancelAfter.always())
    src.fail = True
    with pytest.raises(MalformedError, match="outline source failed"):
        font.horizontal_bands("A", Limits())

    # Truncations, bad flags, and overlapping contours rejected.
    glyph = bytes(find_table(unpack_tables(band_font(inset=False, is_long=False)), b"glyf"))
    assert rectangles(glyph, 1000, -10) is True
    for length in range(len(glyph)):
        assert rectangles(glyph[:length], 1000, -10) is not True
    for at, value in ((0, 255), (1, 9), (3, 0), (11, 2), (15, 1), (16, 0), (16, 129)):
        mut = bytearray(glyph)
        mut[at] = value
        assert rectangles(bytes(mut), 1000, -10) is not True
    assert rectangles(glyph, 1024, -10) is False
    assert rectangles(glyph, 1000, 0) is False
    overlap = bytearray(glyph)
    struct.pack_into(">h", overlap, 48, -40)
    struct.pack_into(">h", overlap, 8, 620)
    assert rectangles(bytes(overlap), 1000, -10) is False


# ---------------------------------------------------------------------------
# Complete TrueType embedding (`pdf/font/full/tests.rs`)
# ---------------------------------------------------------------------------


def test_full_standalone_and_collection_embedding() -> None:
    data = drawing_font()
    data.extend(b"\x5a" * (65537 - len(data)))
    src = _GuardedSource(bytearray(data), short=7)
    limits = Limits(io_chunk_bytes=31, max_allocation_bytes=2048)
    font = OpenTypeFont.read(src, 0, limits)
    plan = font.plan_full(1 << 40, limits)
    assert plan.length() == len(data)
    sink = _BytesSink()
    write_full(font, plan, sink, limits, CancelAfter.never())
    assert sink.data == data
    assert font.subset_bytes_read == 2 * len(data)
    assert src.requested <= 31

    # Collection repacks selected face, removes DSIG, keeps unknown tables, fixes checksum.
    entries = unpack_tables(drawing_font())
    entries.append((b"ZZZZ", bytearray(b"\x01\x02\x03\x04\x05")))
    entries.append((b"DSIG", bytearray(8)))
    coll = build_collection([build_sfnt(entries)], [0])
    c_src = _GuardedSource(coll, short=7)
    c_font = OpenTypeFont.read(c_src, 0, Limits(io_chunk_bytes=127))
    c_plan = c_font.plan_full(1 << 40, Limits(io_chunk_bytes=127))
    c_sink = _BytesSink()
    write_full(c_font, c_plan, c_sink, Limits(io_chunk_bytes=127), CancelAfter.never())
    assert len(c_sink.data) == c_plan.length()
    m = Measure()
    m.put(bytes(c_sink.data))
    assert m.sum == 0xB1B0AFBA
    emitted = unpack_tables(c_sink.data)
    assert bytes(find_table(emitted, b"ZZZZ")) == b"\x01\x02\x03\x04\x05"
    assert all(tag != b"DSIG" for tag, _ in emitted)


def test_full_embedding_detects_toctou_and_cancellation() -> None:
    for raw in (drawing_font(), collection_font()):
        for in_metadata in (True, False):
            src = _GuardedSource(bytearray(raw), short=7)
            limits = Limits(io_chunk_bytes=3)
            font = OpenTypeFont.read(src, 0, limits)
            tag = b"cmap" if in_metadata else b"glyf"
            ent = next(e for e in font.directory if e[:4] == tag)
            at = table_span(ent)[0]
            if in_metadata:
                src.flip = at
                with pytest.raises(MalformedError) as exc:
                    font.plan_full(1 << 40, limits)
                assert exc.value.reason == CHANGED
            else:
                plan = font.plan_full(1 << 40, limits)
                src.flip = at
                with pytest.raises(MalformedError) as exc:
                    write_full(font, plan, _BytesSink(), limits, CancelAfter.never())
                assert exc.value.reason == CHANGED

    c_src = _GuardedSource(collection_font(), short=7)
    limits = Limits(io_chunk_bytes=31)
    font = OpenTypeFont.read(c_src, 0, limits)
    with pytest.raises(OperationCancelledError) as exc_c:
        font.plan_full(1 << 40, limits, CancelAfter(3))
    assert exc_c.value.kind is ErrorKind.CANCELLED


# ---------------------------------------------------------------------------
# TrueType & CFF subsetting
# ---------------------------------------------------------------------------


def test_truetype_subset_and_deterministic_tag() -> None:
    raw = drawing_font()
    font = OpenTypeFont.read(BytesSource(raw), 0, Limits())
    used = _unicode_used("中")
    program = font.subset(used, 1 << 30, Limits())
    assert program.truetype is not None
    assert program.truetype.glyph(font.face(), "中") == 1
    assert program.truetype.glyph(font.face(), "A") == 0
    sink = _BytesSink()
    font.write(program, sink, Limits())
    assert len(sink.data) == program.length()
    m = Measure()
    m.put(bytes(sink.data))
    assert m.sum == 0xB1B0AFBA
    pdf_name = program.name("CajFixture")
    assert pdf_name.endswith("+CajFixture")
    assert len(pdf_name.split("+")[0]) == 6
    assert pdf_name.split("+")[0].isupper()


def test_cff_name_and_cid_keyed_subsetting() -> None:
    for cid in (False, True):
        for sel_fmt in (0, 3):
            if not cid and sel_fmt == 0:
                continue
            raw = otf_font(CffOptions(cid=cid, select_format=sel_fmt))
            font = OpenTypeFont.read(BytesSource(raw), 0, Limits())
            assert font.is_cff()
            with pytest.raises(MalformedError, match="TrueType outlines"):
                font.plan_full(1 << 30, Limits())
            used = _unicode_used("A", "B", "中")
            program = font.subset(used, 1 << 30, Limits())
            assert program.cff is not None
            sink = _BytesSink()
            font.write(program, sink, Limits())
            assert len(sink.data) == program.length()
            assert sink.data[:4] == b"\x01\x00\x04\x04"
            assert b"Adobe" in sink.data
            assert b"Identity" in sink.data
            assert program.name("CajFixture").endswith("+CajFixture")


def test_real_cajviewer_fonts_smoke_if_installed() -> None:
    caj_dir = Path(r"C:\Program Files\TTKN\CAJViewer9.0\Resource\cajfonts")
    hgbz = caj_dir / "HGBZ_CNKI.ttf"
    hgfx = caj_dir / "HGFX_CNKI.ttf"
    if not hgbz.exists() or not hgfx.exists():
        pytest.skip("CAJViewer fonts not installed locally")
    with FileSource(hgbz) as src:
        font = OpenTypeFont.read(src, 0, Limits())
        assert font.postscript_name() == "HGBZ_CNKI"
        assert font.checksum_adjustment() == 2632420189
        assert font.glyph("\u5d41").id > 0
        # Verify ornament glyphs decode cleanly under horizontal_bands probe.
        for cp in (23812, 23813, 23873, 23957):
            assert isinstance(font.horizontal_bands(chr(cp), Limits()), bool)
    with FileSource(hgfx) as src:
        font = OpenTypeFont.read(src, 0, Limits())
        assert font.postscript_name() == "HGFX_CNKI"
        assert font.checksum_adjustment() == 0x9A2B73D3


def test_tables_ttf_parser_parity_edge_cases() -> None:
    from caj2pdf_py.core.pdf.font.tables import ParsedCmap, ParsedFace, ParsedHmtx, ParsedPost

    # Padded head/hhea/maxp tables are accepted; post.italicAngle != 0 sets is_italic().
    tbls = dict(unpack_tables(drawing_font()))
    head = bytearray(tbls[b"head"]) + b"\x00\x00"
    hhea = bytearray(tbls[b"hhea"]) + b"\x00\x00"
    struct.pack_into(">hh", hhea, 4, 0, 0)  # force OS/2 fallback
    maxp = bytearray(tbls[b"maxp"]) + b"\x00\x00"
    os2 = bytearray(tbls[b"OS/2"])
    struct.pack_into(">H", os2, 0, 3)  # version 3: bit 7 (USE_TYPO_METRICS) ignored
    struct.pack_into(">H", os2, 62, 0x0080)
    struct.pack_into(">hh", os2, 68, 750, -250)
    post = bytearray(tbls[b"post"])
    struct.pack_into(">i", post, 4, -12 * 65536)  # italicAngle = -12.0
    face = ParsedFace.from_raw_tables(
        [
            bytes(head),
            bytes(hhea),
            bytes(maxp),
            bytes(tbls[b"cmap"]),
            bytes(tbls[b"hmtx"]),
            bytes(os2),
            bytes(post),
            bytes(tbls[b"name"]),
        ]
    )
    assert face.os2 is not None and not face.os2.use_typo_metrics
    assert face.ascender() == 750 and face.descender() == -250
    assert face.is_italic() is True

    # Truncated trailing hmtx side bearings still yield advances.
    hmtx = ParsedHmtx.parse(struct.pack(">Hh", 600, 10), 1, 3)
    assert hmtx is not None and hmtx.advance(2) == 600 and hmtx.side_bearing(2) is None

    # Truncated post v2.0 index array is rejected.
    bad_post = bytearray(34)
    struct.pack_into(">IH", bad_post, 0, 0x00020000, 0)
    struct.pack_into(">H", bad_post, 32, 4)
    assert ParsedPost.parse(bytes(bad_post)) is None

    # cmap format 0 returns None for gid == 0 (allowing fallback to later subtable).
    fmt0 = bytearray(262)
    struct.pack_into(">HHH", fmt0, 0, 0, 262, 0)
    fmt0[6 + ord("A")] = 0
    fmt0[6 + ord("B")] = 5
    fmt6 = struct.pack(">HHHHHH", 6, 12, 0, ord("A"), 1, 9)
    cmap_raw = bytearray(4 + 16)
    struct.pack_into(">HH", cmap_raw, 0, 0, 2)
    struct.pack_into(">HHI", cmap_raw, 4, 0, 3, len(cmap_raw))
    off6 = len(cmap_raw) + len(fmt0)
    struct.pack_into(">HHI", cmap_raw, 12, 0, 3, off6)
    cmap_raw.extend(fmt0)
    cmap_raw.extend(fmt6)
    parsed_cmap = ParsedCmap.parse(bytes(cmap_raw))
    assert parsed_cmap is not None
    assert parsed_cmap.glyph_index(ord("A")) == 9
    assert parsed_cmap.glyph_index(ord("B")) == 5

    # (3, 10) is only treated as Unicode on formats 12 and 13.
    cmap_3_10_fmt6 = struct.pack(">HHHHI", 0, 1, 3, 10, 12) + fmt6
    parsed_non_uni = ParsedCmap.parse(cmap_3_10_fmt6)
    assert parsed_non_uni is not None and parsed_non_uni.glyph_index(ord("A")) is None
