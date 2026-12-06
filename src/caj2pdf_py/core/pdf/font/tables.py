"""Minimal OpenType metadata table parsers matching `xberg_ttf_parser::Face`.

Only the eight retained tables (`head`, `hhea`, `maxp`, `cmap`, `hmtx`,
`OS/2`, `post`, `name`) are inspected here, directly from already bounded
in-memory table slices. Outline payloads stay in the caller's `RangedSource`.
"""

from __future__ import annotations

import bisect
import struct
from dataclasses import dataclass

from ...error import invalid

_POST_VERSIONS = (0x00010000, 0x00020000, 0x00025000, 0x00030000, 0x00040000)


@dataclass(frozen=True, slots=True)
class Rect:
    """Global font bounding box in font design units."""

    x_min: int
    y_min: int
    x_max: int
    y_max: int


@dataclass(frozen=True, slots=True)
class NameRecord:
    """One raw record from the OpenType `name` table."""

    platform_id: int
    encoding_id: int
    language_id: int
    name_id: int
    raw: bytes

    def is_unicode(self) -> bool:
        """Match `ttf_parser::name::Name::is_unicode`."""
        if self.platform_id == 0:
            return True
        return self.platform_id == 3 and self.encoding_id in (0, 1)

    def decode_utf16(self) -> str | None:
        """Decode a UTF-16BE Unicode name strictly, rejecting unpaired surrogates."""
        if not self.is_unicode() or len(self.raw) % 2 != 0:
            return None
        try:
            return self.raw.decode("utf-16-be", errors="strict")
        except UnicodeDecodeError:
            return None


class _CmapSubtable:
    """Base interface for parsed Unicode `cmap` subtables."""

    __slots__ = ("encoding_id", "format_id", "platform_id")

    def __init__(self, platform_id: int, encoding_id: int, format_id: int = -1) -> None:
        self.platform_id = platform_id
        self.encoding_id = encoding_id
        self.format_id = format_id

    def is_unicode(self) -> bool:
        """Match `ttf_parser::cmap::Subtable::is_unicode` (`cmap/mod.rs:69-81`)."""
        if self.platform_id == 0:
            return True
        if self.platform_id == 3 and self.encoding_id == 1:
            return True
        return self.platform_id == 3 and self.encoding_id == 10 and self.format_id in (12, 13)

    def glyph_index(self, code_point: int) -> int | None:
        return None

    def fill_bmp(self, out: list[int]) -> None:
        """Fill `out[cp] = gid` for unmapped BMP entries (`out[cp] == -1`)."""
        return None


class _CmapFormat0(_CmapSubtable):
    __slots__ = ("_glyphs",)

    def __init__(self, platform_id: int, encoding_id: int, glyphs: bytes) -> None:
        super().__init__(platform_id, encoding_id, 0)
        self._glyphs = glyphs

    def glyph_index(self, code_point: int) -> int | None:
        if 0 <= code_point < 256:
            gid = self._glyphs[code_point]
            return None if gid == 0 else gid
        return None

    def fill_bmp(self, out: list[int]) -> None:
        for cp, gid in enumerate(self._glyphs):
            if gid != 0 and out[cp] == -1:
                out[cp] = gid


class _CmapFormat4(_CmapSubtable):
    __slots__ = (
        "_data",
        "_end_codes",
        "_id_deltas",
        "_id_range_offsets",
        "_id_range_pos",
        "_seg_count",
        "_start_codes",
    )

    def __init__(
        self,
        platform_id: int,
        encoding_id: int,
        data: bytes,
        seg_count: int,
        end_codes: tuple[int, ...],
        start_codes: tuple[int, ...],
        id_deltas: tuple[int, ...],
        id_range_offsets: tuple[int, ...],
        id_range_pos: int,
    ) -> None:
        super().__init__(platform_id, encoding_id, 4)
        self._data = data
        self._seg_count = seg_count
        self._end_codes = end_codes
        self._start_codes = start_codes
        self._id_deltas = id_deltas
        self._id_range_offsets = id_range_offsets
        self._id_range_pos = id_range_pos

    def glyph_index(self, code_point: int) -> int | None:
        if code_point < 0 or code_point > 0xFFFF:
            return None
        idx = bisect.bisect_left(self._end_codes, code_point)
        if idx >= self._seg_count:
            return None
        start = self._start_codes[idx]
        if code_point < start:
            return None
        range_off = self._id_range_offsets[idx]
        if range_off == 0:
            return (code_point + self._id_deltas[idx]) & 0xFFFF
        if range_off == 0xFFFF:
            return None
        # `idRangeOffset` is relative to its own uint16 entry inside the subtable.
        glyph_pos = self._id_range_pos + idx * 2 + range_off + (code_point - start) * 2
        if glyph_pos + 2 > len(self._data):
            return None
        gid = struct.unpack_from(">H", self._data, glyph_pos)[0]
        if gid == 0:
            return None
        # OpenType-spec modular addition (differs intentionally from ttf-parser's i16 cast).
        return (gid + self._id_deltas[idx]) & 0xFFFF

    def fill_bmp(self, out: list[int]) -> None:
        data = self._data
        data_len = len(data)
        range_base = self._id_range_pos
        for idx in range(self._seg_count):
            start = self._start_codes[idx]
            end = self._end_codes[idx]
            if start > end:
                continue
            delta = self._id_deltas[idx]
            range_off = self._id_range_offsets[idx]
            if range_off == 0:
                for cp in range(start, end + 1):
                    if out[cp] == -1:
                        out[cp] = (cp + delta) & 0xFFFF
            elif range_off != 0xFFFF:
                base = range_base + idx * 2 + range_off
                for offset, cp in enumerate(range(start, end + 1)):
                    if out[cp] != -1:
                        continue
                    pos = base + offset * 2
                    if pos + 2 > data_len:
                        break
                    gid = (data[pos] << 8) | data[pos + 1]
                    if gid != 0:
                        out[cp] = (gid + delta) & 0xFFFF


class _CmapFormat6(_CmapSubtable):
    __slots__ = ("_first_code", "_glyphs")

    def __init__(
        self,
        platform_id: int,
        encoding_id: int,
        first_code: int,
        glyphs: tuple[int, ...],
    ) -> None:
        super().__init__(platform_id, encoding_id, 6)
        self._first_code = first_code
        self._glyphs = glyphs

    def glyph_index(self, code_point: int) -> int | None:
        idx = code_point - self._first_code
        if 0 <= idx < len(self._glyphs):
            return self._glyphs[idx]
        return None

    def fill_bmp(self, out: list[int]) -> None:
        first = self._first_code
        for i, gid in enumerate(self._glyphs):
            cp = first + i
            if cp > 0xFFFF:
                break
            if out[cp] == -1:
                out[cp] = gid


class _CmapFormat10(_CmapSubtable):
    __slots__ = ("_first_code", "_glyphs")

    def __init__(
        self,
        platform_id: int,
        encoding_id: int,
        first_code: int,
        glyphs: tuple[int, ...],
    ) -> None:
        super().__init__(platform_id, encoding_id, 10)
        self._first_code = first_code
        self._glyphs = glyphs

    def glyph_index(self, code_point: int) -> int | None:
        idx = code_point - self._first_code
        if 0 <= idx < len(self._glyphs):
            return self._glyphs[idx]
        return None

    def fill_bmp(self, out: list[int]) -> None:
        first = self._first_code
        if first > 0xFFFF:
            return
        limit = min(len(self._glyphs), 0x10000 - first)
        for i in range(limit):
            cp = first + i
            if out[cp] == -1:
                out[cp] = self._glyphs[i]


class _CmapFormat12Or13(_CmapSubtable):
    __slots__ = ("_constant", "_ends", "_glyphs", "_starts")

    def __init__(
        self,
        platform_id: int,
        encoding_id: int,
        starts: list[int],
        ends: list[int],
        glyphs: list[int],
        *,
        constant: bool,
    ) -> None:
        super().__init__(platform_id, encoding_id, 13 if constant else 12)
        self._starts = starts
        self._ends = ends
        self._glyphs = glyphs
        self._constant = constant

    def glyph_index(self, code_point: int) -> int | None:
        if self._constant:
            # Match `ttf_parser::cmap::format13` linear scan and immediate `None` on overflow.
            for start, end, base_gid in zip(self._starts, self._ends, self._glyphs, strict=True):
                if start <= code_point <= end:
                    return None if base_gid > 0xFFFF else base_gid
            return None
        idx = bisect.bisect_left(self._ends, code_point)
        if idx >= len(self._starts):
            return None
        start = self._starts[idx]
        if code_point < start:
            return None
        gid = self._glyphs[idx] + (code_point - start)
        if gid > 0xFFFF:
            return None
        return gid

    def fill_bmp(self, out: list[int]) -> None:
        if self._constant:
            blocked: list[int] = []
            for start, end, base_gid in zip(self._starts, self._ends, self._glyphs, strict=True):
                if start > 0xFFFF:
                    continue
                hi = min(end, 0xFFFF)
                if base_gid > 0xFFFF:
                    for cp in range(start, hi + 1):
                        if out[cp] == -1:
                            out[cp] = -2
                            blocked.append(cp)
                else:
                    for cp in range(start, hi + 1):
                        if out[cp] == -1:
                            out[cp] = base_gid
            for cp in blocked:
                out[cp] = -1
            return
        for start, end, base_gid in zip(self._starts, self._ends, self._glyphs, strict=True):
            if start > 0xFFFF:
                continue
            hi = min(end, 0xFFFF)
            for cp in range(start, hi + 1):
                if out[cp] != -1:
                    continue
                gid = base_gid + (cp - start)
                if gid <= 0xFFFF:
                    out[cp] = gid


def _parse_cmap_subtable(
    platform_id: int, encoding_id: int, raw: bytes, offset: int
) -> _CmapSubtable:
    if offset + 2 > len(raw):
        return _CmapSubtable(platform_id, encoding_id)
    fmt = struct.unpack_from(">H", raw, offset)[0]
    if fmt == 0:
        if offset + 6 > len(raw):
            return _CmapSubtable(platform_id, encoding_id)
        length = struct.unpack_from(">H", raw, offset + 2)[0]
        if length < 262 or offset + 262 > len(raw):
            return _CmapSubtable(platform_id, encoding_id)
        return _CmapFormat0(platform_id, encoding_id, raw[offset + 6 : offset + 262])
    if fmt == 4:
        if offset + 14 > len(raw):
            return _CmapSubtable(platform_id, encoding_id, 4)
        _length, _lang, seg_x2 = struct.unpack_from(">HHH", raw, offset + 2)
        seg_count = seg_x2 // 2
        sub = raw[offset:]
        # Ignore 16-bit `length` matching `xberg-ttf-parser` (`format4.rs`), which handles
        # large CJK format-4 subtables whose length overflows uint16.
        if seg_count == 0 or 16 + seg_count * 8 > len(sub):
            return _CmapSubtable(platform_id, encoding_id, 4)
        pos = 14
        end_codes = struct.unpack_from(f">{seg_count}H", sub, pos)
        pos += seg_count * 2 + 2  # skip reservedPad
        start_codes = struct.unpack_from(f">{seg_count}H", sub, pos)
        pos += seg_count * 2
        id_deltas = struct.unpack_from(f">{seg_count}h", sub, pos)
        pos += seg_count * 2
        id_range_pos = pos
        id_range_offsets = struct.unpack_from(f">{seg_count}H", sub, pos)
        return _CmapFormat4(
            platform_id,
            encoding_id,
            sub,
            seg_count,
            end_codes,
            start_codes,
            id_deltas,
            id_range_offsets,
            id_range_pos,
        )
    if fmt == 6:
        if offset + 10 > len(raw):
            return _CmapSubtable(platform_id, encoding_id)
        first_code, entry_count = struct.unpack_from(">HH", raw, offset + 6)
        if offset + 10 + entry_count * 2 > len(raw):
            return _CmapSubtable(platform_id, encoding_id)
        glyphs = struct.unpack_from(f">{entry_count}H", raw, offset + 10)
        return _CmapFormat6(platform_id, encoding_id, first_code, glyphs)
    if fmt == 10:
        if offset + 20 > len(raw):
            return _CmapSubtable(platform_id, encoding_id)
        first_code, num_chars = struct.unpack_from(">II", raw, offset + 12)
        if offset + 20 + num_chars * 2 > len(raw):
            return _CmapSubtable(platform_id, encoding_id)
        glyphs = struct.unpack_from(f">{num_chars}H", raw, offset + 20)
        return _CmapFormat10(platform_id, encoding_id, first_code, glyphs)
    if fmt in (12, 13):
        if offset + 16 > len(raw):
            return _CmapSubtable(platform_id, encoding_id)
        num_groups = struct.unpack_from(">I", raw, offset + 12)[0]
        if offset + 16 + num_groups * 12 > len(raw):
            return _CmapSubtable(platform_id, encoding_id)
        starts: list[int] = []
        ends: list[int] = []
        gids: list[int] = []
        for s, e, g in struct.iter_unpack(
            ">III", memoryview(raw)[offset + 16 : offset + 16 + num_groups * 12]
        ):
            starts.append(s)
            ends.append(e)
            gids.append(g)
        return _CmapFormat12Or13(
            platform_id, encoding_id, starts, ends, gids, constant=(fmt == 13)
        )
    return _CmapSubtable(platform_id, encoding_id)


class ParsedCmap:
    """Parsed `cmap` directory and subtables."""

    __slots__ = ("subtable_count", "unicode_subtables")

    def __init__(self, subtable_count: int, unicode_subtables: list[_CmapSubtable]) -> None:
        self.subtable_count = subtable_count
        self.unicode_subtables = unicode_subtables

    @classmethod
    def parse(cls, data: bytes) -> ParsedCmap | None:
        if len(data) < 4:
            return None
        _version, count = struct.unpack_from(">HH", data, 0)
        if 4 + count * 8 > len(data):
            return None
        unicode_subtables: list[_CmapSubtable] = []
        for i in range(count):
            pid, eid, offset = struct.unpack_from(">HHI", data, 4 + i * 8)
            if offset + 2 > len(data):
                break
            sub = _parse_cmap_subtable(pid, eid, data, offset)
            if sub.is_unicode():
                unicode_subtables.append(sub)
        return cls(count, unicode_subtables)

    def glyph_index(self, code_point: int) -> int | None:
        for sub in self.unicode_subtables:
            gid = sub.glyph_index(code_point)
            if gid is not None:
                return gid
        return None

    def bmp_glyph_ids(self) -> list[int]:
        """Return a 65,536-entry list mapping BMP code point -> glyph ID, or -1 if unmapped."""
        out = [-1] * 65536
        for sub in self.unicode_subtables:
            sub.fill_bmp(out)
        return out


class ParsedHmtx:
    """Parsed `hmtx` horizontal metrics table."""

    __slots__ = ("_bearings", "_data", "_metrics_count", "_num_glyphs")

    def __init__(
        self,
        data: bytes,
        metrics_count: int,
        num_glyphs: int,
        *,
        has_bearings: bool = True,
    ) -> None:
        self._data = data
        self._metrics_count = metrics_count
        self._num_glyphs = num_glyphs
        self._bearings = metrics_count * 4 if has_bearings else len(data)

    @classmethod
    def parse(cls, data: bytes, metrics_count: int, num_glyphs: int) -> ParsedHmtx | None:
        if metrics_count == 0 or len(data) < metrics_count * 4:
            return None
        has_bearings = True
        if num_glyphs > metrics_count:
            extra = (num_glyphs - metrics_count) * 2
            if len(data) < metrics_count * 4 + extra:
                # Match `ttf_parser::hmtx` `unwrap_or_default()` fallback on truncated bearings.
                has_bearings = False
        return cls(data, metrics_count, num_glyphs, has_bearings=has_bearings)

    def advance(self, glyph_id: int) -> int | None:
        if glyph_id < 0 or glyph_id >= self._num_glyphs:
            return None
        if glyph_id < self._metrics_count:
            return int(struct.unpack_from(">H", self._data, glyph_id * 4)[0])
        return int(struct.unpack_from(">H", self._data, (self._metrics_count - 1) * 4)[0])

    def side_bearing(self, glyph_id: int) -> int | None:
        if glyph_id < 0 or glyph_id >= self._num_glyphs:
            return None
        if glyph_id < self._metrics_count:
            return int(struct.unpack_from(">h", self._data, glyph_id * 4 + 2)[0])
        pos = self._bearings + (glyph_id - self._metrics_count) * 2
        if pos + 2 > len(self._data):
            return None
        return int(struct.unpack_from(">h", self._data, pos)[0])


@dataclass(frozen=True, slots=True)
class ParsedOs2:
    """Parsed `OS/2` fields used by `OpenTypeFont` and PDF `FontDescriptor`."""

    version: int
    fs_type: int
    fs_selection: int
    typo_ascender: int
    typo_descender: int
    win_ascender: int
    win_descender: int
    capital_height: int | None

    @classmethod
    def parse(cls, data: bytes) -> ParsedOs2 | None:
        if len(data) < 2:
            return None
        version = struct.unpack_from(">H", data, 0)[0]
        required = {0: 78, 1: 86, 2: 96, 3: 96, 4: 96, 5: 100}.get(version)
        if required is None or len(data) < required:
            return None
        fs_type = struct.unpack_from(">H", data, 8)[0]
        fs_selection = struct.unpack_from(">H", data, 62)[0]
        typo_ascender, typo_descender = struct.unpack_from(">hh", data, 68)
        win_ascent, win_descent_raw = struct.unpack_from(">hh", data, 74)
        win_descender = -32768 if win_descent_raw == -32768 else -win_descent_raw
        cap_height = struct.unpack_from(">h", data, 88)[0] if version >= 2 else None
        return cls(
            version=version,
            fs_type=fs_type,
            fs_selection=fs_selection,
            typo_ascender=typo_ascender,
            typo_descender=typo_descender,
            win_ascender=win_ascent,
            win_descender=win_descender,
            capital_height=cap_height,
        )

    @property
    def use_typo_metrics(self) -> bool:
        return self.version >= 4 and (self.fs_selection & 0x0080) != 0

    @property
    def is_italic(self) -> bool:
        return (self.fs_selection & 0x0001) != 0


@dataclass(frozen=True, slots=True)
class ParsedPost:
    """Parsed `post` table header fields."""

    italic_angle: float
    is_monospaced: bool

    @classmethod
    def parse(cls, data: bytes) -> ParsedPost | None:
        if len(data) < 32:
            return None
        version, fixed_angle = struct.unpack_from(">Ii", data, 0)
        if version not in _POST_VERSIONS:
            return None
        if version == 0x00020000:
            if len(data) < 34:
                return None
            num_glyphs = struct.unpack_from(">H", data, 32)[0]
            if len(data) < 34 + num_glyphs * 2:
                return None
        is_fixed_pitch = struct.unpack_from(">I", data, 12)[0]
        # Match `ttf_parser::Fixed::to_f32` precision (`i32 as f32 / 65536.0`).
        angle_f32 = struct.unpack(">f", struct.pack(">f", fixed_angle / 65536.0))[0]
        return cls(italic_angle=float(angle_f32), is_monospaced=(is_fixed_pitch != 0))


def _parse_names(data: bytes) -> list[NameRecord] | None:
    if len(data) < 6:
        return None
    fmt, count, string_offset = struct.unpack_from(">HHH", data, 0)
    if fmt not in (0, 1) or 6 + count * 12 > len(data) or string_offset > len(data):
        return None
    records: list[NameRecord] = []
    for i in range(count):
        pid, eid, lid, nid, length, offset = struct.unpack_from(">HHHHHH", data, 6 + i * 12)
        start = string_offset + offset
        end = start + length
        if end > len(data):
            break
        records.append(NameRecord(pid, eid, lid, nid, data[start:end]))
    return records


class ParsedFace:
    """Validated view of the eight retained OpenType metadata tables."""

    __slots__ = (
        "_hhea_ascender",
        "_hhea_descender",
        "_mac_style",
        "cmap",
        "global_bounding_box",
        "hmtx",
        "loca_is_long",
        "names",
        "number_of_glyphs",
        "os2",
        "post",
        "units_per_em",
    )

    def __init__(
        self,
        *,
        units_per_em: int,
        global_bounding_box: Rect,
        mac_style: int,
        loca_is_long: bool,
        hhea_ascender: int,
        hhea_descender: int,
        number_of_glyphs: int,
        cmap: ParsedCmap | None,
        hmtx: ParsedHmtx | None,
        os2: ParsedOs2 | None,
        post: ParsedPost | None,
        names: list[NameRecord],
    ) -> None:
        self.units_per_em = units_per_em
        self.global_bounding_box = global_bounding_box
        self._mac_style = mac_style
        self.loca_is_long = loca_is_long
        self._hhea_ascender = hhea_ascender
        self._hhea_descender = hhea_descender
        self.number_of_glyphs = number_of_glyphs
        self.cmap = cmap
        self.hmtx = hmtx
        self.os2 = os2
        self.post = post
        self.names = names

    @classmethod
    def from_raw_tables(cls, tables: list[bytes]) -> ParsedFace:
        """Parse `[head, hhea, maxp, cmap, hmtx, OS/2, post, name]`."""
        head, hhea, maxp, cmap_raw, hmtx_raw, os2_raw, post_raw, name_raw = tables
        if len(head) < 54:
            raise invalid("invalid required TrueType face metadata")
        units_per_em = struct.unpack_from(">H", head, 18)[0]
        x_min, y_min, x_max, y_max = struct.unpack_from(">hhhh", head, 36)
        mac_style = struct.unpack_from(">H", head, 44)[0]
        loca_fmt = struct.unpack_from(">h", head, 50)[0]
        if not (16 <= units_per_em <= 16384) or loca_fmt not in (0, 1):
            raise invalid("invalid required TrueType face metadata")

        if len(hhea) < 36:
            raise invalid("invalid required TrueType face metadata")
        hhea_ascender, hhea_descender = struct.unpack_from(">hh", hhea, 4)
        metrics_count = struct.unpack_from(">H", hhea, 34)[0]

        if len(maxp) < 6:
            raise invalid("invalid required TrueType face metadata")
        maxp_ver, num_glyphs = struct.unpack_from(">IH", maxp, 0)
        valid_maxp = (maxp_ver == 0x00005000 and len(maxp) >= 6) or (
            maxp_ver == 0x00010000 and len(maxp) >= 32
        )
        if not valid_maxp or num_glyphs == 0:
            raise invalid("invalid required TrueType face metadata")

        cmap = ParsedCmap.parse(cmap_raw)
        hmtx = ParsedHmtx.parse(hmtx_raw, metrics_count, num_glyphs)
        os2 = ParsedOs2.parse(os2_raw)
        post = ParsedPost.parse(post_raw)
        names = _parse_names(name_raw) or []
        return cls(
            units_per_em=units_per_em,
            global_bounding_box=Rect(x_min, y_min, x_max, y_max),
            mac_style=mac_style,
            loca_is_long=(loca_fmt == 1),
            hhea_ascender=hhea_ascender,
            hhea_descender=hhea_descender,
            number_of_glyphs=num_glyphs,
            cmap=cmap,
            hmtx=hmtx,
            os2=os2,
            post=post,
            names=names,
        )

    def glyph_index(self, character: str) -> int | None:
        if self.cmap is None:
            return None
        return self.cmap.glyph_index(ord(character))

    def glyph_hor_advance(self, glyph_id: int) -> int | None:
        if self.hmtx is None:
            return None
        return self.hmtx.advance(glyph_id)

    def glyph_hor_side_bearing(self, glyph_id: int) -> int | None:
        if self.hmtx is None:
            return None
        return self.hmtx.side_bearing(glyph_id)

    def ascender(self) -> int:
        if self.os2 is not None and self.os2.use_typo_metrics:
            return self.os2.typo_ascender
        if self._hhea_ascender != 0:
            return self._hhea_ascender
        if self.os2 is not None:
            if self.os2.typo_ascender != 0:
                return self.os2.typo_ascender
            return self.os2.win_ascender
        return 0

    def descender(self) -> int:
        if self.os2 is not None and self.os2.use_typo_metrics:
            return self.os2.typo_descender
        if self._hhea_descender != 0:
            return self._hhea_descender
        if self.os2 is not None:
            if self.os2.typo_descender != 0:
                return self.os2.typo_descender
            return self.os2.win_descender
        return 0

    def capital_height(self) -> int | None:
        if self.os2 is None:
            return None
        return self.os2.capital_height

    def is_monospaced(self) -> bool:
        return self.post.is_monospaced if self.post is not None else False

    def is_italic(self) -> bool:
        style_italic = (
            self.os2.is_italic if self.os2 is not None else (self._mac_style & 0x0002) != 0
        )
        return style_italic or self.italic_angle() != 0.0

    def italic_angle(self) -> float:
        return self.post.italic_angle if self.post is not None else 0.0
