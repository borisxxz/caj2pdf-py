"""numba kernel for type-0 row decoding (both per-row streaming and full-image).

The kernel mirrors `qm.py` and `jbig1.py` register for register.  Tests check
that it and the plain-Python reference produce identical rows, byte counts,
synthesized-byte counts and symbol counts.
"""

from __future__ import annotations

import sys

import numpy as np
from numba import njit

MASK32 = 0xFFFFFFFF
# PyInstaller frozen archives lack writable source-file locators for Numba disk cache.
_CACHE = not getattr(sys, "frozen", False)


@njit(cache=_CACHE, nogil=True, inline="always")
def _byte_in(coded, pos, code, synth):
    # Beyond the coded end the input is a virtual zero: nothing is added and
    # the position does not advance, while synthesized_inputs increments.
    if pos < coded.shape[0]:
        code = (code + (np.int64(coded[pos]) << 8)) & MASK32
        pos += 1
    else:
        synth += 1
    return pos, code, synth


@njit(cache=_CACHE, nogil=True, inline="always")
def _renormalize(coded, pos, interval, code, counter, synth):
    while True:
        if counter == 0:
            pos, code, synth = _byte_in(coded, pos, code, synth)
            counter = 8
        interval <<= 1
        code = (code << 1) & MASK32
        counter -= 1
        if interval >= 0x8000:
            break
    if counter == 0:
        pos, code, synth = _byte_in(coded, pos, code, synth)
        counter = 8
    return pos, interval, code, counter, synth


@njit(cache=_CACHE, nogil=True, inline="always")
def _decode_symbol(
    coded, cx, state_index, mps, qe, nlps, nmps, sw, pos, interval, code, counter, synth
):
    si = state_index[cx]
    m = np.int64(mps[cx])
    q = qe[si]
    narrowed = interval - q
    interval = narrowed
    if (code >> 16) < narrowed:
        if narrowed < 0x8000:
            if narrowed < q:
                state_index[cx] = nlps[si]
                mps[cx] = np.uint8(m ^ sw[si])
                bit = 1 - m
            else:
                state_index[cx] = nmps[si]
                bit = m
            pos, interval, code, counter, synth = _renormalize(
                coded, pos, interval, code, counter, synth
            )
        else:
            bit = m
    else:
        code = (code - (narrowed << 16)) & MASK32
        interval = q
        if narrowed >= q:
            state_index[cx] = nlps[si]
            mps[cx] = np.uint8(m ^ sw[si])
            bit = 1 - m
        else:
            state_index[cx] = nmps[si]
            bit = m
        pos, interval, code, counter, synth = _renormalize(
            coded, pos, interval, code, counter, synth
        )
    return bit, pos, interval, code, counter, synth


@njit(cache=_CACHE, nogil=True, inline="always")
def _pixel(row, width, x):
    if x < 0 or x >= width:
        return 0
    return np.int64((row[x >> 3] >> (7 - (x & 7))) & 1)


@njit(cache=_CACHE, nogil=True, inline="always")
def _context(previous_two, previous, current, width, x):
    # Current x-2..x-1, previous x-2..x+2, previous-two x-1..x+1, MSB first.
    cx = _pixel(current, width, x - 2)
    cx = (cx << 1) | _pixel(current, width, x - 1)
    cx = (cx << 1) | _pixel(previous, width, x - 2)
    cx = (cx << 1) | _pixel(previous, width, x - 1)
    cx = (cx << 1) | _pixel(previous, width, x)
    cx = (cx << 1) | _pixel(previous, width, x + 1)
    cx = (cx << 1) | _pixel(previous, width, x + 2)
    cx = (cx << 1) | _pixel(previous_two, width, x - 1)
    cx = (cx << 1) | _pixel(previous_two, width, x)
    cx = (cx << 1) | _pixel(previous_two, width, x + 1)
    return cx


@njit(cache=_CACHE, nogil=True)
def init_registers(coded):
    """Initialize `(pos, interval, code, counter, synth)` with three byte inputs."""
    pos = 0
    interval = 0x10000
    code = np.int64(0)
    synth = 0
    pos, code, synth = _byte_in(coded, pos, code, synth)
    code = (code << 8) & MASK32
    pos, code, synth = _byte_in(coded, pos, code, synth)
    code = (code << 8) & MASK32
    pos, code, synth = _byte_in(coded, pos, code, synth)
    counter = 8
    return pos, interval, code, counter, synth


@njit(cache=_CACHE, nogil=True)
def decode_one_row(
    coded,
    width,
    state_index,
    mps,
    previous_two,
    previous,
    current,
    qe,
    nlps,
    nmps,
    sw,
    pos,
    interval,
    code,
    counter,
    synth,
    symbols,
):
    """Decode a single display-order row into `current` (`(width + 31) // 32 * 4` bytes)."""
    current[:] = 0
    copy_previous, pos, interval, code, counter, synth = _decode_symbol(
        coded, 457, state_index, mps, qe, nlps, nmps, sw, pos, interval, code, counter, synth
    )
    symbols += 1
    if copy_previous:
        current[:] = previous[:]
    else:
        for x in range(width):
            cx = _context(previous_two, previous, current, width, x)
            bit, pos, interval, code, counter, synth = _decode_symbol(
                coded, cx, state_index, mps, qe, nlps, nmps, sw, pos, interval, code, counter, synth
            )
            symbols += 1
            if bit:
                current[x >> 3] |= np.uint8(0x80 >> (x & 7))
    return pos, interval, code, counter, synth, symbols
