"""Decoding of HN/C8 type-0 images: a 48-byte DIB wrapper and one coded span.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/jbig1.rs` (MIT licence).

Each image holds `height` rows.  A row starts with one control decision: it
either copies the previous row, or codes every pixel with a ten-pixel
three-line context.

`Type0Decoder` streams rows one by one to a `ByteSink`, holding only three
DIB-stride rows in memory and checking cancellation before every row (even when
accelerated by numba).  `read_type0_info` validates the span and reads only the
48-byte DIB wrapper from a `RangedSource`.  `decode_type0` and
`decode_type0_reference` remain available for callers and tests that inspect
collected rows in memory.
"""

from __future__ import annotations

import hashlib
import operator
from dataclasses import dataclass

import numpy as np

from .error import (
    HNC8,
    U64_MAX,
    Caj2pdfError,
    ErrorKind,
    Hnc8Context,
    Hnc8Stage,
    LimitExceededError,
    cancelled,
    from_os_error,
    limit,
    malformed,
    truncated,
    unsupported,
)
from .iosrc import (
    NEVER_CANCEL,
    ByteCounter,
    ByteSink,
    Cancellation,
    Payload,
    RangedSource,
    read_exact_at,
    write_counted,
)
from .limits import Limits
from .qm import CONTEXT_COUNT, CONTROL_CONTEXT, ArithmeticDecoder, ContextBank
from .qm import DecodeError as _DecodeError
from .qm_states import STANDARD_STATES

DIB_BYTES = 48
QM_STATE_COUNT = len(STANDARD_STATES)
QM_STATE_BYTES = 6
"""Rust `size_of::<QmState>()`: u16, u8, u8 and bool are 5 data bytes padded to alignment 2."""

CONTEXT_STATE_BYTES = 2
TYPE0_WORKING_FIXED_BYTES = CONTEXT_COUNT * CONTEXT_STATE_BYTES + QM_STATE_COUNT * QM_STATE_BYTES
"""The fixed part of a type-0 image's working allocation: 1024 contexts and 113 states (2726)."""

ROW_OVERHEAD_BYTES = 40
"""What one collected row costs beyond its bytes: the header of a `bytes` object
(33 on a 64-bit CPython) and its slot in the list, rounded to "about 40"."""

OUTSIDE_SOURCE = "image span is outside the source"

# Kept for callers of the earlier API: the decoder's argument errors are `Malformed`.
DecodeError = _DecodeError

_QE = np.array([state[0] for state in STANDARD_STATES], dtype=np.int32)
_NLPS = np.array([state[1] for state in STANDARD_STATES], dtype=np.uint8)
_NMPS = np.array([state[2] for state in STANDARD_STATES], dtype=np.uint8)
_SW = np.array([1 if state[3] else 0 for state in STANDARD_STATES], dtype=np.uint8)

_PDF_STAGE_CONTEXT = Hnc8Context(stage=Hnc8Stage.PDF)


@dataclass(frozen=True)
class Type0Span:
    """Absolute DIB-plus-coded-byte range and type from the outer HN/C8 record (jbig1.rs:22-28)."""

    record_type: int = 0
    """The caller must supply the parsed outer record type; only zero is accepted."""
    offset: int = 0
    length: int = 0


@dataclass(frozen=True)
class CodedSpan:
    """Source-absolute coded byte span following the 48-byte DIB wrapper (qm.rs)."""

    offset: int
    length: int


@dataclass(frozen=True)
class ArithmeticSnapshot:
    """Progress snapshot of the QM arithmetic decoder (qm.rs)."""

    input_offset: int
    bytes_consumed: int
    synthesized_inputs: int
    symbols_decoded: int


@dataclass(frozen=True)
class Type0Info:
    """Checked DIB geometry (`dib_stride` is aliased as `stride`)."""

    width: int
    height: int
    stride: int
    visible_bytes: int

    @property
    def dib_stride(self) -> int:
        return self.stride


@dataclass(frozen=True)
class Type0Progress:
    """Streaming progress snapshot (`jbig1.rs:40-45`)."""

    info: Type0Info
    rows_written: int
    output_bytes_written: int
    arithmetic: ArithmeticSnapshot


@dataclass(frozen=True)
class Type0Report:
    """Final report returned by `Type0Decoder.finish()` (`jbig1.rs:48-52`)."""

    image: Type0Span
    coded: CodedSpan
    progress: Type0Progress


@dataclass
class Type0Result:
    """Decoded rows in display order, `Type0Info.stride` bytes each (collected form)."""

    info: Type0Info
    rows: list[bytes]
    symbols_decoded: int
    coded_bytes_consumed: int


def _malformed(offset: int, reason: str) -> Caj2pdfError:
    return malformed(offset, reason).within(HNC8)


def _unsupported(offset: int, reason: str) -> Caj2pdfError:
    return unsupported(offset, reason).within(HNC8)


def _limit(offset: int, resource: str, maximum: int, attempted: int) -> Caj2pdfError:
    return limit(resource, maximum, attempted).with_offset(offset).within(HNC8)


def _cancelled(offset: int) -> Caj2pdfError:
    return cancelled().with_offset(offset).within(HNC8)


def _sink_error(error: Caj2pdfError, offset: int) -> Caj2pdfError:
    """A refused sink write is reported at the PDF stage (`jbig1.rs:76-90`)."""
    if error.kind is ErrorKind.CANCELLED:
        return _cancelled(offset)
    return error.or_at(offset, _PDF_STAGE_CONTEXT)


def _checked_u64(value: int, offset: int, reason: str) -> int:
    """A Rust `checked_` arithmetic step that cannot overflow in Python; kept for fidelity."""
    if value > U64_MAX:
        raise _malformed(offset, reason)
    return value


def _image_offset(value: int) -> int:
    """A Rust `u64` image offset (`Type0Span::offset`): refuse what the type cannot hold."""
    number = operator.index(value)
    if number < 0 or number > U64_MAX:
        raise ValueError(f"image_offset must be in 0..{U64_MAX}, got {number}")
    return number


def check_span(
    source_size: int,
    image: Type0Span,
    limits: Limits | None = None,
    cancellation: Cancellation = NEVER_CANCEL,
) -> None:
    """The checks that need no source bytes (jbig1.rs:247-280), in order: cancellation,
    the outer record type, and the span's containment in the source."""
    if cancellation.is_cancelled():
        raise _cancelled(image.offset)
    if image.record_type != 0:
        raise _unsupported(image.offset, "HN/C8 image record type")
    end = _checked_u64(image.offset + image.length, image.offset, "image span end overflows u64")
    if image.length <= DIB_BYTES:
        raise (
            truncated(end, DIB_BYTES + 1, image.length)
            .with_reason("DIB and coded bytes")
            .within(HNC8)
        )
    if end > source_size:
        raise _malformed(image.offset, OUTSIDE_SOURCE)
    limits = Limits() if limits is None else limits
    if image.length > limits.max_input_bytes:
        raise _limit(image.offset, "image span bytes", limits.max_input_bytes, image.length)


def checked_info(header: bytes, base: int = 0, limits: Limits | None = None) -> Type0Info:
    """Validate the 48-byte DIB wrapper exactly as the reference project does (jbig1.rs:107-200)."""
    if len(header) < DIB_BYTES:
        raise _malformed(base, OUTSIDE_SOURCE)
    limits = Limits() if limits is None else limits
    if int.from_bytes(header[0:4], "little") != 40:
        raise _unsupported(base, "DIB header size")
    width = int.from_bytes(header[4:8], "little", signed=True)
    height = int.from_bytes(header[8:12], "little", signed=True)
    if width <= 0 or height <= 0:
        raise _malformed(base + 4, "nonpositive DIB dimensions")
    if int.from_bytes(header[12:14], "little") != 1:
        raise _unsupported(base + 12, "DIB planes")
    if int.from_bytes(header[14:16], "little") != 1:
        raise _unsupported(base + 14, "DIB bit count")
    if int.from_bytes(header[16:20], "little") != 0:
        raise _unsupported(base + 16, "DIB compression")
    colors = int.from_bytes(header[32:36], "little")
    if colors != 0 and colors != 2:
        raise _unsupported(base + 32, "DIB colors used")
    if header[40:43] != b"\xff\xff\xff" or header[44:47] != b"\x00\x00\x00":
        raise _unsupported(base + 40, "DIB palette")
    pixels = _checked_u64(width * height, base + 4, "pixel area overflows")
    if pixels > limits.max_image_pixels:
        raise _limit(base + 4, "image pixels", limits.max_image_pixels, pixels)
    stride = _checked_u64(width + 31, base + 4, "DIB stride overflows") // 32 * 4
    visible = _checked_u64(width + 7, base + 4, "visible stride overflows") // 8
    output = _checked_u64(stride * height, base + 4, "DIB output size overflows")
    if output > limits.max_output_bytes:
        raise _limit(base + 4, "output bytes", limits.max_output_bytes, output)
    declared = int.from_bytes(header[20:24], "little")
    if declared != 0 and declared != output:
        raise _malformed(base + 20, "DIB image size differs from stride times height")
    allocated = _checked_u64(
        stride * 3 + TYPE0_WORKING_FIXED_BYTES, base + 4, "working allocation calculation overflows"
    )
    if allocated > limits.max_allocation_bytes:
        raise _limit(base + 4, "working allocation bytes", limits.max_allocation_bytes, allocated)
    return Type0Info(width, height, stride, visible)


def read_type0_info(
    source: RangedSource,
    image: Type0Span,
    limits: Limits | None = None,
    cancellation: Cancellation = NEVER_CANCEL,
) -> Type0Info:
    """Validate one type-0 span and read only its 48-byte DIB wrapper (`jbig1.rs:313-321`)."""
    resolved_limits = Limits() if limits is None else limits
    check_span(source.size(), image, resolved_limits, cancellation)
    header = bytearray()
    done = 0
    while done < DIB_BYTES:
        count = min(DIB_BYTES - done, resolved_limits.io_chunk_bytes)
        absolute = image.offset + done
        try:
            chunk = read_exact_at(source, absolute, count, resolved_limits, cancellation)
        except Caj2pdfError as error:
            raise error.or_at(absolute, HNC8) from None
        header.extend(chunk)
        done += count
    return checked_info(bytes(header), image.offset, resolved_limits)


def _check_blank_row(stride: int, offset: int, limits: Limits) -> None:
    """`blank_row` (`jbig1.rs:202-211`): check single-row buffer allocation."""
    try:
        limits.check_allocation(stride)
    except LimitExceededError as error:
        raise error.with_offset(offset).within(HNC8) from None


def _check_collected_rows(info: Type0Info, image_offset: int, limits: Limits) -> None:
    """Bound the memory a collected row list occupies (`decode_type0` convenience wrapper)."""
    attempted = (info.stride + ROW_OVERHEAD_BYTES) * info.height
    try:
        limits.check_allocation(attempted)
    except LimitExceededError as error:
        raise error.with_offset(image_offset + 4).within(HNC8) from None


def _rebased(error: Caj2pdfError, base_offset: int) -> Caj2pdfError:
    if error.offset is None:
        return error
    return error.with_offset(error.offset + base_offset)


def _pixel(row: bytes | bytearray, width: int, x: int) -> int:
    if x < 0 or x >= width:
        return 0
    return 1 if row[x // 8] & (0x80 >> (x % 8)) else 0


def _three_line_context(
    previous_two: bytearray, previous: bytearray, current: bytearray, width: int, x: int
) -> int:
    cx = 0
    for dx in (-2, -1):
        cx = (cx << 1) | _pixel(current, width, x + dx)
    for dx in (-2, -1, 0, 1, 2):
        cx = (cx << 1) | _pixel(previous, width, x + dx)
    for dx in (-1, 0, 1):
        cx = (cx << 1) | _pixel(previous_two, width, x + dx)
    return cx


class Type0Decoder:
    """Streaming type-0 row decoder (`jbig1.rs:325-485`).

    Holds only three DIB-stride rows in memory, writes each decoded row to
    `sink` via `write_counted`, and checks `cancellation` before every row in
    both the numba-accelerated path and the plain-Python reference path.
    """

    def __init__(
        self,
        input_payload: Payload | bytes,
        image: Type0Span,
        sink: ByteSink,
        *,
        contexts: ContextBank | None = None,
        limits: Limits | None = None,
        cancellation: Cancellation = NEVER_CANCEL,
        use_numba: bool = True,
    ) -> None:
        resolved_limits = Limits() if limits is None else limits
        payload = (
            input_payload
            if isinstance(input_payload, Payload)
            else Payload(0, input_payload)
        )
        check_span(payload.size(), image, resolved_limits, cancellation)
        if contexts is not None and len(contexts.state_index) != CONTEXT_COUNT:
            raise _malformed(image.offset, "expected exactly 1024 arithmetic contexts")

        header = payload.get(image.offset, DIB_BYTES)
        if header is None or len(header) != DIB_BYTES:
            raise _malformed(image.offset, OUTSIDE_SOURCE)
        info = checked_info(header, image.offset, resolved_limits)

        # Three row buffers (`jbig1.rs:364-366`)
        for _ in range(3):
            _check_blank_row(info.stride, image.offset, resolved_limits)

        coded = CodedSpan(image.offset + DIB_BYTES, image.length - DIB_BYTES)
        coded_bytes = payload.get(coded.offset, coded.length)
        if coded_bytes is None:
            raise _malformed(coded.offset, "coded span is outside the source")

        try:
            resolved_limits.check_input_size(coded.length)
        except LimitExceededError as error:
            raise error.with_offset(coded.offset).within(HNC8) from None

        self._sink = sink
        self._limits = resolved_limits
        self._cancellation = cancellation
        self._image = image
        self._coded = coded
        self._info = info
        self._use_numba = use_numba
        self._rows_written = 0
        self._output_counter = ByteCounter(0)
        self._finished = False

        if use_numba:
            from . import _jbig1_kernel as _kernel

            self._kernel = _kernel
            if contexts is None:
                # Match ContextBank's allocation check (`arith.rs`).
                try:
                    resolved_limits.check_allocation(CONTEXT_COUNT * CONTEXT_STATE_BYTES)
                except LimitExceededError as error:
                    raise error.or_at(coded.offset, HNC8) from None
            self._caller_contexts: ContextBank | None = contexts
            if contexts is not None:
                contexts.reset()
            self._coded_arr = np.frombuffer(coded_bytes, dtype=np.uint8)
            self._state_index = np.zeros(CONTEXT_COUNT, dtype=np.int32)
            self._mps = np.zeros(CONTEXT_COUNT, dtype=np.uint8)
            self._np_prev2 = np.zeros(info.stride, dtype=np.uint8)
            self._np_prev = np.zeros(info.stride, dtype=np.uint8)
            self._np_curr = np.zeros(info.stride, dtype=np.uint8)
            pos, interval, code, counter, synth = _kernel.init_registers(self._coded_arr)
            self._pos = int(pos)
            self._interval = int(interval)
            self._code = int(code)
            self._counter = int(counter)
            self._synth = int(synth)
            self._symbols = 0
            self._arith: ArithmeticDecoder | None = None
        else:
            self._caller_contexts = None
            bank = ContextBank(limits=resolved_limits) if contexts is None else contexts
            try:
                self._arith = ArithmeticDecoder(
                    coded_bytes, 0, coded.length, bank, limits=resolved_limits
                )
            except Caj2pdfError as error:
                raise _rebased(error, coded.offset).or_at(coded.offset, HNC8) from None
            self._py_prev2 = bytearray(info.stride)
            self._py_prev = bytearray(info.stride)
            self._py_curr = bytearray(info.stride)

    @property
    def info(self) -> Type0Info:
        return self._info

    def _snapshot(self) -> ArithmeticSnapshot:
        if self._arith is not None:
            return ArithmeticSnapshot(
                input_offset=self._coded.offset + self._arith.physical_bytes_consumed,
                bytes_consumed=self._arith.physical_bytes_consumed,
                synthesized_inputs=self._arith.synthesized_inputs,
                symbols_decoded=self._arith.symbols_decoded,
            )
        return ArithmeticSnapshot(
            input_offset=self._coded.offset + self._pos,
            bytes_consumed=self._pos,
            synthesized_inputs=self._synth,
            symbols_decoded=self._symbols,
        )

    def progress(self) -> Type0Progress:
        """Current row and arithmetic decoder snapshot (`jbig1.rs:389-396`)."""
        return Type0Progress(
            info=self._info,
            rows_written=self._rows_written,
            output_bytes_written=self._output_counter.value,
            arithmetic=self._snapshot(),
        )

    def decode_next_row(self) -> bool:
        """Decode and write one display-order DIB-stride row (`jbig1.rs:404-449`)."""
        if self._rows_written == self._info.height:
            return False
        current_offset = self._snapshot().input_offset
        if self._cancellation.is_cancelled():
            raise _cancelled(current_offset)

        if self._arith is not None:
            self._py_curr[:] = b"\x00" * self._info.stride
            if self._decode_ref_symbol(CONTROL_CONTEXT):
                self._py_curr[:] = self._py_prev
            else:
                width = self._info.width
                for x in range(width):
                    cx = _three_line_context(
                        self._py_prev2, self._py_prev, self._py_curr, width, x
                    )
                    if self._decode_ref_symbol(cx):
                        self._py_curr[x // 8] |= 0x80 >> (x % 8)
            row_view: bytes | bytearray | memoryview = self._py_curr
        else:
            (
                pos,
                interval,
                code,
                counter,
                synth,
                symbols,
            ) = self._kernel.decode_one_row(
                self._coded_arr,
                self._info.width,
                self._state_index,
                self._mps,
                self._np_prev2,
                self._np_prev,
                self._np_curr,
                _QE,
                _NLPS,
                _NMPS,
                _SW,
                self._pos,
                self._interval,
                self._code,
                self._counter,
                self._synth,
                self._symbols,
            )
            self._pos = int(pos)
            self._interval = int(interval)
            self._code = int(code)
            self._counter = int(counter)
            self._synth = int(synth)
            self._symbols = int(symbols)
            row_view = self._np_curr.data

        after_offset = self._snapshot().input_offset
        try:
            write_counted(
                self._sink,
                row_view,
                self._limits,
                self._output_counter,
                self._cancellation,
            )
        except Caj2pdfError as error:
            raise _sink_error(error, after_offset) from None

        if self._arith is not None:
            self._py_prev2, self._py_prev, self._py_curr = (
                self._py_prev,
                self._py_curr,
                self._py_prev2,
            )
        else:
            self._np_prev2, self._np_prev, self._np_curr = (
                self._np_prev,
                self._np_curr,
                self._np_prev2,
            )
        self._rows_written += 1
        return True

    def _decode_ref_symbol(self, context: int) -> bool:
        assert self._arith is not None
        try:
            return self._arith.decode_symbol(context)
        except Caj2pdfError as error:
            raise _rebased(error, self._coded.offset).or_at(
                self._snapshot().input_offset, HNC8
            ) from None

    def finish(self) -> Type0Report:
        """Validate row count and flush the destination (`jbig1.rs:452-484`)."""
        snap = self._snapshot()
        offset = snap.input_offset
        if self._finished:
            raise _malformed(offset, "type-0 decoder already finished")
        if self._rows_written != self._info.height:
            raise _malformed(offset, "not all type-0 rows were decoded")
        if self._cancellation.is_cancelled():
            raise _cancelled(offset)
        if self._arith is not None:
            try:
                self._arith.finish(snap.symbols_decoded)
            except Caj2pdfError as error:
                raise _rebased(error, self._coded.offset).or_at(offset, HNC8) from None
        elif self._caller_contexts is not None:
            self._caller_contexts.state_index[:] = self._state_index.tolist()
            self._caller_contexts.mps[:] = [bool(v) for v in self._mps.tolist()]
        flush = getattr(self._sink, "flush", None)
        if flush is not None:
            try:
                flush()
            except OSError as exc:
                raise _sink_error(from_os_error(exc), offset) from None
            except Caj2pdfError as error:
                raise _sink_error(error, offset) from None
        if self._cancellation.is_cancelled():
            raise _cancelled(offset)
        self._finished = True
        return Type0Report(
            image=self._image,
            coded=self._coded,
            progress=Type0Progress(
                info=self._info,
                rows_written=self._rows_written,
                output_bytes_written=self._output_counter.value,
                arithmetic=snap,
            ),
        )


class _RowCollector:
    """Internal sink collecting fixed-stride rows for `decode_type0`."""

    def __init__(self, stride: int) -> None:
        self._stride = stride
        self._buffer = bytearray()
        self.rows: list[bytes] = []

    def write(self, data: bytes, /) -> int:
        self._buffer.extend(data)
        while len(self._buffer) >= self._stride:
            self.rows.append(bytes(self._buffer[: self._stride]))
            del self._buffer[: self._stride]
        return len(data)


def decode_type0_reference(
    payload: bytes,
    *,
    image_offset: int = 0,
    record_type: int = 0,
    limits: Limits | None = None,
    cancellation: Cancellation = NEVER_CANCEL,
) -> Type0Result:
    """Decode with the plain-Python reference decoder (`use_numba=False`)."""
    return decode_type0(
        payload,
        use_numba=False,
        image_offset=image_offset,
        record_type=record_type,
        limits=limits,
        cancellation=cancellation,
    )


def decode_type0(
    payload: bytes,
    *,
    use_numba: bool = True,
    image_offset: int = 0,
    record_type: int = 0,
    limits: Limits | None = None,
    cancellation: Cancellation = NEVER_CANCEL,
) -> Type0Result:
    """Decode one type-0 image payload into collected display-order rows.

    Uses `Type0Decoder` underneath so both `use_numba=True` and `use_numba=False`
    check cancellation before every row.  For zero-buffering streaming output
    into a PDF writer, construct `Type0Decoder` directly.
    """
    image_offset = _image_offset(image_offset)
    resolved_limits = Limits() if limits is None else limits
    span = Type0Span(record_type, image_offset, len(payload))
    # Validate geometry before allocating the row collector without double-counting cancellation.
    check_span(image_offset + len(payload), span, resolved_limits, NEVER_CANCEL)
    info = checked_info(payload[:DIB_BYTES], image_offset, resolved_limits)
    if not cancellation.is_cancelled():
        _check_collected_rows(info, image_offset, resolved_limits)

    collector = _RowCollector(info.stride)
    decoder = Type0Decoder(
        Payload(image_offset, payload),
        span,
        collector,
        limits=resolved_limits,
        cancellation=cancellation,
        use_numba=use_numba,
    )
    while decoder.decode_next_row():
        pass
    report = decoder.finish()
    snap = report.progress.arithmetic
    return Type0Result(
        info=info,
        rows=collector.rows,
        symbols_decoded=snap.symbols_decoded,
        coded_bytes_consumed=snap.bytes_consumed,
    )


def dib_hashes(result: Type0Result) -> tuple[str, str]:
    """The two SHA-256 values the reference project records for each image.

    Rows are hashed bottom-up.  The visible-bits hash ignores the padding
    bits at the end of each row.
    """
    raw = hashlib.sha256()
    visible = hashlib.sha256()
    visible_bytes = result.info.visible_bytes
    remainder = result.info.width % 8
    last_mask = 0xFF if remainder == 0 else (0xFF << (8 - remainder)) & 0xFF
    for row in reversed(result.rows):
        raw.update(row)
        visible.update(row[: visible_bytes - 1])
        visible.update(bytes([row[visible_bytes - 1] & last_mask]))
    return raw.hexdigest(), visible.hexdigest()


__all__ = [
    "CONTEXT_COUNT",
    "CONTEXT_STATE_BYTES",
    "DIB_BYTES",
    "ROW_OVERHEAD_BYTES",
    "TYPE0_WORKING_FIXED_BYTES",
    "ArithmeticSnapshot",
    "CodedSpan",
    "DecodeError",
    "Type0Decoder",
    "Type0Info",
    "Type0Progress",
    "Type0Report",
    "Type0Result",
    "Type0Span",
    "check_span",
    "checked_info",
    "decode_type0",
    "decode_type0_reference",
    "dib_hashes",
    "read_type0_info",
]
