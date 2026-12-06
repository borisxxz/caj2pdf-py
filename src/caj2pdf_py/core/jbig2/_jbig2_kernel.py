"""Numba-accelerated ITU-T T.88 MQ row decoders for template-2 generic & template-1 refinement.

Mirrors the exact state machine and error-reporting contract of `mq.py`,
`generic.py`, and `refinement.py` (ported from caj2pdf-rust, MIT licence).
Loaded lazily so module import and CLI inspect pay zero JIT startup cost.
"""

from __future__ import annotations

import sys

import numpy as np
from numba import njit  # type: ignore[import-untyped]

from .mq_standard import STANDARD_STATES

# PyInstaller frozen archives lack writable source-file locators for Numba disk cache.
_CACHE = not getattr(sys, "frozen", False)

QE_ARR = np.array([s[0] for s in STANDARD_STATES], dtype=np.int64)
NEXT_MPS_ARR = np.array([s[1] for s in STANDARD_STATES], dtype=np.uint8)
NEXT_LPS_ARR = np.array([s[2] for s in STANDARD_STATES], dtype=np.uint8)
SWITCH_MPS_ARR = np.array([1 if s[3] else 0 for s in STANDARD_STATES], dtype=np.uint8)

ERR_OK = 0
ERR_MISSING_TERMINATOR = 1
ERR_INVALID_MARKER = 2


@njit(cache=_CACHE, nogil=True)
def _mq_decode_one(
    data: np.ndarray,
    span_len: int,
    state_index: np.ndarray,
    mps_arr: np.ndarray,
    qe_arr: np.ndarray,
    next_mps_arr: np.ndarray,
    next_lps_arr: np.ndarray,
    switch_mps_arr: np.ndarray,
    context: int,
    bp: int,
    current_byte: int,
    interval: int,
    code: int,
    bit_counter: int,
    synth: int,
) -> tuple[int, int, int, int, int, int, int, int, int]:
    """Decode one MQ bit. Returns `(err, err_rel, bit, bp, cur, A, C, CT, synth)`."""
    idx = int(state_index[context])
    mps = int(mps_arr[context])
    qe = int(qe_arr[idx])
    narrowed = interval - qe
    interval = narrowed

    if (code >> 16) < qe:
        interval = qe
        if narrowed < qe:
            bit = mps
            new_idx = next_mps_arr[idx]
            new_mps = np.uint8(mps)
        else:
            bit = mps ^ 1
            new_idx = next_lps_arr[idx]
            new_mps = np.uint8(mps ^ int(switch_mps_arr[idx]))
    else:
        code = (code - (qe << 16)) & 0xFFFF_FFFF
        if narrowed >= 0x8000:
            bit = mps
            new_idx = np.uint8(idx)
            new_mps = np.uint8(mps)
        elif narrowed < qe:
            bit = mps ^ 1
            new_idx = next_lps_arr[idx]
            new_mps = np.uint8(mps ^ int(switch_mps_arr[idx]))
        else:
            bit = mps
            new_idx = next_mps_arr[idx]
            new_mps = np.uint8(mps)

    while interval < 0x8000:
        if bit_counter == 0:
            nxt = bp + 1
            if nxt >= span_len:
                return (
                    ERR_MISSING_TERMINATOR,
                    span_len,
                    0,
                    bp,
                    current_byte,
                    interval,
                    code,
                    bit_counter,
                    synth,
                )
            next_byte = int(data[nxt])
            if current_byte == 0xFF:
                if next_byte > 0x8F:
                    if next_byte != 0xAC or bp != span_len - 2:
                        return (
                            ERR_INVALID_MARKER,
                            nxt,
                            0,
                            bp,
                            current_byte,
                            interval,
                            code,
                            bit_counter,
                            synth,
                        )
                    synth += 1
                    code = (code + 0xFF00) & 0xFFFF_FFFF
                    bit_counter = 8
                else:
                    bp = nxt
                    current_byte = next_byte
                    code = (code + (next_byte << 9)) & 0xFFFF_FFFF
                    bit_counter = 7
            else:
                bp = nxt
                current_byte = next_byte
                code = (code + (next_byte << 8)) & 0xFFFF_FFFF
                bit_counter = 8
        interval <<= 1
        code = (code << 1) & 0xFFFF_FFFF
        bit_counter -= 1

    # Mutate context after renormalization, matching `mq.rs:256-257`.
    state_index[context] = new_idx
    mps_arr[context] = new_mps
    return (ERR_OK, 0, bit, bp, current_byte, interval, code, bit_counter, synth)


@njit(cache=_CACHE, nogil=True)
def decode_template2_row(
    data: np.ndarray,
    span_len: int,
    state_index: np.ndarray,
    mps_arr: np.ndarray,
    qe_arr: np.ndarray,
    next_mps_arr: np.ndarray,
    next_lps_arr: np.ndarray,
    switch_mps_arr: np.ndarray,
    context_base: int,
    prev2: np.ndarray,
    prev1: np.ndarray,
    curr: np.ndarray,
    width: int,
    bp: int,
    current_byte: int,
    interval: int,
    code: int,
    bit_counter: int,
    synth: int,
    symbols: int,
) -> tuple[int, int, int, int, int, int, int, int, int]:
    """Decode one packed template-2 row (adaptive pixel `(2, -1)`) into zeroed `curr`."""
    for x in range(width):
        cx = 0
        # Row y - 2: x - 1, x, x + 1
        if x > 0 and (prev2[(x - 1) >> 3] & (0x80 >> ((x - 1) & 7))) != 0:
            cx |= 1 << 9
        if (prev2[x >> 3] & (0x80 >> (x & 7))) != 0:
            cx |= 1 << 8
        if x + 1 < width and (prev2[(x + 1) >> 3] & (0x80 >> ((x + 1) & 7))) != 0:
            cx |= 1 << 7
        # Row y - 1: x - 2, x - 1, x, x + 1, x + 2 (AT)
        if x > 1 and (prev1[(x - 2) >> 3] & (0x80 >> ((x - 2) & 7))) != 0:
            cx |= 1 << 6
        if x > 0 and (prev1[(x - 1) >> 3] & (0x80 >> ((x - 1) & 7))) != 0:
            cx |= 1 << 5
        if (prev1[x >> 3] & (0x80 >> (x & 7))) != 0:
            cx |= 1 << 4
        if x + 1 < width and (prev1[(x + 1) >> 3] & (0x80 >> ((x + 1) & 7))) != 0:
            cx |= 1 << 3
        if x + 2 < width and (prev1[(x + 2) >> 3] & (0x80 >> ((x + 2) & 7))) != 0:
            cx |= 1 << 2
        # Row y: x - 2, x - 1
        if x > 1 and (curr[(x - 2) >> 3] & (0x80 >> ((x - 2) & 7))) != 0:
            cx |= 1 << 1
        if x > 0 and (curr[(x - 1) >> 3] & (0x80 >> ((x - 1) & 7))) != 0:
            cx |= 1

        err, err_rel, bit, bp, current_byte, interval, code, bit_counter, synth = _mq_decode_one(
            data,
            span_len,
            state_index,
            mps_arr,
            qe_arr,
            next_mps_arr,
            next_lps_arr,
            switch_mps_arr,
            context_base + cx,
            bp,
            current_byte,
            interval,
            code,
            bit_counter,
            synth,
        )
        if err != ERR_OK:
            return (err, err_rel, bp, current_byte, interval, code, bit_counter, synth, symbols)
        symbols += 1
        if bit != 0:
            curr[x >> 3] |= np.uint8(0x80 >> (x & 7))
    return (ERR_OK, 0, bp, current_byte, interval, code, bit_counter, synth, symbols)


@njit(cache=_CACHE, nogil=True)
def decode_template1_row(
    data: np.ndarray,
    span_len: int,
    state_index: np.ndarray,
    mps_arr: np.ndarray,
    qe_arr: np.ndarray,
    next_mps_arr: np.ndarray,
    next_lps_arr: np.ndarray,
    switch_mps_arr: np.ndarray,
    context_base: int,
    target_above: np.ndarray,
    target_curr: np.ndarray,
    target_width: int,
    ref_above: np.ndarray,
    has_ref_above: bool,
    ref_mid: np.ndarray,
    has_ref_mid: bool,
    ref_below: np.ndarray,
    has_ref_below: bool,
    ref_width: int,
    ref_dx: int,
    bp: int,
    current_byte: int,
    interval: int,
    code: int,
    bit_counter: int,
    synth: int,
    symbols: int,
) -> tuple[int, int, int, int, int, int, int, int, int]:
    """Decode one packed template-1 refinement row (T.88 Figure 13) into zeroed `target_curr`."""
    for x in range(target_width):
        cx = 0
        if x > 0 and (target_above[(x - 1) >> 3] & (0x80 >> ((x - 1) & 7))) != 0:
            cx |= 1 << 9
        if (target_above[x >> 3] & (0x80 >> (x & 7))) != 0:
            cx |= 1 << 8
        if x + 1 < target_width and (target_above[(x + 1) >> 3] & (0x80 >> ((x + 1) & 7))) != 0:
            cx |= 1 << 7
        if x > 0 and (target_curr[(x - 1) >> 3] & (0x80 >> ((x - 1) & 7))) != 0:
            cx |= 1 << 6

        rx = x - ref_dx
        if has_ref_above and 0 <= rx < ref_width:
            if (ref_above[rx >> 3] & (0x80 >> (rx & 7))) != 0:
                cx |= 1 << 5
        if has_ref_mid:
            rxl = rx - 1
            if 0 <= rxl < ref_width and (ref_mid[rxl >> 3] & (0x80 >> (rxl & 7))) != 0:
                cx |= 1 << 4
            if 0 <= rx < ref_width and (ref_mid[rx >> 3] & (0x80 >> (rx & 7))) != 0:
                cx |= 1 << 3
            rxr = rx + 1
            if 0 <= rxr < ref_width and (ref_mid[rxr >> 3] & (0x80 >> (rxr & 7))) != 0:
                cx |= 1 << 2
        if has_ref_below:
            if 0 <= rx < ref_width and (ref_below[rx >> 3] & (0x80 >> (rx & 7))) != 0:
                cx |= 1 << 1
            rxr = rx + 1
            if 0 <= rxr < ref_width and (ref_below[rxr >> 3] & (0x80 >> (rxr & 7))) != 0:
                cx |= 1

        err, err_rel, bit, bp, current_byte, interval, code, bit_counter, synth = _mq_decode_one(
            data,
            span_len,
            state_index,
            mps_arr,
            qe_arr,
            next_mps_arr,
            next_lps_arr,
            switch_mps_arr,
            context_base + cx,
            bp,
            current_byte,
            interval,
            code,
            bit_counter,
            synth,
        )
        if err != ERR_OK:
            return (err, err_rel, bp, current_byte, interval, code, bit_counter, synth, symbols)
        symbols += 1
        if bit != 0:
            target_curr[x >> 3] |= np.uint8(0x80 >> (x & 7))
    return (ERR_OK, 0, bp, current_byte, interval, code, bit_counter, synth, symbols)
