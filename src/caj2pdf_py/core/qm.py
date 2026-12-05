"""Reference arithmetic decoder for CAJ-family type-0 images.

A line-by-line port of caj2pdf-rust `crates/caj2pdf-core/src/qm.rs` and the
context bank in `arith.rs` (MIT licence).  It is deliberately plain Python:
it is the readable definition of the decoding rule, and the numba kernel in
`_jbig1_kernel.py` is checked against it.

Byte rule: every coded byte contributes eight bits.  The 0xFF branch of the
T.82 software convention is intentionally absent, because measured CAJ image
data is not byte-stuffed.

Errors follow the error model of `error.py`: the span checks of
arith.rs:102-116 run before the contexts are reset, and the decoder's own
errors are unlocated-`Malformed` errors placed at the next coded byte.
`DecodeError` is kept as an alias of `MalformedError`: every argument error
of the Rust decoder is `Error::invalid`, i.e. the `Malformed` kind.
"""

from __future__ import annotations

from collections.abc import Sequence

from .error import HNC8, U64_MAX, LimitExceededError, MalformedError, invalid, malformed
from .limits import Limits
from .qm_states import STANDARD_STATES

MASK32 = 0xFFFFFFFF
CONTEXT_COUNT = 1024
CONTROL_CONTEXT = 457
CONTEXT_STATE_BYTES = 2
"""Rust `size_of::<ContextState>()`: a u8 state index and a bool (arith.rs:13-17)."""

INVALID_CONTEXT = "invalid arithmetic context index or count"
OUTSIDE_SOURCE = "coded span is outside the source"
SYMBOL_COUNT = "decoded symbol count differs from the expected count"

StateTable = tuple[tuple[int, int, int, bool], ...]

DecodeError = MalformedError
"""The decoder's argument errors are `Malformed` errors in Rust, so this name is
an alias of `MalformedError` (kept for callers of the earlier API)."""


class ContextBank:
    """Arithmetic contexts: one probability state and one MPS bit each."""

    __slots__ = ("state_index", "mps")

    def __init__(self, count: int = CONTEXT_COUNT, limits: Limits | None = None) -> None:
        # The Rust bank accepts any nonempty count; the exactly-1024 check is
        # Type0Decoder::new's (jbig1.rs:353-358).  This decoder entry point has
        # no other place for it, so it is reported here as the Rust decoder does.
        if count != CONTEXT_COUNT:
            raise malformed(0, f"expected exactly {CONTEXT_COUNT} arithmetic contexts").within(HNC8)
        limits = Limits() if limits is None else limits
        limits.check_allocation(count * CONTEXT_STATE_BYTES)
        try:
            self.state_index = [0] * count
            self.mps = [False] * count
        except MemoryError:
            raise limits.allocation_refused(
                "arithmetic context bytes", count * CONTEXT_STATE_BYTES
            ) from None

    def reset(self) -> None:
        for index in range(len(self.state_index)):
            self.state_index[index] = 0
            self.mps[index] = False


class ArithmeticDecoder:
    """Decode decisions of one coded span; all register arithmetic wraps at 32 bits."""

    __slots__ = (
        "_data",
        "_offset",
        "_length",
        "_states",
        "contexts",
        "interval",
        "code",
        "bit_counter",
        "physical_bytes_consumed",
        "synthesized_inputs",
        "symbols_decoded",
    )

    def __init__(
        self,
        data: Sequence[int],
        offset: int,
        length: int,
        contexts: ContextBank,
        states: StateTable = STANDARD_STATES,
        limits: Limits | None = None,
    ) -> None:
        """Check the coded span (`check_span`, arith.rs:102-116), then reset the contexts.

        `offset` is both the index of the span's first byte in `data` and the
        offset its errors name, so `data` is addressed from source offset zero;
        a caller whose bytes start elsewhere re-bases the errors, as jbig1.py does.
        The errors are unlocated beyond their offset: the caller places them
        with `or_at`, as jbig1.rs:371-372 does.
        """
        if offset < 0 or length < 0:
            raise ValueError("offset and length must be nonnegative")
        limits = Limits() if limits is None else limits
        try:
            limits.check_input_size(length)
        except LimitExceededError as error:
            raise error.with_offset(offset) from None
        if offset + length > U64_MAX:
            raise invalid("coded span end overflows u64").with_offset(offset)
        if offset + length > len(data):
            raise invalid(OUTSIDE_SOURCE).with_offset(offset)
        self._data = data
        self._offset = offset
        self._length = length
        self._states = states
        self.contexts = contexts
        contexts.reset()
        self.interval = 0x10000
        self.code = 0
        self.bit_counter = 0
        self.physical_bytes_consumed = 0
        self.synthesized_inputs = 0
        self.symbols_decoded = 0
        # Three byte inputs build C = B0 << 24 | B1 << 16 | B2 << 8.
        self.byte_in()
        self.code = (self.code << 8) & MASK32
        self.byte_in()
        self.code = (self.code << 8) & MASK32
        self.byte_in()

    @property
    def input_offset(self) -> int:
        return self._offset + self.physical_bytes_consumed

    def _next_byte(self) -> int:
        """The next coded byte, or a virtual zero that does not advance."""
        if self.physical_bytes_consumed == self._length:
            self.synthesized_inputs += 1
            return 0
        byte = self._data[self._offset + self.physical_bytes_consumed]
        self.physical_bytes_consumed += 1
        return byte

    def byte_in(self) -> None:
        self.code = (self.code + (self._next_byte() << 8)) & MASK32
        self.bit_counter = 8

    def renormalize(self) -> None:
        while True:
            if self.bit_counter == 0:
                self.byte_in()
            self.interval <<= 1
            self.code = (self.code << 1) & MASK32
            self.bit_counter -= 1
            if self.interval >= 0x8000:
                break
        if self.bit_counter == 0:
            self.byte_in()

    def decode_symbol(self, context: int) -> bool:
        """Decode one decision for `context`; errors leave the stripe unusable."""
        if not 0 <= context < len(self.contexts.state_index):
            raise invalid(INVALID_CONTEXT).with_offset(self.input_offset)
        mps = self.contexts.mps[context]
        state = self._states[self.contexts.state_index[context]]
        qe = state[0]
        narrowed = self.interval - qe
        self.interval = narrowed
        if self.code >> 16 < narrowed:
            if narrowed < 0x8000:
                if narrowed < qe:  # the lower subinterval is exchanged to the LPS
                    self.contexts.state_index[context] = state[1]
                    self.contexts.mps[context] = mps ^ state[3]
                    bit = not mps
                else:
                    self.contexts.state_index[context] = state[2]
                    bit = mps
                self.renormalize()
            else:
                bit = mps
        else:
            self.code = (self.code - (narrowed << 16)) & MASK32
            self.interval = qe
            if narrowed >= qe:  # the upper subinterval is the LPS
                self.contexts.state_index[context] = state[1]
                self.contexts.mps[context] = mps ^ state[3]
                bit = not mps
            else:
                self.contexts.state_index[context] = state[2]
                bit = mps
            self.renormalize()
        self.symbols_decoded += 1
        return bit

    def finish(self, expected_symbols: int) -> None:
        """Check that exactly `expected_symbols` decisions were decoded."""
        if self.symbols_decoded != expected_symbols:
            raise invalid(SYMBOL_COUNT).with_offset(self.input_offset)
