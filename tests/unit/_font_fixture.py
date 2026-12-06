"""Synthetic OpenType / TrueType / TTC / CFF fixture builders for unit tests.

Ported from caj2pdf-rust `crates/caj2pdf-core/tests/common/font_fixture.rs` (MIT licence).
All outlines are original geometric shapes (empty .notdef, rectangle, triangle,
horizontal bands); zero commercial or external font bytes are included.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field


def put16(buf: bytearray, offset: int, value: int) -> None:
    struct.pack_into(">H", buf, offset, value & 0xFFFF)


def put32(buf: bytearray, offset: int, value: int) -> None:
    struct.pack_into(">I", buf, offset, value & 0xFFFFFFFF)


def get32(data: bytes | bytearray, offset: int) -> int:
    return int(struct.unpack_from(">I", data, offset)[0])


def _pad4(buf: bytearray) -> None:
    rem = len(buf) & 3
    if rem:
        buf.extend(b"\x00" * (4 - rem))


def entry_offset(data: bytes | bytearray, tag: bytes) -> int:
    count = struct.unpack_from(">H", data, 4)[0]
    for i in range(count):
        at = 12 + i * 16
        if bytes(data[at : at + 4]) == tag:
            return at
    raise KeyError(tag)


def unpack_tables(font: bytes | bytearray) -> list[tuple[bytes, bytearray]]:
    count = struct.unpack_from(">H", font, 4)[0]
    out: list[tuple[bytes, bytearray]] = []
    for i in range(count):
        at = 12 + i * 16
        tag = bytes(font[at : at + 4])
        off, length = struct.unpack_from(">II", font, at + 8)
        out.append((tag, bytearray(font[off : off + length])))
    return out


def find_table(tables: list[tuple[bytes, bytearray]], tag: bytes) -> bytearray:
    for t, data in tables:
        if t == tag:
            return data
    raise KeyError(tag)


def set_table(
    tables: list[tuple[bytes, bytearray]], tag: bytes, new_data: bytes | bytearray
) -> None:
    for i, (t, _) in enumerate(tables):
        if t == tag:
            tables[i] = (tag, bytearray(new_data))
            return
    tables.append((tag, bytearray(new_data)))


def build_sfnt(tables: list[tuple[bytes, bytearray]]) -> bytearray:
    ordered = sorted(tables, key=lambda item: item[0])
    font = bytearray(12 + 16 * len(ordered))
    put32(font, 0, 0x00010000)
    put16(font, 4, len(ordered))
    for i, (tag, data) in enumerate(ordered):
        at = 12 + i * 16
        offset = len(font)
        font[at : at + 4] = tag
        put32(font, at + 8, offset)
        put32(font, at + 12, len(data))
        font.extend(data)
        _pad4(font)
    return font


def _u32_sum(data: bytes | bytearray) -> int:
    total = 0
    for i in range(0, len(data), 4):
        chunk = data[i : i + 4]
        if len(chunk) < 4:
            chunk = bytes(chunk) + b"\x00" * (4 - len(chunk))
        total = (total + struct.unpack(">I", chunk)[0]) & 0xFFFFFFFF
    return total


def finish_checksums(buf: bytearray) -> None:
    head_ent = entry_offset(buf, b"head")
    head_off = get32(buf, head_ent + 8)
    put32(buf, head_off + 8, 0)
    count = struct.unpack_from(">H", buf, 4)[0]
    sel = count.bit_length() - 1
    power = 1 << sel
    put16(buf, 6, power * 16)
    put16(buf, 8, sel)
    put16(buf, 10, count * 16 - power * 16)
    for i in range(count):
        at = 12 + i * 16
        off, length = struct.unpack_from(">II", buf, at + 8)
        put32(buf, at + 4, _u32_sum(buf[off : off + length]))
    adj = (0xB1B0AFBA - _u32_sum(buf)) & 0xFFFFFFFF
    put32(buf, head_off + 8, adj)


def name_table(postscript: str) -> bytearray:
    encoded = postscript.encode("utf-16-be")
    name = bytearray(18)
    put16(name, 2, 1)
    put16(name, 4, 18)
    put16(name, 6, 3)
    put16(name, 8, 1)
    put16(name, 10, 0x0409)
    put16(name, 12, 6)
    put16(name, 14, len(encoded))
    name.extend(encoded)
    return name


def metadata_font() -> tuple[bytearray, int]:
    """Minimal font with a 2 MiB unread `glyf` tail mapping 'A' -> 1 and '中' -> 2."""
    head = bytearray(54)
    put32(head, 0, 0x00010000)
    put32(head, 12, 0x5F0F3CF5)
    put16(head, 18, 1000)

    hhea = bytearray(36)
    put32(hhea, 0, 0x00010000)
    put16(hhea, 4, 800)
    put16(hhea, 6, -200 & 0xFFFF)
    put16(hhea, 34, 3)

    maxp = bytearray(32)
    put32(maxp, 0, 0x00010000)
    put16(maxp, 4, 3)

    cmap = bytearray(52)
    put16(cmap, 2, 1)
    put16(cmap, 4, 3)
    put16(cmap, 6, 10)
    put32(cmap, 8, 12)
    put16(cmap, 12, 12)
    put32(cmap, 16, 40)
    put32(cmap, 24, 2)
    for idx, code in enumerate((65, 0x4E2D)):
        at = 28 + idx * 12
        put32(cmap, at, code)
        put32(cmap, at + 4, code)
        put32(cmap, at + 8, idx + 1)

    hmtx = bytearray(12)
    for idx, advance in enumerate((500, 600, 1000)):
        put16(hmtx, idx * 4, advance)

    post = bytearray(32)
    put32(post, 0, 0x00030000)

    os2 = bytearray(96)
    put16(os2, 0, 3)

    tables = [
        (b"head", head),
        (b"hhea", hhea),
        (b"maxp", maxp),
        (b"cmap", cmap),
        (b"hmtx", hmtx),
        (b"OS/2", os2),
        (b"post", post),
        (b"name", name_table("CajFixture")),
        (b"loca", bytearray(8)),
        (b"glyf", bytearray()),
    ]
    tables.sort(key=lambda item: item[0])
    buf = bytearray(12 + 16 * len(tables))
    put32(buf, 0, 0x00010000)
    put16(buf, 4, len(tables))
    for i, (tag, payload) in enumerate(tables):
        _pad4(buf)
        off = len(buf)
        buf[12 + i * 16 : 16 + i * 16] = tag
        put32(buf, 20 + i * 16, off)
        put32(buf, 24 + i * 16, len(payload))
        buf.extend(payload)
    _pad4(buf)
    outline = len(buf)
    glyf = entry_offset(buf, b"glyf")
    put32(buf, glyf + 8, outline)
    put32(buf, glyf + 12, 2 * 1024 * 1024)
    buf.extend(b"\x00" * (2 * 1024 * 1024))
    return buf, outline


def drawing_font() -> bytearray:
    """Three-glyph font: empty .notdef, rectangle ('A'), triangle ('中')."""
    buf, outline = metadata_font()
    outlines = bytearray(10)
    offsets = [0, 5]
    shapes = (
        ((0, 0), (400, 0), (400, 700), (0, 700)),
        ((0, 0), (800, 0), (400, 700)),
    )
    for points in shapes:
        glyph = bytearray(14)
        put16(glyph, 0, 1)
        put16(glyph, 6, max(p[0] for p in points))
        put16(glyph, 8, 700)
        put16(glyph, 10, len(points) - 1)
        glyph.extend(b"\x01" * len(points))
        x = 0
        for px, _ in points:
            glyph.extend(struct.pack(">h", px - x))
            x = px
        y = 0
        for _, py in points:
            glyph.extend(struct.pack(">h", py - y))
            y = py
        if len(glyph) & 1:
            glyph.append(0)
        outlines.extend(glyph)
        offsets.append(len(outlines) // 2)
    glyf = entry_offset(buf, b"glyf")
    put32(buf, glyf + 12, len(outlines))
    del buf[outline:]
    buf.extend(outlines)
    _pad4(buf)

    def t_off(tag: bytes) -> int:
        return get32(buf, entry_offset(buf, tag) + 8)

    loca = t_off(b"loca")
    for i, off in enumerate(offsets):
        put16(buf, loca + i * 2, off)
    head = t_off(b"head")
    put32(buf, head + 24, 3_660_681_600)
    put32(buf, head + 32, 3_660_681_600)
    put16(buf, head + 40, 800)
    put16(buf, head + 42, 700)
    put16(buf, head + 46, 8)
    put16(buf, head + 48, 2)
    maxp = t_off(b"maxp")
    put16(buf, maxp + 6, 4)
    put16(buf, maxp + 8, 1)
    put16(buf, maxp + 14, 1)
    hhea = t_off(b"hhea")
    put16(buf, hhea + 10, 1000)
    put16(buf, hhea + 16, 800)
    put16(buf, hhea + 18, 1)
    os2 = t_off(b"OS/2")
    put16(buf, os2 + 4, 400)
    put16(buf, os2 + 6, 5)
    put16(buf, os2 + 64, 65)
    put16(buf, os2 + 66, 0x4E2D)
    put16(buf, os2 + 68, 800)
    put16(buf, os2 + 70, -200 & 0xFFFF)
    put16(buf, os2 + 74, 800)
    put16(buf, os2 + 76, 200)
    put16(buf, os2 + 88, 700)
    finish_checksums(buf)
    return buf


def named_font(postscript: str) -> bytearray:
    tbls = unpack_tables(drawing_font())
    set_table(tbls, b"name", name_table(postscript))
    out = build_sfnt(tbls)
    finish_checksums(out)
    return out


def symbol_font() -> bytearray:
    buf = drawing_font()
    cmap_off = get32(buf, entry_offset(buf, b"cmap") + 8)
    for i, code in enumerate((0x20, 0xFF1A)):
        put32(buf, cmap_off + 28 + i * 12, code)
        put32(buf, cmap_off + 32 + i * 12, code)
    finish_checksums(buf)
    return buf


def build_collection(fonts: list[bytearray], faces: list[int]) -> bytearray:
    out = bytearray(12 + 4 * len(faces))
    out[:4] = b"ttcf"
    put16(out, 4, 1)
    put32(out, 8, len(faces))
    bases: list[int] = []
    for raw in fonts:
        base = len(out)
        bases.append(base)
        copy = bytearray(raw)
        count = struct.unpack_from(">H", copy, 4)[0]
        for i in range(count):
            at = 12 + 16 * i + 8
            put32(copy, at, get32(copy, at) + base)
        out.extend(copy)
    for i, f_idx in enumerate(faces):
        put32(out, 12 + 4 * i, bases[f_idx])
    return out


def collection_font() -> bytearray:
    return build_collection([drawing_font(), symbol_font()], [0, 1])


def band_font(*, inset: bool, is_long: bool) -> bytearray:
    tbls = unpack_tables(drawing_font())
    left, right = (50, 950) if inset else (-10, 1010)
    points = (
        (left, 300),
        (right, 300),
        (right, 360),
        (left, 360),
        (left, 600),
        (right, 600),
        (right, 900),
        (left, 900),
    )
    glyph = bytearray()
    for val in (2, left, 300, right, 900, 3, 7, 0):
        glyph.extend(struct.pack(">h", val))
    glyph.extend(b"\x01" * 8)
    for axis in (0, 1):
        prev = 0
        for pt in points:
            coord = pt[axis]
            glyph.extend(struct.pack(">h", coord - prev))
            prev = coord
    length = len(glyph)
    set_table(tbls, b"glyf", glyph)
    loca = bytearray()
    for v in (0, 0, length, length):
        loca.extend(struct.pack(">I", v) if is_long else struct.pack(">H", v // 2))
    set_table(tbls, b"loca", loca)
    head = find_table(tbls, b"head")
    put16(head, 50, int(is_long))
    for i, val in enumerate((left, 300, right, 900)):
        put16(head, 36 + i * 2, val & 0xFFFF)
    hmtx = find_table(tbls, b"hmtx")
    put16(hmtx, 4, 1000)
    put16(hmtx, 6, left & 0xFFFF)
    maxp = find_table(tbls, b"maxp")
    put16(maxp, 6, 8)
    put16(maxp, 8, 2)
    return build_sfnt(tbls)


# CFF fixture builders matching `font_fixture.rs:321-632`.
RMOVETO = 21
RLINETO = 5
ENDCHAR = 14
CALLSUBR = 10
CALLGSUBR = 29
RETURN = 11


def cff_num(value: int) -> bytes:
    if -107 <= value <= 107:
        return bytes((value + 139,))
    if 108 <= value <= 1131:
        return bytes(((value - 108) // 256 + 247, (value - 108) % 256))
    if -1131 <= value <= -108:
        return bytes(((-value - 108) // 256 + 251, (-value - 108) % 256))
    return b"\x1c" + struct.pack(">h", value)


def cff_ops(parts: list[list[int]]) -> bytes:
    out = bytearray()
    for part in parts:
        *operands, operator = part
        for val in operands:
            out.extend(cff_num(val))
        if operator < 0:
            out.append((-operator - 1) & 0xFF)
        elif operator >= 1200:
            out.extend((12, operator - 1200))
        else:
            out.append(operator)
    return bytes(out)


def cff_index(items: list[bytes]) -> bytes:
    out = bytearray(struct.pack(">H", len(items)))
    if not items:
        return bytes(out)
    total = sum(len(x) for x in items) + 1
    size = next((s for s in (1, 2, 3) if total < (1 << (8 * s))), 4)
    out.append(size)
    offset = 1
    out.extend(offset.to_bytes(size, "big"))
    for item in items:
        offset += len(item)
        out.extend(offset.to_bytes(size, "big"))
    for item in items:
        out.extend(item)
    return bytes(out)


def _int5(value: int) -> bytes:
    return b"\x1d" + struct.pack(">I", value & 0xFFFFFFFF)


def dict_int(value: int, op: bytes) -> bytes:
    return _int5(value) + op


def default_charstrings() -> list[bytes]:
    return [
        cff_ops([[ENDCHAR]]),
        cff_ops([[500, 0, 0, RMOVETO], [-107, CALLSUBR], [ENDCHAR]]),
        cff_ops([[0, 0, RMOVETO], [-107, CALLGSUBR], [ENDCHAR]]),
        cff_ops(
            [
                [0, 10, 1],
                [0, 10, 20, 10, 23],
                [0, 5, 20],
                [-0b1111_0001],
                [19],
                [-0b1110_0001],
                [0, 0, RMOVETO],
                [100, 6],
                [100, 7],
                [-100, 6],
                [1200],
                [ENDCHAR],
            ]
        ),
    ]


def default_local_subrs() -> list[bytes]:
    return [
        cff_ops([[400, 0, RLINETO], [0, 700, RLINETO], [-400, 0, RLINETO], [RETURN]]),
        cff_ops([[-400, 700, RLINETO], [RETURN]]),
    ]


def default_global_subrs() -> list[bytes]:
    return [cff_ops([[800, 0, RLINETO], [-106, CALLSUBR], [RETURN]])]


def cff_matrix() -> bytes:
    thousandth = bytes((30, 0x1C, 0x3F))
    return thousandth + bytes((139, 139)) + thousandth + bytes((139, 139, 12, 7))


@dataclass
class CffOptions:
    cid: bool = False
    select_format: int = 3
    charstrings: list[bytes] = field(default_factory=default_charstrings)
    global_subrs: list[bytes] = field(default_factory=default_global_subrs)
    local_subrs: list[bytes] = field(default_factory=default_local_subrs)
    subrs: bool = True
    top_extra: bytes = b""
    private_extra: bytes = b""
    select: bytes | None = None


def build_cff(options: CffOptions | None = None) -> bytes:
    opt = options or CffOptions()
    glyphs = len(opt.charstrings)
    local = cff_index(opt.local_subrs)

    def make_private(subrs_at: int) -> bytes:
        buf = bytearray(opt.private_extra)
        if opt.subrs:
            buf.extend(dict_int(subrs_at, b"\x13"))
        return bytes(buf)

    priv_len = len(make_private(0))

    def layout(cs_at: int, priv_at: int, arr_at: int, sel_at: int, ch_at: int) -> bytes:
        top = bytearray(opt.top_extra)
        if opt.cid:
            top.extend(cff_num(391) + cff_num(392) + cff_num(0) + b"\x0c\x1e")
            top.extend(cff_matrix())
            top.extend(dict_int(arr_at, b"\x0c\x24"))
            top.extend(dict_int(sel_at, b"\x0c\x25"))
        else:
            top.extend(_int5(priv_len) + _int5(priv_at) + b"\x12")
        top.extend(dict_int(cs_at, b"\x11"))
        top.extend(dict_int(ch_at, b"\x0f"))
        head = bytearray((1, 0, 4, 1))
        head.extend(cff_index([b"Fixture"]))
        head.extend(cff_index([bytes(top)]))
        strings = [b"Adobe", b"Identity"] if opt.cid else []
        head.extend(cff_index(strings))
        head.extend(cff_index(opt.global_subrs))
        return bytes(head)

    head_len = len(layout(0, 0, 0, 0, 0))
    cs = cff_index(opt.charstrings)
    cs_at = head_len
    priv_at = cs_at + len(cs)

    def font_dict(at: int) -> bytes:
        return _int5(priv_len) + _int5(at) + b"\x12"

    arr_at = priv_at + 2 * (priv_len + len(local))
    arr_len = len(cff_index([font_dict(0), font_dict(0)]))
    sel_at = arr_at + (arr_len if opt.cid else 0)
    if not opt.cid:
        select = b""
    elif opt.select is not None:
        select = opt.select
    elif opt.select_format == 0:
        select = b"\x00" + bytes(int(g >= 2) for g in range(glyphs))
    else:
        select = bytes((3, 0, 2, 0, 0, 0, 0, 2, 1)) + struct.pack(">H", glyphs)
    ch_at = sel_at + len(select)
    out = bytearray(layout(cs_at, priv_at, arr_at, sel_at, ch_at))
    out.extend(cs)
    for _ in range(2):
        out.extend(make_private(priv_len))
        out.extend(local)
    if opt.cid:
        dicts = [font_dict(priv_at + fd * (priv_len + len(local))) for fd in range(2)]
        out.extend(cff_index(dicts))
    out.extend(select)
    out.append(0)
    for g in range(1, glyphs):
        out.extend(struct.pack(">H", g))
    return bytes(out)


def otf_font(options: CffOptions | None = None) -> bytearray:
    opt = options or CffOptions()
    tbls = [(t, d) for t, d in unpack_tables(drawing_font()) if t not in (b"glyf", b"loca")]
    glyphs = len(opt.charstrings)
    maxp = bytearray(struct.pack(">IH", 0x00005000, glyphs))
    set_table(tbls, b"maxp", maxp)
    hhea = find_table(tbls, b"hhea")
    put16(hhea, 34, glyphs)
    hmtx = bytearray()
    cycle = (500, 500, 1000, 600)
    for i in range(glyphs):
        hmtx.extend(struct.pack(">Hh", cycle[i % len(cycle)], 0))
    set_table(tbls, b"hmtx", hmtx)
    cmap = bytearray(find_table(tbls, b"cmap")[:16])
    groups = ((0x41, 1), (0x42, 3), (0x4E2D, 2))
    cmap.extend(struct.pack(">III", 16 + 12 * len(groups), 0, len(groups)))
    for code, gid in groups:
        cmap.extend(struct.pack(">III", code, code, gid))
    set_table(tbls, b"cmap", cmap)
    tbls.append((b"CFF ", bytearray(build_cff(opt))))
    out = build_sfnt(tbls)
    out[:4] = b"OTTO"
    return out
