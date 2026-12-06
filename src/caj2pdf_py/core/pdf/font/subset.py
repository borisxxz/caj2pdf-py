"""TrueType glyph subsetting and unified `FontProgram` dispatch.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/pdf/font/subset.rs` (MIT licence).
"""

from __future__ import annotations

import hashlib
import struct
from dataclasses import dataclass
from enum import Enum, auto
from typing import TYPE_CHECKING, Protocol

from ...error import U32_MAX, invalid, limit
from ...iosrc import Cancellation
from ...limits import Limits
from .encoding import Characters
from .tables import ParsedFace

if TYPE_CHECKING:
    from . import OpenTypeFont
    from .cff import CffSubset
    from .full import FullFont

_GLYF = 0
_LOCA = 1

_ARG_1_AND_2_ARE_WORDS = 0x0001
_WE_HAVE_A_SCALE = 0x0008
_MORE_COMPONENTS = 0x0020
_WE_HAVE_AN_X_AND_Y_SCALE = 0x0040
_WE_HAVE_A_TWO_BY_TWO = 0x0080

# Rust `size_of::<Glyph>()`: `source: u16` (2) + pad (2) + `offset: u32` (4) + `length: u32` (4).
_SIZE_OF_GLYPH = 12
_CHECKSUM_MAGIC = 0xB1B0AFBA


def next_multiple_of_4(value: int) -> int:
    return (value + 3) & ~3


def too_long(length: int, max_length: int) -> None:
    ceiling = min(max_length, U32_MAX)
    if length > ceiling:
        raise limit("font subset program bytes", ceiling, length)


class SubsetOutput(Protocol):
    """Receives planned font program bytes in sequential order."""

    def put(self, data: bytes) -> None: ...


class Measure:
    """Length and big-endian uint32 table checksum, zero-padded to 4 bytes."""

    __slots__ = ("length", "sum")

    def __init__(self) -> None:
        self.length = 0
        self.sum = 0

    def add(self, data: bytes | bytearray | memoryview) -> None:
        view = memoryview(data)
        pos = 0
        n = len(view)
        while (self.length & 3) != 0 and pos < n:
            self._byte(view[pos])
            pos += 1
        words = (n - pos) // 4
        if words > 0:
            word_sum = sum(struct.unpack_from(f">{words}I", view, pos))
            self.sum = (self.sum + word_sum) & 0xFFFFFFFF
            pos += words * 4
            self.length += words * 4
        while pos < n:
            self._byte(view[pos])
            pos += 1

    def _byte(self, byte: int) -> None:
        shift = 24 - 8 * (self.length & 3)
        self.sum = (self.sum + (byte << shift)) & 0xFFFFFFFF
        self.length += 1

    def padding(self) -> int:
        return next_multiple_of_4(self.length) - self.length

    def put(self, data: bytes) -> None:
        self.add(data)


@dataclass(slots=True)
class _Glyph:
    source: int
    offset: int = 0
    length: int = 0


class _TableKind(Enum):
    COPY = auto()
    GLYF = auto()
    HEAD = auto()
    HHEA = auto()
    HMTX = auto()
    LOCA = auto()
    MAXP = auto()


class SubsetPlan:
    """Measured glyph list and table layout for one TrueType subset."""

    __slots__ = ("glyphs", "map", "tables")

    def __init__(
        self,
        glyphs: list[_Glyph],
        glyph_map: list[int],
        tables: list[tuple[bytes, _TableKind, int, Measure]],
    ) -> None:
        self.glyphs = glyphs
        self.map = glyph_map
        self.tables = tables

    def length(self) -> int:
        directory = 12 + 16 * len(self.tables)
        return directory + sum(next_multiple_of_4(m.length) for _, _, _, m in self.tables)

    def glyph(self, face: ParsedFace, character: str) -> int:
        gid = face.glyph_index(character)
        if gid is None or gid >= len(self.map):
            return 0
        return self.map[gid]


class FontProgram:
    """A planned TrueType subset, CID-keyed CFF subset, or complete TrueType font."""

    __slots__ = ("cff", "full", "truetype")

    def __init__(
        self,
        *,
        truetype: SubsetPlan | None = None,
        cff: CffSubset | None = None,
        full: FullFont | None = None,
    ) -> None:
        self.truetype = truetype
        self.cff = cff
        self.full = full

    @classmethod
    def from_truetype(cls, plan: SubsetPlan) -> FontProgram:
        return cls(truetype=plan)

    @classmethod
    def from_cff(cls, subset: CffSubset) -> FontProgram:
        return cls(cff=subset)

    @classmethod
    def from_full(cls, full: FullFont) -> FontProgram:
        return cls(full=full)

    def length(self) -> int:
        if self.truetype is not None:
            return self.truetype.length()
        if self.cff is not None:
            return self.cff.length()
        assert self.full is not None
        return self.full.length()

    def name(self, postscript: str) -> str:
        """PDF font name with deterministic 6-letter SHA-256 subset tag."""
        if self.full is not None:
            return postscript
        digest = hashlib.sha256(postscript.encode("utf-8"))
        if self.truetype is not None:
            for tag, _, _, measure in self.truetype.tables:
                digest.update(tag)
                digest.update(struct.pack(">QI", measure.length, measure.sum))
        else:
            assert self.cff is not None
            for part in self.cff.parts():
                digest.update(part)
        tag_str = "".join(chr(ord("A") + (b % 26)) for b in digest.digest()[:6])
        return f"{tag_str}+{postscript}"


def _is_composite(data: bytes | bytearray) -> bool:
    return len(data) >= 2 and (data[0] & 0x80) != 0


def _rewrite_components(data: bytearray, remap: object) -> None:
    """Walk composite glyph component records in place, remapping each glyph ID."""
    from collections.abc import Callable

    fn: Callable[[int], int] = remap  # type: ignore[assignment]
    at = 10
    n = len(data)
    while True:
        if at + 4 > n:
            raise invalid("composite glyph component is truncated")
        flags, source_gid = struct.unpack_from(">HH", data, at)
        target_gid = fn(source_gid)
        struct.pack_into(">H", data, at + 2, target_gid)
        at += 4 + (4 if (flags & _ARG_1_AND_2_ARE_WORDS) != 0 else 2)
        if (flags & _WE_HAVE_A_SCALE) != 0:
            at += 2
        elif (flags & _WE_HAVE_AN_X_AND_Y_SCALE) != 0:
            at += 4
        elif (flags & _WE_HAVE_A_TWO_BY_TWO) != 0:
            at += 8
        if at > n:
            raise invalid("composite glyph component is truncated")
        if (flags & _MORE_COMPONENTS) == 0:
            return


def _read_glyph_data(
    font: OpenTypeFont,
    glyph: _Glyph,
    limits: Limits,
    cancellation: Cancellation,
) -> bytearray:
    length = glyph.length
    if length > 0:
        limits.check_allocation(length)
    glyf_off, _ = font.outline_span(_GLYF)
    return bytearray(font.fetch(glyf_off + glyph.offset, length, limits, cancellation))


def _emit_table(
    font: OpenTypeFont,
    kind: _TableKind,
    slot: int,
    plan: SubsetPlan,
    adjustment: int,
    output: SubsetOutput,
    limits: Limits,
    cancellation: Cancellation,
) -> None:
    from . import CHANGED

    count = len(plan.glyphs)
    if kind is _TableKind.COPY:
        offset, length = font.outline_span(slot)
        done = 0
        while done < length:
            size = min(length - done, limits.io_chunk_bytes)
            limits.check_allocation(size)
            output.put(font.fetch(offset + done, size, limits, cancellation))
            done += size
        return
    if kind is _TableKind.GLYF:
        glyph_map = plan.map

        def _remap_write(source_gid: int) -> int:
            target = glyph_map[source_gid] if source_gid < len(glyph_map) else 0
            if target == 0 and source_gid != 0:
                raise invalid(CHANGED)
            return target

        for glyph in plan.glyphs:
            data = _read_glyph_data(font, glyph, limits, cancellation)
            if _is_composite(data):
                _rewrite_components(data, _remap_write)
            output.put(bytes(data))
            pad = next_multiple_of_4(glyph.length) - glyph.length
            if pad:
                output.put(b"\x00" * pad)
        return
    if kind is _TableKind.LOCA:
        buf = bytearray(4 * (count + 1))
        offset = 0
        struct.pack_into(">I", buf, 0, 0)
        for i, glyph in enumerate(plan.glyphs, start=1):
            offset += next_multiple_of_4(glyph.length)
            struct.pack_into(">I", buf, i * 4, offset)
        output.put(bytes(buf))
        return
    if kind is _TableKind.HMTX:
        face = font.face()
        buf = bytearray(4 * count)
        for i, glyph in enumerate(plan.glyphs):
            advance = face.glyph_hor_advance(glyph.source) or 0
            bearing = face.glyph_hor_side_bearing(glyph.source) or 0
            struct.pack_into(">Hh", buf, i * 4, advance, bearing)
        output.put(bytes(buf))
        return

    if kind is _TableKind.HEAD:
        source_idx, length, field, value = 0, 54, 50, 1
    elif kind is _TableKind.HHEA:
        source_idx, length, field, value = 1, 36, 34, count
    else:
        source_idx, length, field, value = 2, 32, 4, count
    raw = bytearray(length)
    src = font.tables[source_idx]
    avail = min(len(src), length)
    raw[:avail] = src[:avail]
    struct.pack_into(">H", raw, field, value)
    if kind is _TableKind.HEAD:
        struct.pack_into(">I", raw, 8, adjustment)
    output.put(bytes(raw))


def plan_subset(
    font: OpenTypeFont,
    used: Characters,
    max_length: int,
    limits: Limits,
    cancellation: Cancellation,
) -> SubsetPlan:
    """Plan a TrueType subset of the characters marked in `used`."""
    from . import OUTLINE_TAGS

    face = font.face()
    count = face.number_of_glyphs
    is_long = face.loca_is_long
    entry = 4 if is_long else 2
    loca_off, loca_len = font.outline_span(_LOCA)
    _, glyf_len = font.outline_span(_GLYF)
    if loca_len < (count + 1) * entry:
        raise invalid("TrueType glyph locations are truncated")
    limits.check_allocation(count * (2 + _SIZE_OF_GLYPH))
    glyph_map = [0] * count
    glyphs: list[_Glyph] = [_Glyph(source=0)]

    def add_glyph(source_gid: int) -> int:
        if source_gid != 0 and glyph_map[source_gid] == 0:
            glyph_map[source_gid] = len(glyphs)
            glyphs.append(_Glyph(source=source_gid))
        return glyph_map[source_gid]

    for gid, _cid in font.used_glyphs(used, limits):
        add_glyph(gid)

    glyf_measure = Measure()
    total = 0
    index = 0

    def _remap_plan(source_gid: int) -> int:
        if source_gid >= count:
            raise invalid("composite glyph references an invalid glyph")
        return add_glyph(source_gid)

    while index < len(glyphs):
        g = glyphs[index]
        at = loca_off + g.source * entry
        loc_bytes = font.fetch(at, 2 * entry, limits, cancellation)
        if is_long:
            start, end = struct.unpack(">II", loc_bytes)
        else:
            s16, e16 = struct.unpack(">HH", loc_bytes)
            start, end = s16 * 2, e16 * 2
        if start > end or end > glyf_len:
            raise invalid("invalid TrueType glyph location")
        g_len = end - start
        total += next_multiple_of_4(g_len)
        too_long(total, max_length)
        g.offset = start
        g.length = g_len
        data = _read_glyph_data(font, g, limits, cancellation)
        if _is_composite(data):
            _rewrite_components(data, _remap_plan)
        glyf_measure.add(data)
        pad = glyf_measure.padding()
        if pad:
            glyf_measure.add(b"\x00" * pad)
        index += 1

    tables: list[tuple[bytes, _TableKind, int, Measure]] = []
    for slot in range(2, len(OUTLINE_TAGS)):
        if font.outlines[slot] is not None:
            tables.append((OUTLINE_TAGS[slot], _TableKind.COPY, slot, Measure()))
    tables.extend(
        [
            (b"glyf", _TableKind.GLYF, 0, Measure()),
            (b"head", _TableKind.HEAD, 0, Measure()),
            (b"hhea", _TableKind.HHEA, 0, Measure()),
            (b"hmtx", _TableKind.HMTX, 0, Measure()),
            (b"loca", _TableKind.LOCA, 0, Measure()),
            (b"maxp", _TableKind.MAXP, 0, Measure()),
        ]
    )
    tables.sort(key=lambda item: item[0])

    glyphs_bytes = 4 * len(glyphs)
    for _, kind, slot, _ in tables:
        if kind is _TableKind.COPY:
            total += next_multiple_of_4(font.outline_span(slot)[1])
        elif kind is _TableKind.HEAD:
            total += 56
        elif kind is _TableKind.HHEA:
            total += 36
        elif kind is _TableKind.HMTX:
            total += glyphs_bytes
        elif kind is _TableKind.LOCA:
            total += glyphs_bytes + 4
        elif kind is _TableKind.MAXP:
            total += 32
    too_long(total + 12 + 16 * len(tables), max_length)

    plan = SubsetPlan(glyphs, glyph_map, tables)
    for idx, (tag, kind, slot, _) in enumerate(plan.tables):
        if kind is _TableKind.GLYF:
            plan.tables[idx] = (tag, kind, slot, glyf_measure)
            continue
        measure = Measure()
        _emit_table(font, kind, slot, plan, 0, measure, limits, cancellation)
        plan.tables[idx] = (tag, kind, slot, measure)
    return plan


def write_subset(
    font: OpenTypeFont,
    plan: SubsetPlan,
    output: SubsetOutput,
    limits: Limits,
    cancellation: Cancellation,
) -> None:
    """Write the planned TrueType subset program to `output`."""
    count = len(plan.tables)
    selector = count.bit_length() - 1
    search_range = 16 << selector
    range_shift = 16 * count - search_range
    header = bytearray(12 + 16 * count)
    struct.pack_into(">IHHHH", header, 0, 0x00010000, count, search_range, selector, range_shift)
    offset = len(header)
    total_sum = 0
    for idx, (tag, _, _, measure) in enumerate(plan.tables):
        at = 12 + idx * 16
        header[at : at + 4] = tag
        struct.pack_into(">III", header, at + 4, measure.sum, offset, measure.length)
        offset += next_multiple_of_4(measure.length)
        total_sum = (total_sum + measure.sum) & 0xFFFFFFFF

    dir_measure = Measure()
    dir_measure.add(header)
    adjustment = (_CHECKSUM_MAGIC - ((total_sum + dir_measure.sum) & 0xFFFFFFFF)) & 0xFFFFFFFF
    output.put(bytes(header))
    for _, kind, slot, measure in plan.tables:
        _emit_table(font, kind, slot, plan, adjustment, output, limits, cancellation)
        pad = measure.padding()
        if pad:
            output.put(b"\x00" * pad)


__all__ = [
    "FontProgram",
    "Measure",
    "SubsetOutput",
    "SubsetPlan",
    "next_multiple_of_4",
    "plan_subset",
    "too_long",
    "write_subset",
]
