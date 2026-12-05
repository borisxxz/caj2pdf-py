"""Bounded exact-length zlib inflation for HN/C8 text and application-info frames.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/hnc8/inflate.rs` (MIT licence).
"""

from __future__ import annotations

import zlib
from dataclasses import dataclass

TEXT_DECODER_RESERVATION_BYTES = 128 * 1024
"""Working reservation the reference backend needs for its decoder state (`text.rs:23`)."""


class InflateFault(Exception):
    """An inflate failure at an offset relative to the frame (`inflate.rs:34-50`).

    `kind` is `"invalid"`, `"excess"`, `"end_mismatch"`, or `"stalled"`.
    """

    def __init__(self, kind: str, relative: int) -> None:
        super().__init__(kind)
        self.kind = kind
        self.relative = relative


@dataclass(frozen=True)
class Inflated:
    """What one `ExactInflate.step` produced (`inflate.rs:20-32`)."""

    before_in: int
    before_out: int
    produced: int
    ended: bool


class ExactInflate:
    """One zlib stream of declared compressed and decoded lengths (`inflate.rs:15-151`)."""

    def __init__(self, offset: int, compressed: int, decoded: int) -> None:
        self._decompressor = zlib.decompressobj()
        self.offset = offset
        self.compressed = compressed
        self.decoded = decoded
        self.total_in = 0
        self.total_out = 0
        self._fetched = 0
        self._buffered = 0
        self._used = 0

    def position(self) -> int:
        """The source offset of the next undecoded input byte."""
        return self.offset + self.total_in

    def next_read(self, capacity: int) -> tuple[int, int] | None:
        """Source `(offset, length)` to fill `input_buffer` when buffered input is used up."""
        if self._used < self._buffered or self._fetched == self.compressed:
            return None
        at = self.offset + self._fetched
        length = min(self.compressed - self._fetched, capacity)
        self._fetched += length
        self._buffered = length
        self._used = 0
        return at, length

    def writable(self, capacity: int) -> int:
        """Output window length leaving one sentinel byte past the declared length."""
        return min(self.decoded - self.total_out + 1, capacity)

    def step(
        self, input_buffer: bytearray, output_buffer: bytearray, writable: int
    ) -> Inflated:
        """Inflate buffered input into `output_buffer[:writable]` (`inflate.rs:83-107`)."""
        if writable <= 0:
            raise ValueError("writable must be at least 1 (zlib treats 0 as unbounded)")
        before_in = self.total_in
        before_out = self.total_out
        data = bytes(input_buffer[self._used : self._buffered])
        try:
            produced = self._decompressor.decompress(data, writable)
        except zlib.error:
            raise InflateFault("invalid", before_in) from None

        if self._decompressor.eof:
            leftover = self._decompressor.unused_data
        else:
            leftover = self._decompressor.unconsumed_tail
        consumed = len(data) - len(leftover)
        self._used += consumed
        self.total_in += consumed
        self.total_out += len(produced)
        output_buffer[: len(produced)] = produced
        return Inflated(before_in, before_out, len(produced), self._decompressor.eof)

    def check_length(self, step: Inflated) -> None:
        """Refuse output past the declared decoded length (`inflate.rs:109-115`)."""
        if self.total_out > self.decoded:
            raise InflateFault("excess", step.before_in)

    def finished(self, step: Inflated) -> bool:
        """Whether the stream ended, matching both declared lengths (`inflate.rs:117-133`)."""
        if step.ended:
            if self.total_in != self.compressed or self.total_out != self.decoded:
                raise InflateFault("end_mismatch", self.total_in)
            return True
        if self.total_in == step.before_in and self.total_out == step.before_out:
            raise InflateFault("stalled", step.before_in)
        return False


__all__ = [
    "TEXT_DECODER_RESERVATION_BYTES",
    "ExactInflate",
    "InflateFault",
    "Inflated",
]
