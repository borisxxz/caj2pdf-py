"""ITU-T T.88 Annex E MQ arithmetic decoder and adaptive context bank.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/jbig2/mq.rs` and
`crates/caj2pdf-core/src/arith.rs` (MIT licence).

`MqContextBank` stores `state_index` and `mps` in fixed-size `bytearray`
buffers so pure-Python scalar indexing stays fast while Numba kernels in
`_jbig2_kernel.py` can attach zero-copy writable `uint8` NumPy views.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..error import U64_MAX, Caj2pdfError, LimitExceededError, invalid, malformed
from ..iosrc import Payload
from ..jbig1 import CodedSpan
from ..limits import Limits
from .mq_standard import MQ_STATE_COUNT, STANDARD_STATES

MASK32 = 0xFFFF_FFFF
CONTEXT_STATE_BYTES = 2

MISSING_TERMINATOR = "MQ coding unit lacks its terminal marker"
INVALID_MARKER = "invalid MQ marker following 0xFF"
INVALID_CONTEXT = "invalid arithmetic context index or count"
OUTSIDE_SOURCE = "coded span is outside the source"
SYMBOL_COUNT = "decoded symbol count differs from the expected count"

# Flat tuples speed up scalar decode_bit in CPython.
_QE: tuple[int, ...] = tuple(s[0] for s in STANDARD_STATES)
_NEXT_MPS: tuple[int, ...] = tuple(s[1] for s in STANDARD_STATES)
_NEXT_LPS: tuple[int, ...] = tuple(s[2] for s in STANDARD_STATES)
_SWITCH_MPS: tuple[int, ...] = tuple(1 if s[3] else 0 for s in STANDARD_STATES)


@dataclass(frozen=True)
class MqContextState:
    """One context's probability state index (0..46) and MPS bit."""

    state_index: int = 0
    mps: bool = False


class MqContextBank:
    """Nonempty bounded bank of adaptive MQ contexts (`arith.rs:22-72`)."""

    __slots__ = ("state_index", "mps", "_length")

    def __init__(self, count: int, limits: Limits | None = None) -> None:
        if count <= 0:
            raise invalid(INVALID_CONTEXT)
        byte_cost = count * CONTEXT_STATE_BYTES
        if byte_cost > U64_MAX:
            raise invalid(INVALID_CONTEXT)
        resolved = Limits() if limits is None else limits
        resolved.check_allocation(byte_cost)
        try:
            self.state_index = bytearray(count)
            self.mps = bytearray(count)
        except MemoryError:
            raise resolved.allocation_refused("arithmetic context bytes", byte_cost) from None
        self._length = count

    def __len__(self) -> int:
        return self._length

    def reset(self) -> None:
        """Reset every context to state 0 with MPS 0."""
        zeros = bytes(self._length)
        self.state_index[:] = zeros
        self.mps[:] = zeros

    def get(self, index: int) -> MqContextState | None:
        if index < 0 or index >= self._length:
            return None
        return MqContextState(self.state_index[index], bool(self.mps[index]))


@dataclass(frozen=True)
class MqSnapshot:
    """Read-only register and progress snapshot (`arith.rs:87-98`)."""

    interval: int
    code: int
    bit_counter: int
    input_offset: int
    synthesized_inputs: int
    symbols_decoded: int


def check_span(span: CodedSpan, payload: Payload, limits: Limits) -> bytes:
    """Validate `span` against `limits` and `payload`, returning its bytes (`arith.rs:102-116`)."""
    if span.offset < 0 or span.length < 0:
        raise invalid("coded span end overflows u64").with_offset(max(0, span.offset))
    try:
        limits.check_input_size(span.length)
    except LimitExceededError as error:
        raise error.with_offset(span.offset) from None
    if span.offset + span.length > U64_MAX:
        raise invalid("coded span end overflows u64").with_offset(span.offset)
    data = payload.get(span.offset, span.length)
    if data is None:
        raise invalid(OUTSIDE_SOURCE).with_offset(span.offset)
    return data


class MqDecoder:
    """Decoder of one ITU-T T.88 Annex E MQ arithmetic substream (`mq.rs:48-260`).

    Contexts keep their prior state on construction; the caller resets them as
    required by the surrounding T.88 coding procedure.
    """

    __slots__ = (
        "data",
        "span",
        "contexts",
        "bp",
        "current_byte",
        "symbols_decoded",
        "synthesized_inputs",
        "interval",
        "code",
        "bit_counter",
    )

    def __init__(
        self,
        payload: Payload,
        span: CodedSpan,
        contexts: MqContextBank,
        limits: Limits | None = None,
    ) -> None:
        resolved = Limits() if limits is None else limits
        if span.length < 2:
            raise invalid("MQ coded span lacks two terminal bytes").with_offset(
                max(0, span.offset)
            )
        data = check_span(span, payload, resolved)
        self.data = data
        self.span = span
        self.contexts = contexts
        self.bp = 0
        self.current_byte = 0
        self.symbols_decoded = 0
        self.synthesized_inputs = 0
        self.interval = 0x8000
        self.code = 0
        self.bit_counter = 0

        self.current_byte = self._read_byte(0)
        self.code = (self.current_byte << 16) & MASK32
        self._byte_in()
        self.code = (self.code << 7) & MASK32
        self.bit_counter -= 7

    def context(self, index: int) -> MqContextState | None:
        return self.contexts.get(index)

    def context_count(self) -> int:
        return len(self.contexts)

    def at(self, reason: str) -> Caj2pdfError:
        return invalid(reason).with_offset(self.span.offset + self.bp)

    def snapshot(self) -> MqSnapshot:
        return MqSnapshot(
            interval=self.interval,
            code=self.code,
            bit_counter=self.bit_counter,
            input_offset=self.span.offset + self.bp,
            synthesized_inputs=self.synthesized_inputs,
            symbols_decoded=self.symbols_decoded,
        )

    def _read_byte(self, relative: int) -> int:
        if relative >= self.span.length:
            raise malformed(self.span.offset + self.span.length, MISSING_TERMINATOR)
        return self.data[relative]

    def _byte_in(self) -> None:
        nxt = self.bp + 1
        next_byte = self._read_byte(nxt)
        if self.current_byte == 0xFF:
            if next_byte > 0x8F:
                if next_byte != 0xAC or self.bp != self.span.length - 2:
                    raise malformed(self.span.offset + nxt, INVALID_MARKER)
                self.synthesized_inputs += 1
                self.code = (self.code + 0xFF00) & MASK32
                self.bit_counter = 8
            else:
                self.bp = nxt
                self.current_byte = next_byte
                self.code = (self.code + (next_byte << 9)) & MASK32
                self.bit_counter = 7
        else:
            self.bp = nxt
            self.current_byte = next_byte
            self.code = (self.code + (next_byte << 8)) & MASK32
            self.bit_counter = 8

    def _renormalize(self) -> None:
        while self.interval < 0x8000:
            if self.bit_counter == 0:
                self._byte_in()
            self.interval <<= 1
            self.code = (self.code << 1) & MASK32
            self.bit_counter -= 1

    def decode_bit(self, context: int) -> bool:
        """Decode one MQ decision for `context` (`mq.rs:98-105, 203-259`)."""
        states = self.contexts.state_index
        if context < 0 or context >= len(states):
            raise self.at(INVALID_CONTEXT)
        mps_buf = self.contexts.mps
        idx = states[context]
        mps = mps_buf[context]
        qe = _QE[idx]
        narrowed = self.interval - qe
        self.interval = narrowed

        if (self.code >> 16) < qe:
            self.interval = qe
            if narrowed < qe:
                bit = mps
                new_idx = _NEXT_MPS[idx]
                new_mps = mps
            else:
                bit = mps ^ 1
                new_idx = _NEXT_LPS[idx]
                new_mps = mps ^ _SWITCH_MPS[idx]
        else:
            self.code = (self.code - (qe << 16)) & MASK32
            if narrowed >= 0x8000:
                bit = mps
                new_idx = idx
                new_mps = mps
            elif narrowed < qe:
                bit = mps ^ 1
                new_idx = _NEXT_LPS[idx]
                new_mps = mps ^ _SWITCH_MPS[idx]
            else:
                bit = mps
                new_idx = _NEXT_MPS[idx]
                new_mps = mps

        # Renormalize before mutating context state, matching `mq.rs:256-257`.
        if self.interval < 0x8000:
            self._renormalize()
        states[context] = new_idx
        mps_buf[context] = new_mps
        self.symbols_decoded += 1
        return bool(bit)

    def finish(self, expected_symbols: int) -> MqSnapshot:
        """Verify `expected_symbols` and the exact `FF AC` terminal pair (`mq.rs:127-147`)."""
        if self.symbols_decoded != expected_symbols:
            raise self.at(SYMBOL_COUNT)
        tail = self.span.length - 2
        first = self._read_byte(tail)
        second = self._read_byte(tail + 1)
        if first != 0xFF:
            raise malformed(self.span.offset + tail, MISSING_TERMINATOR)
        if second != 0xAC:
            raise malformed(self.span.offset + tail + 1, INVALID_MARKER)
        return self.snapshot()


__all__ = [
    "CONTEXT_STATE_BYTES",
    "INVALID_CONTEXT",
    "INVALID_MARKER",
    "MISSING_TERMINATOR",
    "MQ_STATE_COUNT",
    "OUTSIDE_SOURCE",
    "STANDARD_STATES",
    "SYMBOL_COUNT",
    "CodedSpan",
    "MqContextBank",
    "MqContextState",
    "MqDecoder",
    "MqSnapshot",
    "check_span",
]
