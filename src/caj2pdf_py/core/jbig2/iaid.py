"""ITU-T T.88 Annex A.3 fixed-length IAID symbol-ID arithmetic decoder.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/jbig2/iaid.rs` (MIT licence).
"""

from __future__ import annotations

import sys

from ..error import invalid
from .integer import BITMAP_BASE, BITMAP_CONTEXT_COUNT
from .mq import INVALID_CONTEXT, MqDecoder

IAID_BASE: int = BITMAP_BASE + BITMAP_CONTEXT_COUNT

EMPTY_SYMBOL_SET = "symbol count must be nonzero"
TOO_MANY_SYMBOLS = "symbol count exceeds the address space"
SYMBOL_ARRAY_LENGTH = "symbol array length differs from the declared count"
SYMBOL_OUT_OF_RANGE = "symbol ID is outside the symbol set"

_USIZE_BITS = 64 if sys.maxsize > 0xFFFF_FFFF else 32
_USIZE_MAX = (1 << _USIZE_BITS) - 1


def decode_iaid(decoder: MqDecoder, code_len: int) -> int:
    """Decode one raw `code_len`-bit IAID value (`iaid.rs:28-44`)."""
    if code_len < 0 or code_len >= _USIZE_BITS:
        raise decoder.at(INVALID_CONTEXT)
    ids = 1 << code_len
    last = IAID_BASE + (ids - 1)
    if last > _USIZE_MAX or decoder.context(last) is None:
        raise decoder.at(INVALID_CONTEXT)
    prev = 1
    for _ in range(code_len):
        bit = decoder.decode_bit(IAID_BASE + prev)
        prev = (prev << 1) | (1 if bit else 0)
    return prev - ids


def checked_symbol_index(symbol_id: int, symbol_count: int, available_symbols: int) -> int:
    """Validate a decoded IAID against `symbol_count` and `SBSYMS` length (`iaid.rs:56-69`)."""
    if symbol_count == 0:
        raise invalid(EMPTY_SYMBOL_SET)
    if symbol_count < 0 or symbol_count > _USIZE_MAX:
        raise invalid(TOO_MANY_SYMBOLS)
    if available_symbols != symbol_count:
        raise invalid(SYMBOL_ARRAY_LENGTH)
    if symbol_id < 0 or symbol_id >= symbol_count:
        raise invalid(SYMBOL_OUT_OF_RANGE)
    return symbol_id
