"""Decoding of HN/C8 type-0 images: a 48-byte DIB wrapper and one coded span.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/jbig1.rs` (MIT licence).

Each image holds `height` rows.  A row starts with one control decision: it
either copies the previous row, or codes every pixel with a ten-pixel
three-line context.

The preflight runs the checks of `check_span`, `Type0Decoder::new` and
`checked_info` in the Rust order and raises the same kinds at the same
offsets, located in the HN/C8 context.  The payload is indexed relative to
itself; a bare payload has image offset zero, and `image_offset` names the
source offset of a payload read from elsewhere, so that errors name source
positions as the Rust decoder does.  The resource limits come from a `Limits`
object.  `DecodeError` is an alias of `MalformedError`
(re-exported from `qm`): it is the Rust kind of the decoder's argument errors,
while unsupported headers are `UnsupportedFormatError`, a span no longer than
the wrapper is `TruncatedError` and an exceeded bound is `LimitExceededError`.

The Rust decoder streams every row to a sink and holds three rows at a time;
this port returns all rows as a list, so before decoding it bounds the memory
that list will occupy by `Limits.max_allocation_bytes`.  Stage 3 replaces the
collected form with the streaming decoder of jbig1.rs.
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
    LimitExceededError,
    cancelled,
    limit,
    malformed,
    truncated,
    unsupported,
)
from .iosrc import NEVER_CANCEL, Cancellation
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

# Kept for callers of the earlier API: the decoder's argument errors are `Malformed`.
DecodeError = _DecodeError

_QE = np.array([state[0] for state in STANDARD_STATES], dtype=np.int32)
_NLPS = np.array([state[1] for state in STANDARD_STATES], dtype=np.uint8)
_NMPS = np.array([state[2] for state in STANDARD_STATES], dtype=np.uint8)
_SW = np.array([1 if state[3] else 0 for state in STANDARD_STATES], dtype=np.uint8)


@dataclass(frozen=True)
class Type0Span:
    """Absolute DIB-plus-coded-byte range and type from the outer HN/C8 record (jbig1.rs:22-28)."""

    record_type: int = 0
    """The caller must supply the parsed outer record type; only zero is accepted."""
    offset: int = 0
    length: int = 0


@dataclass(frozen=True)
class Type0Info:
    """Checked DIB geometry."""

    width: int
    height: int
    stride: int
    visible_bytes: int


@dataclass
class Type0Result:
    """Decoded rows in display order, `Type0Info.stride` bytes each.

    Every row is collected in memory, bounded by `Limits.max_allocation_bytes`
    (`_check_collected_rows`); stage 3 replaces this collected form with a
    streaming decoder that hands every row to a sink, as jbig1.rs does.
    """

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
    """Validate the 48-byte DIB wrapper exactly as the reference project does (jbig1.rs:107-200).

    `base` is the image's source offset.  Rust receives a fixed 48-byte array;
    a shorter header here means the decoder's header extraction failed, whose
    error (`Type0Decoder::new`, jbig1.rs:359-362) is raised.
    """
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


OUTSIDE_SOURCE = "image span is outside the source"


def _check_collected_rows(info: Type0Info, image_offset: int, limits: Limits) -> None:
    """Bound the memory the collected rows will occupy by `max_allocation_bytes`.

    The Rust decoder streams its rows to a sink and never holds them all; this
    port returns them as a list, so the stride times the height plus about
    `ROW_OVERHEAD_BYTES` per row is checked through `Limits.check_allocation`
    before any row is decoded, and located like the preflight limits of
    `checked_info` (at the DIB dimensions, in HN/C8).  Stage 3 replaces the
    collected form with a streaming one.
    """
    attempted = (info.stride + ROW_OVERHEAD_BYTES) * info.height
    try:
        limits.check_allocation(attempted)
    except LimitExceededError as error:
        raise error.with_offset(image_offset + 4).within(HNC8) from None


def _preflight(
    payload: bytes,
    image_offset: int,
    record_type: int,
    limits: Limits | None,
    cancellation: Cancellation,
) -> tuple[Type0Info, Limits]:
    """`check_span`, the header checks of `Type0Decoder::new` and the bound on the
    collected rows, for a bare payload."""
    limits = Limits() if limits is None else limits
    image = Type0Span(record_type, image_offset, len(payload))
    check_span(image_offset + len(payload), image, limits, cancellation)
    info = checked_info(payload[:DIB_BYTES], image_offset, limits)
    _check_collected_rows(info, image_offset, limits)
    return info, limits


def _rebased(error: Caj2pdfError, image_offset: int) -> Caj2pdfError:
    """Move an error the decoder located within the payload to its source position.

    The payload is indexed relative to itself, so the decoder's offsets count
    from the image; Rust addresses the whole input, so its offsets are absolute.
    """
    if error.offset is None:
        return error
    return error.with_offset(error.offset + image_offset)


def _new_decoder(payload: bytes, image_offset: int, limits: Limits | None) -> ArithmeticDecoder:
    """Start the arithmetic decoder over the coded span, locating its errors as jbig1.rs:371-372."""
    coded_offset = image_offset + DIB_BYTES
    try:
        return ArithmeticDecoder(
            payload,
            DIB_BYTES,
            len(payload) - DIB_BYTES,
            ContextBank(limits=limits),
            limits=limits,
        )
    except Caj2pdfError as error:
        raise _rebased(error, image_offset).or_at(coded_offset, HNC8) from None


def _decode_symbol(decoder: ArithmeticDecoder, context: int, image_offset: int) -> bool:
    """`Type0Decoder::failed` (jbig1.rs:398-401): locate a decode error at the next
    coded byte's source position, in the HN/C8 context."""
    try:
        return decoder.decode_symbol(context)
    except Caj2pdfError as error:
        raise error.or_at(decoder.input_offset + image_offset, HNC8) from None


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


def decode_type0_reference(
    payload: bytes,
    *,
    image_offset: int = 0,
    record_type: int = 0,
    limits: Limits | None = None,
    cancellation: Cancellation = NEVER_CANCEL,
) -> Type0Result:
    """Decode with the plain-Python reference decoder (slow; used to check the kernel).

    The cancellation is checked before every row, as jbig1.rs:406-408 does, and
    a cancellation is reported at the next coded byte's source position.
    """
    image_offset = _image_offset(image_offset)
    info, limits = _preflight(payload, image_offset, record_type, limits, cancellation)
    decoder = _new_decoder(payload, image_offset, limits)
    previous_two = bytearray(info.stride)
    previous = bytearray(info.stride)
    rows: list[bytes] = []
    for _ in range(info.height):
        if cancellation.is_cancelled():
            raise _cancelled(decoder.input_offset + image_offset)
        current = bytearray(info.stride)
        if _decode_symbol(decoder, CONTROL_CONTEXT, image_offset):
            current[:] = previous
        else:
            for x in range(info.width):
                context = _three_line_context(previous_two, previous, current, info.width, x)
                if _decode_symbol(decoder, context, image_offset):
                    current[x // 8] |= 0x80 >> (x % 8)
        rows.append(bytes(current))
        previous_two, previous = previous, current
    return Type0Result(info, rows, decoder.symbols_decoded, decoder.physical_bytes_consumed)


def decode_type0(
    payload: bytes,
    *,
    use_numba: bool = True,
    image_offset: int = 0,
    record_type: int = 0,
    limits: Limits | None = None,
    cancellation: Cancellation = NEVER_CANCEL,
) -> Type0Result:
    """Decode one type-0 image payload (DIB wrapper followed by its coded span).

    `use_numba` selects the numba kernel, which decodes every row in one call
    that cannot be interrupted: the cancellation is checked by the preflight
    before the call and once more after it, at the last coded byte's source
    position, but not between rows.  `use_numba=False` runs the reference
    decoder, which checks before every row.  Both collect the rows into a list
    bounded by `Limits.max_allocation_bytes`; stage 3 replaces the collected
    form with a streaming decoder.
    """
    image_offset = _image_offset(image_offset)
    if not use_numba:
        return decode_type0_reference(
            payload,
            image_offset=image_offset,
            record_type=record_type,
            limits=limits,
            cancellation=cancellation,
        )
    info, limits = _preflight(payload, image_offset, record_type, limits, cancellation)
    from . import _jbig1_kernel as _kernel

    coded = np.frombuffer(payload, dtype=np.uint8, count=len(payload) - DIB_BYTES, offset=DIB_BYTES)
    decoded, consumed, symbols = _kernel.decode_rows(
        coded, info.width, info.height, _QE, _NLPS, _NMPS, _SW
    )
    if cancellation.is_cancelled():
        raise _cancelled(image_offset + DIB_BYTES + int(consumed))
    return Type0Result(
        info,
        [decoded[row].tobytes() for row in range(info.height)],
        int(symbols),
        int(consumed),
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
    "DecodeError",
    "TYPE0_WORKING_FIXED_BYTES",
    "Type0Info",
    "Type0Result",
    "Type0Span",
    "check_span",
    "checked_info",
    "decode_type0",
    "decode_type0_reference",
    "dib_hashes",
]
