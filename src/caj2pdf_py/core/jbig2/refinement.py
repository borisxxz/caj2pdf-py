"""Bounded ITU-T T.88 template-1 generic refinement bitmap decoder.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/jbig2/refinement.rs` (MIT licence).
Uses a lazy-loaded Numba kernel (`_jbig2_kernel.py`) by default while checking
cancellation before every row; `use_numba=False` runs the pure-Python loop.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..error import (
    U32_MAX,
    U64_MAX,
    UnsupportedFormatError,
    cancelled,
    invalid,
    limit,
    malformed,
)
from ..iosrc import NEVER_CANCEL, Cancellation
from ..limits import Limits
from .framing import SymbolDescriptor
from .generic import _load_kernel
from .integer import BITMAP_BASE
from .mq import INVALID_MARKER, MISSING_TERMINATOR, MqDecoder, MqSnapshot

CONTEXT_COUNT = 1024


def _unsupported(reason: str) -> UnsupportedFormatError:
    return UnsupportedFormatError(reason=reason)


@dataclass(frozen=True)
class RefinementReference:
    """Reference bitmap descriptor inside a caller-owned store (`refinement.rs:26-29`)."""

    store_base: int
    symbol: SymbolDescriptor


@dataclass(frozen=True)
class RefinementRequest:
    """One template-1 generic refinement bitmap request (`refinement.rs:44-52`)."""

    width: int
    height: int
    template: int
    typical_prediction: bool
    reference_dx: int
    reference_dy: int
    reference: RefinementReference


@dataclass(frozen=True)
class RefinementProgress:
    """Session totals across completed bitmaps and the current one (`refinement.rs:56-62`)."""

    completed_bitmaps: int = 0
    rows_written: int = 0
    pixels_decoded: int = 0
    output_bytes_written: int = 0
    mq: MqSnapshot | None = None


@dataclass(frozen=True)
class RefinementReport:
    """Completed refined bitmap descriptor and session progress (`refinement.rs:67-70`)."""

    target: SymbolDescriptor
    progress: RefinementProgress


@dataclass(frozen=True)
class _Geometry:
    reference_offset: int
    reference_width: int
    reference_height: int
    reference_stride: int
    target_stride: int
    pixels: int
    bytes: int


def _cache_slot(y: int) -> int:
    # Python `%` is Euclidean for positive divisors (`-1 % 3 == 2`).
    return y % 3


def _packed_pixel(row: bytes | bytearray, x: int, width: int) -> int:
    if x < 0 or x >= width:
        return 0
    return 1 if (row[x >> 3] & (0x80 >> (x & 7))) != 0 else 0


def _reference_pixel(
    rows: list[bytearray],
    cached: list[int | None],
    width: int,
    x: int,
    y: int,
) -> int:
    slot = _cache_slot(y)
    if cached[slot] == y:
        return _packed_pixel(rows[slot], x, width)
    return 0


def template1_context(
    target_above: bytes | bytearray,
    target_current: bytes | bytearray,
    target_width: int,
    reference_rows: list[bytearray],
    cached: list[int | None],
    reference_width: int,
    reference_x: int,
    reference_y: int,
    target_x: int,
) -> int:
    """T.88 Figure 13 10-bit template-1 refinement context (`refinement.rs:400-463`)."""
    taps = (
        _packed_pixel(target_above, target_x - 1, target_width),
        _packed_pixel(target_above, target_x, target_width),
        _packed_pixel(target_above, target_x + 1, target_width),
        _packed_pixel(target_current, target_x - 1, target_width),
        _reference_pixel(reference_rows, cached, reference_width, reference_x, reference_y - 1),
        _reference_pixel(reference_rows, cached, reference_width, reference_x - 1, reference_y),
        _reference_pixel(reference_rows, cached, reference_width, reference_x, reference_y),
        _reference_pixel(reference_rows, cached, reference_width, reference_x + 1, reference_y),
        _reference_pixel(reference_rows, cached, reference_width, reference_x, reference_y + 1),
        _reference_pixel(
            reference_rows, cached, reference_width, reference_x + 1, reference_y + 1
        ),
    )
    context = 0
    for bit in taps:
        context = (context << 1) | bit
    return context


class _OutputRefSentinel:
    """Sentinel indicating the reference bitmap lives in the decoder's own output store."""


REFERENCE_OUTPUT = _OutputRefSentinel()
ReferenceStore = bytes | bytearray | memoryview | _OutputRefSentinel


class RefinementDecoder:
    """Reusable T.88 template-1 refinement decoder sharing one MQ coding unit (`refinement.rs`)."""

    def __init__(
        self,
        mq: MqDecoder,
        output: bytearray,
        limits: Limits | None = None,
        cancellation: Cancellation = NEVER_CANCEL,
        *,
        previous: RefinementProgress | None = None,
        use_numba: bool = True,
    ) -> None:
        if mq.context_count() < BITMAP_BASE + CONTEXT_COUNT:
            raise invalid("coding unit lacks the GR context range")
        self.mq = mq
        self._output = output
        self._limits = Limits() if limits is None else limits
        self._cancellation = cancellation
        prev = RefinementProgress() if previous is None else previous
        self._completed_bitmaps = prev.completed_bitmaps
        self._rows_written = prev.rows_written
        self._pixels_decoded = prev.pixels_decoded
        self._output_bytes_written = prev.output_bytes_written
        self._use_numba = use_numba
        self._data_arr: Any | None = None
        self._state_arr: Any | None = None
        self._mps_arr: Any | None = None
        self._empty_row_arr: Any | None = None
        if use_numba:
            import numpy as np

            self._data_arr = np.frombuffer(mq.data, dtype=np.uint8)
            self._state_arr = np.frombuffer(mq.contexts.state_index, dtype=np.uint8)
            self._mps_arr = np.frombuffer(mq.contexts.mps, dtype=np.uint8)
            self._empty_row_arr = np.zeros(1, dtype=np.uint8)

    def progress(self) -> RefinementProgress:
        return RefinementProgress(
            completed_bitmaps=self._completed_bitmaps,
            rows_written=self._rows_written,
            pixels_decoded=self._pixels_decoded,
            output_bytes_written=self._output_bytes_written,
            mq=self.mq.snapshot(),
        )

    def _cap(self, resource: str, maximum: int, attempted: int) -> None:
        if attempted > maximum:
            raise limit(resource, maximum, attempted)

    def _geometry(self, reference_size: int, request: RefinementRequest) -> _Geometry:
        self._cap("completed bitmaps", U32_MAX, self._completed_bitmaps + 1)
        if request.template != 1:
            raise _unsupported("refinement template")
        if request.typical_prediction:
            raise _unsupported("TPGRON")
        symbol = request.reference.symbol
        if request.width == 0 or request.height == 0 or symbol.width == 0 or symbol.height == 0:
            raise _unsupported("zero bitmap dimension")
        target_stride = (request.width + 7) // 8
        reference_stride = (symbol.width + 7) // 8
        if symbol.row_stride != reference_stride:
            raise invalid("noncanonical reference row stride")
        reference_bytes = reference_stride * symbol.height
        if symbol.stored_bytes != reference_bytes:
            raise invalid("reference stored byte length")
        ref_offset = request.reference.store_base + symbol.relative_store_offset
        if ref_offset < 0 or ref_offset > U64_MAX:
            raise invalid("reference offset overflows u64")
        ref_end = ref_offset + reference_bytes
        if ref_end > U64_MAX:
            raise invalid("reference end overflows u64")
        if ref_end > reference_size:
            raise invalid("reference outside its store")
        pixels = request.width * request.height
        byte_len = target_stride * request.height
        self._cap("pixels per bitmap", self._limits.max_image_pixels, pixels)
        if target_stride > self._limits.max_allocation_bytes:
            raise limit("target row allocation", self._limits.max_allocation_bytes, target_stride)
        if reference_stride > self._limits.max_allocation_bytes:
            raise limit(
                "reference row allocation", self._limits.max_allocation_bytes, reference_stride
            )
        return _Geometry(
            reference_offset=ref_offset,
            reference_width=symbol.width,
            reference_height=symbol.height,
            reference_stride=reference_stride,
            target_stride=target_stride,
            pixels=pixels,
            bytes=byte_len,
        )

    def _check_output_room(self, additional: int) -> None:
        attempted = min(U64_MAX, len(self._output) + additional)
        if attempted > self._limits.max_allocation_bytes:
            raise limit("refinement store bytes", self._limits.max_allocation_bytes, attempted)

    def decode_bitmap(
        self,
        reference: ReferenceStore,
        request: RefinementRequest,
    ) -> RefinementReport:
        """Append one packed template-1 refined bitmap to `output` (`refinement.rs:270-363`)."""
        if isinstance(reference, _OutputRefSentinel):
            is_output_ref = True
            ref_size = len(self._output)
        else:
            is_output_ref = False
            ref_size = len(reference)
        geom = self._geometry(ref_size, request)
        self._check_output_room(geom.bytes)

        start_offset = self._output_bytes_written
        previous = bytearray(geom.target_stride)
        current = bytearray(geom.target_stride)
        zeros = bytes(geom.target_stride)
        ref_rows = [
            bytearray(geom.reference_stride),
            bytearray(geom.reference_stride),
            bytearray(geom.reference_stride),
        ]
        cached: list[int | None] = [None, None, None]

        if self._use_numba:
            import numpy as np

            kernel = _load_kernel()
            ref_np = [np.frombuffer(r, dtype=np.uint8) for r in ref_rows]
            prev_np = np.frombuffer(previous, dtype=np.uint8)
            curr_np = np.frombuffer(current, dtype=np.uint8)
        else:
            kernel = None
            ref_np = []
            prev_np = None
            curr_np = None

        for y in range(request.height):
            if self._cancellation.is_cancelled():
                raise cancelled()
            current[:] = zeros
            ref_y = y - request.reference_dy
            for row_id in (ref_y - 1, ref_y, ref_y + 1):
                slot = _cache_slot(row_id)
                if row_id < 0 or row_id >= geom.reference_height or cached[slot] == row_id:
                    continue
                start = geom.reference_offset + row_id * geom.reference_stride
                end = start + geom.reference_stride
                if is_output_ref:
                    ref_rows[slot][:] = self._output[start:end]
                else:
                    assert not isinstance(reference, _OutputRefSentinel)
                    ref_rows[slot][:] = reference[start:end]
                cached[slot] = row_id

            if self._use_numba and kernel is not None:
                sa = _cache_slot(ref_y - 1)
                sm = _cache_slot(ref_y)
                sb = _cache_slot(ref_y + 1)
                has_a = cached[sa] == ref_y - 1
                has_m = cached[sm] == ref_y
                has_b = cached[sb] == ref_y + 1
                before_syms = self.mq.symbols_decoded
                err, err_rel, bp, cur, interval, code, bit_counter, synth, symbols = (
                    kernel.decode_template1_row(
                        self._data_arr,
                        self.mq.span.length,
                        self._state_arr,
                        self._mps_arr,
                        kernel.QE_ARR,
                        kernel.NEXT_MPS_ARR,
                        kernel.NEXT_LPS_ARR,
                        kernel.SWITCH_MPS_ARR,
                        BITMAP_BASE,
                        prev_np,
                        curr_np,
                        request.width,
                        ref_np[sa] if has_a else self._empty_row_arr,
                        has_a,
                        ref_np[sm] if has_m else self._empty_row_arr,
                        has_m,
                        ref_np[sb] if has_b else self._empty_row_arr,
                        has_b,
                        geom.reference_width,
                        request.reference_dx,
                        self.mq.bp,
                        self.mq.current_byte,
                        self.mq.interval,
                        self.mq.code,
                        self.mq.bit_counter,
                        self.mq.synthesized_inputs,
                        self.mq.symbols_decoded,
                    )
                )
                self.mq.bp = int(bp)
                self.mq.current_byte = int(cur)
                self.mq.interval = int(interval)
                self.mq.code = int(code)
                self.mq.bit_counter = int(bit_counter)
                self.mq.synthesized_inputs = int(synth)
                self.mq.symbols_decoded = int(symbols)
                self._pixels_decoded += self.mq.symbols_decoded - before_syms
                if err != kernel.ERR_OK:
                    reason = (
                        MISSING_TERMINATOR
                        if err == kernel.ERR_MISSING_TERMINATOR
                        else INVALID_MARKER
                    )
                    raise malformed(self.mq.span.offset + int(err_rel), reason)
                self._output.extend(current)
                self._output_bytes_written += len(current)
                self._rows_written += 1
                previous, current = current, previous
                prev_np, curr_np = curr_np, prev_np
            else:
                for x in range(request.width):
                    ref_x = x - request.reference_dx
                    cx = template1_context(
                        previous,
                        current,
                        request.width,
                        ref_rows,
                        cached,
                        geom.reference_width,
                        ref_x,
                        ref_y,
                        x,
                    )
                    if self.mq.decode_bit(BITMAP_BASE + cx):
                        current[x >> 3] |= 0x80 >> (x & 7)
                    self._pixels_decoded += 1
                self._output.extend(current)
                self._output_bytes_written += len(current)
                self._rows_written += 1
                previous, current = current, previous

        target = SymbolDescriptor(
            width=request.width,
            height=request.height,
            row_stride=geom.target_stride,
            relative_store_offset=start_offset,
            stored_bytes=geom.bytes,
        )
        self._completed_bitmaps += 1
        return RefinementReport(target=target, progress=self.progress())
