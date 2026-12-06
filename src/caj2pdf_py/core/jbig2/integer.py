"""ITU-T T.88 Annex A.2 non-IAID arithmetic integer decoder and context layout.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/jbig2/integer.rs` (MIT licence).
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum

from ..error import limit
from .mq import INVALID_CONTEXT, MqDecoder

CONTEXTS_PER_PROCEDURE: int = 512
INTEGER_CONTEXT_COUNT: int = 13 * CONTEXTS_PER_PROCEDURE
BITMAP_BASE: int = INTEGER_CONTEXT_COUNT
BITMAP_CONTEXT_COUNT: int = 1024
MAX_DECISIONS: int = 38

_BANDS: tuple[tuple[int, int], ...] = (
    (2, 0),
    (4, 4),
    (6, 20),
    (8, 84),
    (12, 340),
    (32, 4436),
)


class IntegerProcedure(IntEnum):
    """The thirteen T.88 Annex A.2 integer procedures (`integer.rs:37-51`)."""

    IAAI = 0
    IADH = 1
    IADS = 2
    IADT = 3
    IADW = 4
    IAEX = 5
    IAFS = 6
    IAIT = 7
    IARDH = 8
    IARDW = 9
    IARDX = 10
    IARDY = 11
    IARI = 12

    def base(self) -> int:
        return int(self) * CONTEXTS_PER_PROCEDURE


@dataclass(frozen=True)
class IntegerValue:
    """Decoded signed integer or distinct negative-zero out-of-band marker."""

    value: int | None  # `None` denotes OOB

    @property
    def is_oob(self) -> bool:
        return self.value is None

    @staticmethod
    def signed(val: int) -> IntegerValue:
        return IntegerValue(val)

    @staticmethod
    def oob() -> IntegerValue:
        return IntegerValue(None)


OUT_OF_BAND = IntegerValue(None)


def _take(decoder: MqDecoder, base: int, prev: int, decisions: int) -> tuple[bool, int, int]:
    context = base + prev
    if decisions >= MAX_DECISIONS:
        raise limit("T.88 integer decisions", MAX_DECISIONS, decisions + 1)
    bit = decoder.decode_bit(context)
    decisions += 1
    nxt = (prev << 1) | (1 if bit else 0)
    prev = nxt if prev < 256 else ((nxt & 511) | 256)
    return bit, prev, decisions


def decode_integer(decoder: MqDecoder, procedure: IntegerProcedure) -> IntegerValue:
    """Decode one T.88 Annex A.2 integer on `decoder` (`integer.rs:98-131`)."""
    if decoder.context(INTEGER_CONTEXT_COUNT - 1) is None:
        raise decoder.at(INVALID_CONTEXT)
    base = procedure.base()
    prev = 1
    decisions = 0
    negative, prev, decisions = _take(decoder, base, prev, decisions)
    band = 0
    while band < len(_BANDS) - 1:
        cont, prev, decisions = _take(decoder, base, prev, decisions)
        if not cont:
            break
        band += 1
    payload_bits, band_base = _BANDS[band]
    payload = 0
    for _ in range(payload_bits):
        bit, prev, decisions = _take(decoder, base, prev, decisions)
        payload = (payload << 1) | (1 if bit else 0)
    magnitude = band_base + payload
    if negative and magnitude == 0:
        return OUT_OF_BAND
    return IntegerValue(-magnitude if negative else magnitude)
