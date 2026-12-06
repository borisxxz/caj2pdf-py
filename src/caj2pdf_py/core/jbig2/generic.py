"""Bounded row-streamed T.88 template-2 arithmetic generic region decoder.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/jbig2/generic.rs` (MIT licence).
Uses a lazy-loaded Numba kernel (`_jbig2_kernel.py`) by default, checking
cancellation before every row; `use_numba=False` selects the pure-Python
reference loop.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Any, Protocol

from ..error import (
    U32_MAX,
    U64_MAX,
    Caj2pdfError,
    ErrorKind,
    Jbig2Context,
    cancelled,
    from_os_error,
    invalid,
    limit,
    malformed,
    truncated,
    unsupported,
)
from ..iosrc import (
    NEVER_CANCEL,
    ByteCounter,
    ByteSink,
    Cancellation,
    Payload,
    RangedSource,
    read_exact_at,
    write_counted,
)
from ..limits import Limits
from .framing import SegmentHeader, SegmentSpan
from .mq import (
    CONTEXT_STATE_BYTES,
    INVALID_MARKER,
    MISSING_TERMINATOR,
    MQ_STATE_COUNT,
    CodedSpan,
    MqContextBank,
    MqDecoder,
    MqSnapshot,
)

HEADER_BYTES = 20
CONTEXT_COUNT = 1024
_MQ_STATE_BYTES = 6
"""64-bit Rust `size_of::<MqState>()` (u16 + u8 + u8 + bool padded to 6 bytes)."""

_KERNEL_MODULE: Any | None = None


def _load_kernel() -> Any:
    global _KERNEL_MODULE
    if _KERNEL_MODULE is None:
        from . import _jbig2_kernel

        _KERNEL_MODULE = _jbig2_kernel
    return _KERNEL_MODULE


class _ArmablePageSink(Protocol):
    def arm_checked_header(self, header: GenericRegionHeader) -> None: ...


@dataclass(frozen=True)
class GenericRegionInfo:
    """Region geometry and external combination operator (`generic.rs:27-34`)."""

    width: int
    height: int
    x: int
    y: int
    combination_operator: int
    row_stride: int


@dataclass(frozen=True)
class GenericRegionHeader:
    """Checked metadata returned by `read_generic_region_header` (`generic.rs:40-48`)."""

    segment: int
    page_association: int
    reference_count: int
    data: SegmentSpan
    info: GenericRegionInfo
    mq_span: CodedSpan
    pixels: int


@dataclass(frozen=True)
class GenericProgress:
    """Rows, decisions and output so far, plus MQ snapshot (`generic.rs:52-58`)."""

    info: GenericRegionInfo
    rows_written: int
    pixels_decoded: int
    output_bytes_written: int
    mq: MqSnapshot


@dataclass(frozen=True)
class GenericReport:
    """Successful, fully delimited single-region decode (`generic.rs:62-66`)."""

    data: SegmentSpan
    mq_span: CodedSpan
    progress: GenericProgress


def _at(segment: int, offset: int, error: Caj2pdfError) -> Caj2pdfError:
    return error.or_at(offset, Jbig2Context(segment=segment))


def _malformed(segment: int, offset: int, reason: str) -> Caj2pdfError:
    return _at(segment, offset, invalid(reason))


def _unsupported(segment: int, offset: int, reason: str) -> Caj2pdfError:
    return _at(segment, offset, unsupported(offset, reason))


def _limit(
    segment: int, offset: int, resource: str, maximum: int, attempted: int
) -> Caj2pdfError:
    return _at(segment, offset, limit(resource, maximum, attempted))


def template2_context(
    previous_two: bytes | bytearray,
    previous_one: bytes | bytearray,
    current: bytes | bytearray,
    width: int,
    x: int,
) -> int:
    """Compute the 10-bit T.88 template-2 context with AT pixel `(2, -1)` (`generic.rs:104-131`)."""

    def px(row: bytes | bytearray, col: int) -> int:
        if col < 0 or col >= width:
            return 0
        return 1 if (row[col >> 3] & (0x80 >> (col & 7))) != 0 else 0

    context = 0
    for dx in (-1, 0, 1):
        context = (context << 1) | px(previous_two, x + dx)
    for dx in (-2, -1, 0, 1, 2):
        context = (context << 1) | px(previous_one, x + dx)
    for dx in (-2, -1):
        context = (context << 1) | px(current, x + dx)
    return context


def decode_template2_row_mq(
    mq: MqDecoder,
    context_base: int,
    prev2: bytearray,
    prev1: bytearray,
    curr: bytearray,
    width: int,
    *,
    use_numba: bool = True,
    data_arr: Any | None = None,
    state_arr: Any | None = None,
    mps_arr: Any | None = None,
) -> None:
    """Decode one zeroed template-2 row of `width` pixels from `mq` in place.

    Shared by `GenericRegionDecoder` (at base 0) and `dictionary.py` (at
    `BITMAP_BASE`).  Propagates exact `MqDecoder` errors on bad markers or
    missing terminators.
    """
    if not use_numba:
        for x in range(width):
            cx = template2_context(prev2, prev1, curr, width, x)
            if mq.decode_bit(context_base + cx):
                curr[x >> 3] |= 0x80 >> (x & 7)
        return

    if context_base < 0 or context_base + CONTEXT_COUNT > len(mq.contexts):
        raise mq.at("invalid arithmetic context index or count")

    import numpy as np

    kernel = _load_kernel()
    d_arr = np.frombuffer(mq.data, dtype=np.uint8) if data_arr is None else data_arr
    s_arr = (
        np.frombuffer(mq.contexts.state_index, dtype=np.uint8)
        if state_arr is None
        else state_arr
    )
    m_arr = np.frombuffer(mq.contexts.mps, dtype=np.uint8) if mps_arr is None else mps_arr
    p2_arr = np.frombuffer(prev2, dtype=np.uint8)
    p1_arr = np.frombuffer(prev1, dtype=np.uint8)
    c_arr = np.frombuffer(curr, dtype=np.uint8)
    err, err_rel, bp, cur, interval, code, bit_counter, synth, symbols = (
        kernel.decode_template2_row(
            d_arr,
            mq.span.length,
            s_arr,
            m_arr,
            kernel.QE_ARR,
            kernel.NEXT_MPS_ARR,
            kernel.NEXT_LPS_ARR,
            kernel.SWITCH_MPS_ARR,
            context_base,
            p2_arr,
            p1_arr,
            c_arr,
            width,
            mq.bp,
            mq.current_byte,
            mq.interval,
            mq.code,
            mq.bit_counter,
            mq.synthesized_inputs,
            mq.symbols_decoded,
        )
    )
    mq.bp = int(bp)
    mq.current_byte = int(cur)
    mq.interval = int(interval)
    mq.code = int(code)
    mq.bit_counter = int(bit_counter)
    mq.synthesized_inputs = int(synth)
    mq.symbols_decoded = int(symbols)
    if err != kernel.ERR_OK:
        reason = MISSING_TERMINATOR if err == kernel.ERR_MISSING_TERMINATOR else INVALID_MARKER
        raise malformed(mq.span.offset + int(err_rel), reason)


def _read_field(
    source: RangedSource,
    offset: int,
    length: int,
    name: str,
    segment: int,
    limits: Limits,
    cancellation: Cancellation,
) -> bytes:
    buf = bytearray(length)
    done = 0
    chunk_cap = max(1, limits.io_chunk_bytes)
    while done < length:
        count = min(length - done, chunk_cap)
        current = offset + done
        try:
            part = read_exact_at(source, current, count, limits, cancellation)
        except Caj2pdfError as error:
            if error.kind is ErrorKind.TRUNCATED:
                raise _at(segment, current, error.with_reason(name)) from None
            raise _at(segment, current, error) from None
        buf[done : done + count] = part
        done += count
    return bytes(buf)


def _checked_layout(
    header: SegmentHeader,
    source_size: int,
    limits: Limits,
    raw: bytes,
) -> tuple[GenericRegionInfo, CodedSpan, int]:
    offset = header.data.offset
    segment = header.number
    width, height, x, y, region_flags = struct.unpack_from(">IIIIB", raw, 0)
    ax, ay = struct.unpack_from("bb", raw, 18)

    if width == 0 or height == 0:
        raise _malformed(segment, offset, "zero region dimension")
    if x + width > U32_MAX:
        raise _malformed(segment, offset + 8, "region x plus width overflows")
    if y + height > U32_MAX:
        raise _malformed(segment, offset + 12, "region y plus height overflows")
    if (region_flags & 0xF8) != 0:
        raise _malformed(segment, offset + 16, "region reserved flags")
    if (region_flags & 0x07) > 4:
        raise _malformed(segment, offset + 16, "region combination operator")
    if ay > 0 or (ay == 0 and ax >= 0):
        raise _malformed(segment, offset + 18, "adaptive pixel references undecoded pixel")
    if (ax, ay) != (2, -1):
        raise _unsupported(segment, offset + 18, "adaptive pixel")

    pixels = width * height
    if pixels > U64_MAX:
        raise _malformed(segment, offset, "pixel area overflows")
    if pixels > limits.max_image_pixels:
        raise _limit(segment, offset, "region pixels", limits.max_image_pixels, pixels)

    stride = (width + 7) // 8
    output = stride * height
    if output > U64_MAX:
        raise _malformed(segment, offset, "output size overflows")
    if output > limits.max_output_bytes:
        raise _limit(segment, offset, "output bytes", limits.max_output_bytes, output)

    rows_alloc = stride * 3 + CONTEXT_COUNT * CONTEXT_STATE_BYTES + MQ_STATE_COUNT * _MQ_STATE_BYTES
    if rows_alloc > U64_MAX:
        raise _malformed(segment, offset, "allocation calculation overflows")
    if rows_alloc > limits.max_allocation_bytes:
        raise _limit(
            segment,
            offset,
            "region working allocation bytes",
            limits.max_allocation_bytes,
            rows_alloc,
        )

    payload_offset = offset + HEADER_BYTES
    if payload_offset > U64_MAX:
        raise _malformed(segment, offset, "MQ start overflows")
    mq_span = CodedSpan(offset=payload_offset, length=header.data.length - HEADER_BYTES)
    if mq_span.length < 2:
        raise _at(
            segment,
            payload_offset,
            truncated(payload_offset, 2, mq_span.length).with_reason("MQ terminal pair"),
        )
    if (
        payload_offset + mq_span.length != header.data.offset + header.data.length
        or payload_offset + mq_span.length > source_size
    ):
        raise _malformed(segment, offset, "MQ span outside source")

    return (
        GenericRegionInfo(
            width=width,
            height=height,
            x=x,
            y=y,
            combination_operator=region_flags & 7,
            row_stride=stride,
        ),
        mq_span,
        pixels,
    )


def read_generic_region_header(
    source: RangedSource,
    header: SegmentHeader,
    limits: Limits | None = None,
    cancellation: Cancellation = NEVER_CANCEL,
) -> GenericRegionHeader:
    """Read and validate the template-2 generic-region header (`generic.rs:289-374`)."""
    resolved = Limits() if limits is None else limits
    segment = header.number
    offset = header.data.offset
    if cancellation.is_cancelled():
        raise _at(segment, offset, cancelled())
    if header.segment_type != 38:
        raise _unsupported(segment, offset, "segment type")
    end = offset + header.data.length
    if end > U64_MAX:
        raise _malformed(segment, offset, "segment end overflows")
    if end > source.size():
        raise _malformed(segment, offset, "segment data outside source")
    if header.data.length > resolved.max_input_bytes:
        raise _limit(segment, offset, "input bytes", resolved.max_input_bytes, header.data.length)
    if header.data.length < 18:
        raise _at(
            segment,
            end,
            truncated(end, 18, header.data.length).with_reason("generic flags"),
        )

    head = _read_field(
        source, offset, 18, "region and generic flags", segment, resolved, cancellation
    )
    flags = head[17]
    if (flags & 0xF0) != 0:
        raise _malformed(segment, offset + 17, "generic reserved flags")
    if (flags & 1) != 0:
        raise _unsupported(segment, offset + 17, "MMR generic coding")
    if ((flags >> 1) & 3) != 2:
        raise _unsupported(segment, offset + 17, "generic template")
    if (flags & 8) != 0:
        raise _unsupported(segment, offset + 17, "typical prediction")
    if header.data.length < HEADER_BYTES:
        raise _at(
            segment,
            end,
            truncated(end, HEADER_BYTES, header.data.length).with_reason(
                "template-2 adaptive pixel"
            ),
        )
    tail = _read_field(
        source, offset + 18, 2, "template-2 adaptive pixel", segment, resolved, cancellation
    )
    info, mq_span, pixels = _checked_layout(header, source.size(), resolved, head + tail)
    return GenericRegionHeader(
        segment=header.number,
        page_association=header.page_association,
        reference_count=len(header.referred_to),
        data=header.data,
        info=info,
        mq_span=mq_span,
        pixels=pixels,
    )


class GenericRegionDecoder:
    """Stateful row-streaming template-2 generic region decoder (`generic.rs:378-567`)."""

    def __init__(
        self,
        payload: Payload,
        header: SegmentHeader,
        contexts: MqContextBank,
        sink: ByteSink,
        limits: Limits | None = None,
        cancellation: Cancellation = NEVER_CANCEL,
        *,
        use_numba: bool = True,
    ) -> None:
        resolved = Limits() if limits is None else limits
        segment = header.number
        offset = header.data.offset
        checked = read_generic_region_header(payload, header, resolved, cancellation)
        if len(contexts) != CONTEXT_COUNT:
            raise _malformed(segment, offset, "expected 1024 generic MQ contexts")
        stride = checked.info.row_stride
        try:
            prev2 = bytearray(stride)
            prev1 = bytearray(stride)
            curr = bytearray(stride)
        except MemoryError:
            raise _at(
                segment, offset, resolved.allocation_refused("generic row bytes", stride)
            ) from None
        contexts.reset()
        try:
            mq = MqDecoder(payload, checked.mq_span, contexts, resolved)
        except Caj2pdfError as error:
            raise _at(segment, checked.mq_span.offset, error) from None

        self._mq = mq
        self._sink = sink
        self._limits = resolved
        self._cancellation = cancellation
        self._segment = segment
        self._page_association = checked.page_association
        self._reference_count = checked.reference_count
        self._data = header.data
        self._mq_span = checked.mq_span
        self._info = checked.info
        self._pixels = checked.pixels
        self._previous_two = prev2
        self._previous_one = prev1
        self._current = curr
        self._zeros = bytes(stride)
        self._rows_written = 0
        self._output_counter = ByteCounter(0)
        self._use_numba = use_numba
        self._finished = False
        self._data_arr: Any | None = None
        self._state_arr: Any | None = None
        self._mps_arr: Any | None = None
        if use_numba:
            import numpy as np

            self._data_arr = np.frombuffer(mq.data, dtype=np.uint8)
            self._state_arr = np.frombuffer(contexts.state_index, dtype=np.uint8)
            self._mps_arr = np.frombuffer(contexts.mps, dtype=np.uint8)

    def progress(self) -> GenericProgress:
        mq = self._mq.snapshot()
        return GenericProgress(
            info=self._info,
            rows_written=self._rows_written,
            pixels_decoded=mq.symbols_decoded,
            output_bytes_written=self._output_counter.value,
            mq=mq,
        )

    def checked_header(self) -> GenericRegionHeader:
        return GenericRegionHeader(
            segment=self._segment,
            page_association=self._page_association,
            reference_count=self._reference_count,
            data=self._data,
            info=self._info,
            mq_span=self._mq_span,
            pixels=self._pixels,
        )

    def _error(self, error: Caj2pdfError) -> Caj2pdfError:
        return _at(self._segment, self._mq.snapshot().input_offset, error)

    def arm_page_output(self, expected: GenericRegionHeader) -> None:
        """Bind a pre-inspected header to a `PageOrSink` (`generic.rs:555-566`)."""
        if self._rows_written != 0:
            raise self._error(invalid("page output armed after the first row"))
        checked = self.checked_header()
        if checked != expected:
            raise self._error(invalid("generic header differs from page preflight"))
        armable: _ArmablePageSink = self._sink  # type: ignore[assignment]
        try:
            armable.arm_checked_header(checked)
        except Caj2pdfError as error:
            raise self._error(error) from None

    def decode_next_row(self) -> bool:
        """Emit one packed row; return `False` after the final row (`generic.rs:478-514`)."""
        if self._rows_written == self._info.height:
            return False
        if self._cancellation.is_cancelled():
            raise self._error(cancelled())
        try:
            decode_template2_row_mq(
                self._mq,
                0,
                self._previous_two,
                self._previous_one,
                self._current,
                self._info.width,
                use_numba=self._use_numba,
                data_arr=self._data_arr,
                state_arr=self._state_arr,
                mps_arr=self._mps_arr,
            )
        except Caj2pdfError as error:
            raise self._error(error) from None
        try:
            write_counted(
                self._sink,
                self._current,
                self._limits,
                self._output_counter,
                self._cancellation,
            )
        except Caj2pdfError as error:
            raise self._error(error) from None
        self._previous_two, self._previous_one, self._current = (
            self._previous_one,
            self._current,
            self._previous_two,
        )
        self._current[:] = self._zeros
        self._rows_written += 1
        return True

    def finish(self) -> GenericReport:
        """Verify `width * height` decisions and `FF AC` terminator, then flush."""
        if self._finished:
            raise self._error(invalid("generic region decoder already finished"))
        if self._rows_written != self._info.height:
            raise self._error(invalid("not all generic rows were decoded"))
        progress = self.progress()
        try:
            mq = self._mq.finish(self._pixels)
        except Caj2pdfError as error:
            raise _at(self._segment, self._mq_span.offset, error) from None
        if self._cancellation.is_cancelled():
            raise _at(self._segment, mq.input_offset, cancelled())
        flush = getattr(self._sink, "flush", None)
        if flush is not None:
            try:
                flush()
            except OSError as exc:
                raise _at(self._segment, mq.input_offset, from_os_error(exc)) from None
            except Caj2pdfError as error:
                raise _at(self._segment, mq.input_offset, error) from None
        if self._cancellation.is_cancelled():
            raise _at(self._segment, mq.input_offset, cancelled())
        self._finished = True
        return GenericReport(
            data=self._data,
            mq_span=self._mq_span,
            progress=GenericProgress(
                info=progress.info,
                rows_written=progress.rows_written,
                pixels_decoded=progress.pixels_decoded,
                output_bytes_written=progress.output_bytes_written,
                mq=mq,
            ),
        )
