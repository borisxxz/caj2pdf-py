"""Bounded T.88 §7.4.8 page-information segment body reader.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/jbig2/page_info.rs` (MIT licence).
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

from ..error import (
    U64_MAX,
    Caj2pdfError,
    ErrorKind,
    Jbig2Context,
    cancelled,
    from_os_error,
    invalid,
    limit,
    truncated,
)
from ..iosrc import NEVER_CANCEL, Cancellation, RangedSource
from ..limits import Limits
from .framing import SegmentHeader, SegmentSpan

PAGE_INFORMATION_BYTES = 19
_BODY = "page information body"


@dataclass(frozen=True)
class PageInfo:
    """Validated page geometry and original flags (`page_info.rs:18-31`)."""

    data: SegmentSpan
    width: int
    height: int
    x_resolution: int
    y_resolution: int
    flags_raw: int
    striping_raw: int
    row_stride: int
    packed_bytes: int


def _at(header: SegmentHeader, offset: int, error: Caj2pdfError) -> Caj2pdfError:
    return error.or_at(offset, Jbig2Context(segment=header.number))


def _limit(
    header: SegmentHeader, offset: int, resource: str, maximum: int, attempted: int
) -> Caj2pdfError:
    return _at(header, offset, limit(resource, maximum, attempted))


def _validate_span(
    header: SegmentHeader,
    source_size: int,
    limits: Limits,
    cancellation: Cancellation,
) -> None:
    offset = header.data.offset
    if cancellation.is_cancelled():
        raise _at(header, offset, cancelled())
    if header.data.length < PAGE_INFORMATION_BYTES:
        raise _at(
            header,
            offset,
            truncated(offset, PAGE_INFORMATION_BYTES, header.data.length).with_reason(_BODY),
        )
    if header.data.length > PAGE_INFORMATION_BYTES:
        raise _at(header, offset, invalid("extra page information bytes"))
    if PAGE_INFORMATION_BYTES > limits.max_input_bytes:
        raise _limit(
            header,
            offset,
            "page information input bytes",
            limits.max_input_bytes,
            PAGE_INFORMATION_BYTES,
        )
    end = offset + PAGE_INFORMATION_BYTES
    if end > U64_MAX:
        raise _at(header, offset, invalid("page information end overflows"))
    if end > source_size:
        raise _at(
            header,
            offset,
            truncated(
                offset,
                PAGE_INFORMATION_BYTES,
                max(0, source_size - offset),
            ).with_reason("page information source span"),
        )


def _checked_info(header: SegmentHeader, raw: bytes, limits: Limits) -> PageInfo:
    offset = header.data.offset
    width, height, x_res, y_res, flags, striping = struct.unpack(">IIIIBH", raw)
    pixels = width * height
    if pixels > limits.max_image_pixels:
        raise _limit(header, offset, "page pixels", limits.max_image_pixels, pixels)
    row_stride = (width + 7) // 8
    packed_bytes = row_stride * height
    if packed_bytes > limits.max_allocation_bytes:
        raise _limit(header, offset, "packed page bytes", limits.max_allocation_bytes, packed_bytes)
    if packed_bytes > limits.max_output_bytes:
        raise _limit(header, offset, "output bytes", limits.max_output_bytes, packed_bytes)
    return PageInfo(
        data=header.data,
        width=width,
        height=height,
        x_resolution=x_res,
        y_resolution=y_res,
        flags_raw=flags,
        striping_raw=striping,
        row_stride=row_stride,
        packed_bytes=packed_bytes,
    )


def read_page_info(
    source: RangedSource,
    header: SegmentHeader,
    limits: Limits | None = None,
    cancellation: Cancellation = NEVER_CANCEL,
) -> PageInfo:
    """Read and bound the 19-byte page-information body (`page_info.rs:172-214`)."""
    resolved_limits = Limits() if limits is None else limits
    _validate_span(header, source.size(), resolved_limits, cancellation)
    buf = bytearray(PAGE_INFORMATION_BYTES)
    done = 0
    request_bound = max(1, resolved_limits.io_chunk_bytes)
    while done < PAGE_INFORMATION_BYTES:
        offset = header.data.offset + done
        if cancellation.is_cancelled():
            raise _at(header, offset, cancelled())
        request = min(PAGE_INFORMATION_BYTES - done, request_bound)
        try:
            chunk = source.read_at(offset, request)
        except OSError as exc:
            raise _at(header, offset, from_os_error(exc)) from None
        except Caj2pdfError as error:
            if error.kind is ErrorKind.TRUNCATED:
                raise _at(header, offset, error.with_reason(_BODY)) from None
            raise _at(header, offset, error) from None
        count = len(chunk)
        if count > request:
            raise _at(header, offset, invalid("source reported more bytes than requested"))
        buf[done : done + count] = chunk
        done += count
        if cancellation.is_cancelled():
            raise _at(header, header.data.offset + done, cancelled())
        if count == 0:
            remaining = PAGE_INFORMATION_BYTES - done
            raise _at(header, offset, truncated(offset, remaining, 0).with_reason(_BODY))
    return _checked_info(header, bytes(buf), resolved_limits)
