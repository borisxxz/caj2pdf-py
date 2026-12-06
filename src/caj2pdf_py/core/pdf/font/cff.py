"""CFF outlines and CID-keyed subsetting (Adobe Technical Notes #5176 & #5177).

Ported from caj2pdf-rust `crates/caj2pdf-core/src/pdf/font/cff.rs` (MIT licence).
"""

from __future__ import annotations

import bisect
import struct
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ...error import U16_MAX, U32_MAX, invalid, limit
from ...iosrc import Cancellation, RangedSource
from ...limits import Limits
from .encoding import Characters

if TYPE_CHECKING:
    from . import OpenTypeFont

_MAX_FONT_DICTS = 256
_MAX_DICT_BYTES = 64 * 1024
_MAX_SUBR_DEPTH = 10
_MAX_STACK = 48
_MAX_CHARSTRING_BYTES = 256 * 1024
_SID_ADOBE = 391
_SID_IDENTITY = 392

_OP_CHARSTRINGS = 17
_OP_PRIVATE = 18
_OP_SUBRS = 19
_OP_CHARSTRING_TYPE = 1206
_OP_FONT_MATRIX = 1207
_OP_ROS = 1230
_OP_FD_ARRAY = 1236
_OP_FD_SELECT = 1237

# Rust `size_of::<(u16, u8)>()` is 4 bytes (aligned to 2).
_SIZE_OF_FD_RANGE = 4


@dataclass(frozen=True, slots=True)
class _Index:
    count: int = 0
    off_size: int = 0
    offsets: int = 0
    data: int = 0
    end: int = 0


@dataclass(frozen=True, slots=True)
class _FontDict:
    private: bytes
    subrs: _Index | None
    matrix: bytes


@dataclass(frozen=True, slots=True)
class _Entry:
    op: int
    start: int
    end: int
    values: list[int]


def _integer(token: bytes | memoryview) -> int:
    b0 = token[0]
    if 32 <= b0 <= 246:
        return b0 - 139
    if 247 <= b0 <= 250:
        return (b0 - 247) * 256 + token[1] + 108
    if 251 <= b0 <= 254:
        return -(b0 - 251) * 256 - token[1] - 108
    return int(struct.unpack_from(">h", token, 1)[0])


def _parse_dict(data: bytes) -> list[_Entry]:
    entries: list[_Entry] = []
    values: list[int] = []
    start = 0
    at = 0
    n = len(data)
    while at < n:
        b0 = data[at]
        if 32 <= b0 <= 246:
            size = 1
        elif 247 <= b0 <= 254:
            size = 2
        elif b0 == 28:
            size = 3
        elif b0 == 29:
            size = 5
        elif b0 == 30:
            # Real number nibbles until 0xF terminator.
            end_pos = -1
            for j in range(at + 1, n):
                byte = data[j]
                if (byte & 0x0F) == 0x0F or (byte >> 4) == 0x0F:
                    end_pos = j - (at + 1)
                    break
            if end_pos < 0:
                raise invalid("CFF real number is truncated")
            size = end_pos + 2
        elif b0 == 12:
            if at + 1 >= n:
                raise invalid("CFF DICT is truncated")
            op = 1200 + data[at + 1]
            entries.append(_Entry(op, start, at + 2, values))
            values = []
            at += 2
            start = at
            continue
        elif b0 <= 21:
            entries.append(_Entry(b0, start, at + 1, values))
            values = []
            at += 1
            start = at
            continue
        else:
            raise invalid("invalid CFF DICT byte")

        if at + size > n:
            raise invalid("CFF DICT is truncated")
        if len(values) == _MAX_STACK:
            raise invalid("CFF DICT has too many operands")
        if b0 == 29:
            values.append(int(struct.unpack_from(">i", data, at + 1)[0]))
        elif b0 == 30:
            values.append(0)
        else:
            values.append(_integer(data[at : at + size]))
        at += size

    if values:
        raise invalid("CFF DICT ends with operands")
    return entries


def _find(entries: list[_Entry], op: int) -> _Entry | None:
    for entry in entries:
        if entry.op == op:
            return entry
    return None


def _raw(entries: list[_Entry], data: bytes, op: int) -> bytes:
    entry = _find(entries, op)
    return data[entry.start : entry.end] if entry is not None else b""


def _operands(entry: _Entry, count: int) -> list[int]:
    if len(entry.values) != count:
        raise invalid("CFF DICT operator has the wrong operands")
    out: list[int] = []
    for val in entry.values:
        if val < 0:
            raise invalid("CFF DICT offset is negative")
        out.append(val)
    return out


def _bias(count: int) -> int:
    if count < 1240:
        return 107
    if count < 33900:
        return 1131
    return 32768


def _push_range(ranges: list[tuple[int, int]], glyph: int, fd: int) -> None:
    if not ranges or ranges[-1][1] != fd:
        ranges.append((glyph, fd))


class _Reader:
    __slots__ = ("bytes_read", "cancellation", "end", "limits", "source", "start")

    def __init__(
        self,
        source: RangedSource,
        limits: Limits,
        cancellation: Cancellation,
        start: int,
        end: int,
    ) -> None:
        self.source = source
        self.limits = limits
        self.cancellation = cancellation
        self.start = start
        self.end = end
        self.bytes_read = 0

    def read_bytes(self, offset: int, length: int, max_len: int) -> bytes:
        from . import read_chunked

        if length > max_len:
            raise limit("CFF structure bytes", max_len, length)
        if offset < self.start or offset + length > self.end:
            raise invalid("CFF structure is outside its table")
        self.limits.check_allocation(length)
        data = read_chunked(self.source, offset, length, self.limits, self.cancellation)
        self.bytes_read += length
        return data

    def index(self, offset: int) -> _Index:
        head = self.read_bytes(offset, 2, 2)
        count = struct.unpack(">H", head)[0]
        if count == 0:
            return _Index(end=offset + 2)
        off_size = self.read_bytes(offset + 2, 1, 1)[0]
        if not (1 <= off_size <= 4):
            raise invalid("invalid CFF INDEX offset size")
        offsets = offset + 3
        data = offsets + (count + 1) * off_size - 1
        idx = _Index(count=count, off_size=off_size, offsets=offsets, data=data, end=0)
        _, end = self.object_range(idx, count - 1)
        return _Index(count=count, off_size=off_size, offsets=offsets, data=data, end=end)

    def object_range(self, index: _Index, item: int) -> tuple[int, int]:
        if item < 0 or item >= index.count:
            raise invalid("CFF INDEX object is out of range")
        size = index.off_size
        at = index.offsets + item * size
        raw = self.read_bytes(at, 2 * size, 8)
        start = int.from_bytes(raw[:size], "big")
        end = int.from_bytes(raw[size:], "big")
        if start == 0 or start > end or index.data + end > self.end:
            raise invalid("invalid CFF INDEX offsets")
        return (index.data + start, index.data + end)

    def object_bytes(self, index: _Index, item: int, max_len: int) -> bytes:
        start, end = self.object_range(index, item)
        return self.read_bytes(start, end - start, max_len)

    def private(self, font_entries: list[_Entry]) -> tuple[bytes, _Index | None]:
        priv_entry = _find(font_entries, _OP_PRIVATE)
        if priv_entry is None:
            raise invalid("CFF font has no Private DICT")
        size, offset = _operands(priv_entry, 2)
        start = self.start + offset
        raw = self.read_bytes(start, size, _MAX_DICT_BYTES)
        entries = _parse_dict(raw)
        private = bytearray()
        subrs: _Index | None = None
        for entry in entries:
            if entry.op == _OP_SUBRS:
                (relative,) = _operands(entry, 1)
                subrs = self.index(start + relative)
            else:
                private.extend(raw[entry.start : entry.end])
        return (bytes(private), subrs)


class _SubrCache:
    __slots__ = ("bodies", "bytes")

    def __init__(self) -> None:
        self.bodies: dict[tuple[int | None, int], bytes] = {}
        self.bytes = 0


class Cff:
    """Parsed bounded structures of one CFF 1.0 table."""

    __slots__ = (
        "charstrings",
        "end",
        "fonts",
        "global_subrs",
        "matrix",
        "select",
        "select_firsts",
    )

    def __init__(
        self,
        *,
        end: int,
        global_subrs: _Index,
        charstrings: _Index,
        fonts: list[_FontDict],
        select: list[tuple[int, int]],
        matrix: bytes,
    ) -> None:
        self.end = end
        self.global_subrs = global_subrs
        self.charstrings = charstrings
        self.fonts = fonts
        self.select = select
        self.select_firsts = [first for first, _ in select]
        self.matrix = matrix

    @classmethod
    def read(
        cls,
        source: RangedSource,
        span: tuple[int, int],
        glyphs: int,
        limits: Limits,
        cancellation: Cancellation,
    ) -> Cff:
        offset, length = span
        reader = _Reader(source, limits, cancellation, offset, offset + length)
        header = reader.read_bytes(offset, 4, 4)
        if header[0] != 1 or header[2] < 4:
            raise invalid("unsupported CFF header")
        names = reader.index(offset + header[2])
        tops = reader.index(names.end)
        if tops.count != 1:
            raise invalid("a CFF table must hold exactly one font")
        strings = reader.index(tops.end)
        global_subrs = reader.index(strings.end)
        top_bytes = reader.object_bytes(tops, 0, _MAX_DICT_BYTES)
        top = _parse_dict(top_bytes)
        cs_type = _find(top, _OP_CHARSTRING_TYPE)
        if cs_type is not None and cs_type.values != [2]:
            raise invalid("only Type 2 CFF charstrings are supported")
        matrix = _raw(top, top_bytes, _OP_FONT_MATRIX)
        cs_entry = _find(top, _OP_CHARSTRINGS)
        if cs_entry is None:
            raise invalid("CFF font has no CharStrings")
        (cs_off,) = _operands(cs_entry, 1)
        charstrings = reader.index(offset + cs_off)
        if charstrings.count != glyphs:
            raise invalid("CFF CharStrings count differs from the glyph count")

        fonts: list[_FontDict] = []
        if _find(top, _OP_ROS) is not None:
            array_entry = _find(top, _OP_FD_ARRAY)
            select_entry = _find(top, _OP_FD_SELECT)
            if array_entry is None or select_entry is None:
                raise invalid("CID-keyed CFF needs an FDArray and FDSelect")
            (array_off,) = _operands(array_entry, 1)
            (select_off,) = _operands(select_entry, 1)
            array = reader.index(offset + array_off)
            for item in range(min(array.count, _MAX_FONT_DICTS)):
                raw_fd = reader.object_bytes(array, item, _MAX_DICT_BYTES)
                entries = _parse_dict(raw_fd)
                private, subrs = reader.private(entries)
                fd_matrix = _raw(entries, raw_fd, _OP_FONT_MATRIX)
                fonts.append(_FontDict(private=private, subrs=subrs, matrix=fd_matrix))
            at = offset + select_off
            fmt = reader.read_bytes(at, 1, 1)[0]
            ranges: list[tuple[int, int]] = []
            if fmt == 0:
                fds = reader.read_bytes(at + 1, glyphs, glyphs)
                limits.check_allocation(len(fds) * _SIZE_OF_FD_RANGE)
                for glyph, fd in enumerate(fds):
                    _push_range(ranges, glyph, fd)
                sentinel = glyphs
            elif fmt == 3:
                head = reader.read_bytes(at + 1, 2, 2)
                count = struct.unpack(">H", head)[0]
                raw_sel = reader.read_bytes(at + 3, 3 * count + 2, 3 * 65536 + 2)
                limits.check_allocation(count * _SIZE_OF_FD_RANGE)
                for i in range(count):
                    first, fd = struct.unpack_from(">HB", raw_sel, i * 3)
                    ranges.append((first, fd))
                sentinel = struct.unpack_from(">H", raw_sel, count * 3)[0]
            else:
                raise invalid("unsupported CFF FDSelect format")
            is_strictly_sorted = all(
                ranges[i][0] < ranges[i + 1][0] for i in range(len(ranges) - 1)
            )
            if (
                not ranges
                or ranges[0][0] != 0
                or not is_strictly_sorted
                or any(fd >= len(fonts) for _, fd in ranges)
                or sentinel != glyphs
            ):
                raise invalid("invalid CFF FDSelect")
            select = ranges
        else:
            private, subrs = reader.private(top)
            fonts.append(_FontDict(private=private, subrs=subrs, matrix=b""))
            select = [(0, 0)]

        return cls(
            end=offset + length,
            global_subrs=global_subrs,
            charstrings=charstrings,
            fonts=fonts,
            select=select,
            matrix=matrix,
        )

    def glyph(self, reader: _Reader, cache: _SubrCache, glyph_id: int) -> tuple[bytes, int]:
        """Desubroutinize `glyph_id` and return `(charstring_bytes, fd_index)`."""
        range_idx = bisect.bisect_right(self.select_firsts, glyph_id) - 1
        fd = self.select[range_idx][1]
        body = reader.object_bytes(self.charstrings, glyph_id, _MAX_CHARSTRING_BYTES)
        frames: list[list[object]] = [[body, 0]]
        out = bytearray()
        stack: list[tuple[int, int | None]] = []
        stems = 0
        executed = 0
        while True:
            frame_pair = frames[-1]
            frame: bytes = frame_pair[0]  # type: ignore[assignment]
            at: int = frame_pair[1]  # type: ignore[assignment]
            if at >= len(frame):
                raise invalid("CFF charstring ends without endchar or return")
            b0 = frame[at]
            if 32 <= b0 <= 246:
                size = 1
            elif 247 <= b0 <= 254:
                size = 2
            elif b0 == 28:
                size = 3
            elif b0 == 255:
                size = 5
            elif b0 == 12:
                size = 2
            elif b0 in (19, 20):
                mask_bits = stems + len(stack) // 2
                size = 1 + (mask_bits + 7) // 8
            else:
                size = 1

            if at + size > len(frame):
                raise invalid("CFF charstring is truncated")
            token = frame[at : at + size]
            frame_pair[1] = at + size
            executed += size
            if executed > _MAX_CHARSTRING_BYTES:
                raise limit("CFF charstring bytes", _MAX_CHARSTRING_BYTES, executed)

            if b0 == 28 or b0 >= 32:
                if len(stack) == _MAX_STACK:
                    raise invalid("CFF charstring argument stack overflows")
                val = None if b0 == 255 else _integer(token)
                stack.append((len(out), val))
                out.extend(token)
            elif b0 in (10, 29):
                if not stack:
                    raise invalid("CFF subroutine call has no number")
                start, value = stack.pop()
                if b0 == 10:
                    key: int | None = fd
                    subrs = self.fonts[fd].subrs
                else:
                    key = None
                    subrs = self.global_subrs
                if subrs is None:
                    raise invalid("CFF charstring calls missing subroutines")
                if value is None:
                    raise invalid("CFF subroutine number is not an integer")
                number = value + _bias(subrs.count)
                if number < 0 or number > U32_MAX:
                    raise invalid("CFF subroutine number is out of range")
                if len(frames) > _MAX_SUBR_DEPTH:
                    raise invalid("CFF subroutines nest too deeply")
                del out[start:]
                cache_key = (key, number)
                sub_body = cache.bodies.get(cache_key)
                if sub_body is None:
                    sub_body = reader.object_bytes(subrs, number, _MAX_CHARSTRING_BYTES)
                    cache.bytes += len(sub_body)
                    reader.limits.check_allocation(cache.bytes)
                    cache.bodies[cache_key] = sub_body
                frames.append([sub_body, 0])
            elif b0 == 11:
                if len(frames) == 1:
                    raise invalid("CFF charstring returns outside a subroutine")
                frames.pop()
            elif b0 == 14:
                if len(stack) >= 4:
                    raise invalid("CFF accented-character endchar is not supported")
                out.append(14)
                return (bytes(out), fd)
            elif b0 in (1, 3, 18, 23, 19, 20):
                stems += len(stack) // 2
                stack.clear()
                out.extend(token)
            elif b0 == 12:
                b1 = token[1]
                if b1 == 0 or 34 <= b1 <= 37:
                    stack.clear()
                    out.extend(token)
                else:
                    raise invalid("unsupported CFF charstring operator")
            elif b0 in (4, 5, 6, 7, 8, 21, 22, 24, 25, 26, 27, 30, 31):
                stack.clear()
                out.extend(token)
            else:
                raise invalid("invalid CFF charstring operator")


def _int5(out: bytearray, value: int) -> None:
    out.append(29)
    # Match Rust `(value as i32).to_be_bytes()` wrapping conversion.
    out.extend(struct.pack(">I", value & 0xFFFFFFFF))


def _offset_size(largest: int) -> int:
    if largest < 0x100:
        return 1
    if largest < 0x1_0000:
        return 2
    if largest < 0x100_0000:
        return 3
    return 4


def _index_head(out: bytearray, lengths: list[int]) -> None:
    out.extend(struct.pack(">H", len(lengths)))
    if not lengths:
        return
    size = _offset_size(sum(lengths) + 1)
    out.append(size)
    offset = 1
    out.extend(offset.to_bytes(size, "big"))
    for length in lengths:
        offset += length
        out.extend(offset.to_bytes(size, "big"))


def _write_index(out: bytearray, items: list[bytes]) -> None:
    _index_head(out, [len(item) for item in items])
    for item in items:
        out.extend(item)


def _index_length(lengths: list[int]) -> int:
    if not lengths:
        return 2
    total = sum(lengths)
    size = _offset_size(total + 1)
    return 3 + (len(lengths) + 1) * size + total


class CffSubset:
    """Assembled CID-keyed CFF subset stored in three contiguous parts."""

    __slots__ = ("charstrings", "head", "tail")

    def __init__(self, head: bytes, charstrings: bytes, tail: bytes) -> None:
        self.head = head
        self.charstrings = charstrings
        self.tail = tail

    @classmethod
    def build(
        cls,
        cff: Cff,
        name: str,
        charstrings: bytes,
        lengths: list[int],
        fds: list[int],
        cids: list[int],
    ) -> CffSubset:
        used: list[int] = []
        used_pos: dict[int, int] = {}
        ranges: list[tuple[int, int]] = []
        for glyph, fd in enumerate(fds):
            idx = used_pos.get(fd)
            if idx is None:
                idx = len(used)
                used.append(fd)
                used_pos[fd] = idx
            _push_range(ranges, glyph, idx)
        cid_count = (max(cids) if cids else 0) + 1

        head = bytearray((1, 0, 4, 4))
        _write_index(head, [name.encode("ascii")])

        def top_dict(charset_at: int, select_at: int, cs_at: int, array_at: int) -> bytes:
            top = bytearray()
            for val in (_SID_ADOBE, _SID_IDENTITY, 0):
                _int5(top, val)
            top.extend((12, 30))
            top.extend(cff.matrix)
            _int5(top, cid_count)
            top.extend((12, 34))
            _int5(top, charset_at)
            top.append(15)
            _int5(top, select_at)
            top.extend((12, 37))
            _int5(top, cs_at)
            top.append(_OP_CHARSTRINGS)
            _int5(top, array_at)
            top.extend((12, 36))
            return bytes(top)

        strings = bytearray()
        _write_index(strings, [b"Adobe", b"Identity"])
        charset = bytearray((0,))
        for cid in cids[1:]:
            charset.extend(struct.pack(">H", cid))
        select = bytearray((3,))
        select.extend(struct.pack(">H", len(ranges)))
        for first, fd in ranges:
            select.extend(struct.pack(">HB", first, fd))
        select.extend(struct.pack(">H", len(cids)))

        def font_dict(fd_obj: _FontDict, private_at: int) -> bytes:
            buf = bytearray(fd_obj.matrix)
            _int5(buf, len(fd_obj.private))
            _int5(buf, private_at)
            buf.append(_OP_PRIVATE)
            return bytes(buf)

        top_length = len(top_dict(0, 0, 0, 0))
        charset_at = len(head) + _index_length([top_length]) + len(strings) + 2
        select_at = charset_at + len(charset)
        cs_at = select_at + len(select)
        array_at = cs_at + _index_length(lengths)
        dict_lengths = [len(font_dict(cff.fonts[fd], 0)) for fd in used]
        private_at = array_at + _index_length(dict_lengths)
        dicts: list[bytes] = []
        for fd in used:
            fd_obj = cff.fonts[fd]
            dicts.append(font_dict(fd_obj, private_at))
            private_at += len(fd_obj.private)

        _write_index(head, [top_dict(charset_at, select_at, cs_at, array_at)])
        head.extend(strings)
        _write_index(head, [])
        head.extend(charset)
        head.extend(select)
        _index_head(head, lengths)

        tail = bytearray()
        _write_index(tail, dicts)
        for fd in used:
            tail.extend(cff.fonts[fd].private)
        return cls(bytes(head), charstrings, bytes(tail))

    def parts(self) -> tuple[bytes, bytes, bytes]:
        return (self.head, self.charstrings, self.tail)

    def length(self) -> int:
        return len(self.head) + len(self.charstrings) + len(self.tail)


def plan_cff(
    font: OpenTypeFont,
    cff: Cff,
    used: Characters,
    max_length: int,
    limits: Limits,
    cancellation: Cancellation,
) -> CffSubset:
    """Build a bounded CID-keyed CFF subset of the characters marked in `used`."""
    from .subset import too_long

    if used.count() >= U16_MAX:
        raise invalid("CFF subset exceeds 65535 glyphs including .notdef")
    glyphs: list[tuple[int, int]] = [(0, 0)]
    glyphs.extend(font.used_glyphs(used, limits))
    name = font.postscript_name()
    reader = _Reader(font.source, limits, cancellation, 0, cff.end)
    cache = _SubrCache()
    charstrings = bytearray()
    lengths: list[int] = []
    fds: list[int] = []
    for glyph_id, _cid in glyphs:
        charstring, fd = cff.glyph(reader, cache, glyph_id)
        new_len = len(charstrings) + len(charstring)
        too_long(new_len, max_length)
        limits.check_allocation(cache.bytes + new_len)
        charstrings.extend(charstring)
        lengths.append(len(charstring))
        fds.append(fd)
    font.subset_bytes_read += reader.bytes_read
    cids = [cid for _, cid in glyphs]
    subset = CffSubset.build(cff, name, bytes(charstrings), lengths, fds, cids)
    too_long(subset.length(), max_length)
    return subset


__all__ = ["Cff", "CffSubset", "plan_cff"]
