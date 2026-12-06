"""Test-only ITU-T T.88 MQ arithmetic encoder for JBIG2 unit tests.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/test_support/arith_encoder.rs`
(MIT licence).  Maintains the exact lower bound of the coding interval as a bit
vector so any decision sequence encodes cleanly without carry-stack bugs.
"""

from __future__ import annotations

from caj2pdf_py.core.jbig2.mq_standard import STANDARD_STATES

_BANDS: tuple[tuple[int, int], ...] = (
    (2, 0),
    (4, 4),
    (6, 20),
    (8, 84),
    (12, 340),
    (32, 4436),
)


def _add_bits(bits: list[int], value: int, fraction_bits: int, shift: int) -> None:
    top = fraction_bits + shift
    if len(bits) < top:
        bits.extend([0] * (top - len(bits)))
    for j in range(32):
        if (value & (1 << j)) == 0:
            continue
        index = top - 1 - j
        while True:
            bits[index] += 1
            if bits[index] < 2:
                break
            bits[index] = 0
            index -= 1


def _truncated(bits: list[int], count: int) -> tuple[list[int], bool]:
    head = list(bits)
    if len(head) < count:
        head.extend([0] * (count - len(head)))
    return head[:count], any(b != 0 for b in head[count:])


def _increment(bits: list[int]) -> None:
    for i in range(len(bits) - 1, -1, -1):
        if bits[i] == 0:
            bits[i] = 1
            return
        bits[i] = 0
    raise AssertionError("code value overflowed unit interval")


def _decrement(bits: list[int]) -> None:
    for i in range(len(bits) - 1, -1, -1):
        if bits[i] == 1:
            bits[i] = 0
            return
        bits[i] = 1
    raise AssertionError("code value underflowed unit interval")


def _pack(bits: list[int], *, mq: bool, fill: int) -> bytearray:
    out = bytearray()
    at = 0
    while at < len(bits):
        width = 7 if (mq and out and out[-1] == 0xFF) else 8
        byte = 0
        for _ in range(width):
            bit = bits[at] if at < len(bits) else fill
            byte = (byte << 1) | bit
            at += 1
        out.append(byte)
    return out


class MqEncoder:
    """Exact interval encoder for standard T.88 Table E.1 MQ streams."""

    def __init__(self) -> None:
        self._contexts: dict[int, tuple[int, bool]] = {}
        self._low: list[int] = []
        self._interval: int = 0x8000
        self._shift: int = 0
        self.decisions: int = 0

    def encode(self, context: int, bit: bool) -> None:
        idx, mps = self._contexts.get(context, (0, False))
        qe, next_mps, next_lps, switch = STANDARD_STATES[idx]
        narrowed = self._interval - qe
        lower_is_mps = narrowed < qe
        if (bit == mps) == lower_is_mps:
            self._interval = qe
        else:
            _add_bits(self._low, qe, 15, self._shift)
            self._interval = narrowed
        renormalized = self._interval < 0x8000
        if bit != mps:
            self._contexts[context] = (next_lps, mps ^ switch)
        elif renormalized:
            self._contexts[context] = (next_mps, mps)
        while self._interval < 0x8000:
            self._interval <<= 1
            self._shift += 1
        self.decisions += 1

    def integer(self, base: int, value: int | None) -> None:
        prev = 1

        def put(bit: bool) -> None:
            nonlocal prev
            self.encode(base + prev, bit)
            nxt = (prev << 1) | (1 if bit else 0)
            prev = nxt if prev < 256 else ((nxt & 511) | 256)

        if value is None:
            for bit in (True, False, False, False):
                put(bit)
            return
        magnitude = abs(value)
        band = 0
        for i, (_, start) in enumerate(_BANDS):
            if magnitude >= start:
                band = i
        put(value < 0)
        for _ in range(band):
            put(True)
        if band < len(_BANDS) - 1:
            put(False)
        width, start = _BANDS[band]
        payload = magnitude - start
        for shift in range(width - 1, -1, -1):
            put(((payload >> shift) & 1) != 0)

    def iaid(self, base: int, code_len: int, symbol_id: int) -> None:
        prev = 1
        for shift in range(code_len - 1, -1, -1):
            bit = ((symbol_id >> shift) & 1) != 0
            self.encode(base + prev, bit)
            prev = (prev << 1) | (1 if bit else 0)

    def template2(self, base: int, rows: list[list[bool]]) -> None:
        offsets = (
            (-1, -2),
            (0, -2),
            (1, -2),
            (-2, -1),
            (-1, -1),
            (0, -1),
            (1, -1),
            (2, -1),
            (-2, 0),
            (-1, 0),
        )
        height = len(rows)
        for y, row in enumerate(rows):
            width = len(row)
            for x, bit in enumerate(row):
                cx = 0
                for dx, dy in offsets:
                    px, py = x + dx, y + dy
                    p = 1 if (0 <= py < height and 0 <= px < width and rows[py][px]) else 0
                    cx = (cx << 1) | p
                self.encode(base + cx, bit)

    def template1(
        self,
        base: int,
        target: list[list[bool]],
        reference: list[list[bool]],
        delta: tuple[int, int] = (0, 0),
    ) -> None:
        dx, dy = delta
        th = len(target)
        rh = len(reference)

        def px(grid: list[list[bool]], gh: int, x: int, y: int) -> int:
            if 0 <= y < gh and 0 <= x < len(grid[y]) and grid[y][x]:
                return 1
            return 0

        for y, row in enumerate(target):
            for x, bit in enumerate(row):
                rx, ry = x - dx, y - dy
                bits = (
                    px(target, th, x - 1, y - 1),
                    px(target, th, x, y - 1),
                    px(target, th, x + 1, y - 1),
                    px(target, th, x - 1, y),
                    px(reference, rh, rx, ry - 1),
                    px(reference, rh, rx - 1, ry),
                    px(reference, rh, rx, ry),
                    px(reference, rh, rx + 1, ry),
                    px(reference, rh, rx, ry + 1),
                    px(reference, rh, rx + 1, ry + 1),
                )
                cx = 0
                for b in bits:
                    cx = (cx << 1) | b
                self.encode(base + cx, bit)

    def finish_data(self) -> bytes:
        count = self._shift + 1
        bits, rest = _truncated(self._low, count)
        if not rest and any(bits):
            _decrement(bits)
        out = _pack(bits, mq=True, fill=1)
        while out:
            after_ff = len(out) >= 2 and out[-2] == 0xFF
            if out[-1] == 0xFF or (after_ff and out[-1] == 0x7F):
                out.pop()
            else:
                break
        return bytes(out)

    def finish(self) -> bytes:
        return self.finish_data() + b"\xff\xac"

    def finish_zero_padded(self) -> bytes:
        bits, rest = _truncated(self._low, self._shift + 1)
        if rest:
            _increment(bits)
        out = _pack(bits, mq=True, fill=0)
        while out and out[-1] == 0:
            out.pop()
        return bytes(out)
