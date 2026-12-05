"""Type-0 image decoding: hand-derived rows, header checks and kernel equivalence."""

from __future__ import annotations

import hashlib
import struct

import numpy as np
import pytest

from caj2pdf_py.core.error import (
    HNC8,
    U64_MAX,
    Hnc8Context,
    Hnc8Stage,
    IoFailureError,
    LimitExceededError,
    OperationCancelledError,
    TruncatedError,
    UnsupportedFormatError,
)
from caj2pdf_py.core.iosrc import BytesSource, CancelAfter, Payload
from caj2pdf_py.core.jbig1 import (
    DIB_BYTES,
    ROW_OVERHEAD_BYTES,
    TYPE0_WORKING_FIXED_BYTES,
    DecodeError,
    Type0Decoder,
    Type0Info,
    Type0Result,
    Type0Span,
    _three_line_context,
    check_span,
    checked_info,
    decode_type0,
    decode_type0_reference,
    dib_hashes,
    read_type0_info,
)
from caj2pdf_py.core.limits import Limits


def image(
    width: int,
    height: int,
    coded: bytes,
    *,
    bit_count: int = 1,
    compression: int = 0,
    palette: bytes = b"\xff\xff\xff\x00",
    declared_size: int = 0,
    planes: int = 1,
    colors: int = 2,
) -> bytes:
    """A 48-byte DIB wrapper followed by `coded` bytes."""
    header = bytearray(
        struct.pack(
            "<IiiHHIIiiII",
            40,
            width,
            height,
            planes,
            bit_count,
            compression,
            0,
            11811,
            11811,
            colors,
            0,
        )
    )
    header[20:24] = struct.pack("<I", declared_size)
    header += palette + b"\x00\x00\x00\x00"
    return bytes(header) + coded


def test_hand_derived_first_lps_produces_one_black_pixel():
    """Hand-derived in the Rust project: an MPS-zero control, then an exchanged-LPS pixel."""
    payload = image(1, 1, b"\x00\x00\x00")
    for decoder in (decode_type0, decode_type0_reference):
        result = decoder(payload)
        assert result.rows == [b"\x80\x00\x00\x00"]
        assert result.info == type(result.info)(width=1, height=1, stride=4, visible_bytes=1)


@pytest.mark.parametrize("width", [7, 8, 9, 31, 32, 33])
def test_rows_are_stride_padded(width):
    """Row bytes beyond the visible width stay zero on both decoders."""
    payload = image(width, 3, bytes(64))
    stride = (width + 31) // 32 * 4
    visible = (width + 7) // 8
    remainder = width % 8
    last_mask = 0xFF if remainder == 0 else (0xFF << (8 - remainder)) & 0xFF
    for decoder in (decode_type0, decode_type0_reference):
        result = decoder(payload)
        assert [len(row) for row in result.rows] == [stride] * 3
        for row in result.rows:
            assert row[visible:] == bytes(stride - visible)
            assert row[visible - 1] & ~last_mask & 0xFF == 0


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"bit_count": 2}, "DIB bit count"),
        ({"compression": 1}, "DIB compression"),
        ({"palette": b"\x00\x00\x00\x00"}, "DIB palette"),
    ],
)
def test_unsupported_headers_are_rejected(changes, reason):
    payload = image(8, 1, b"\x00\x00\x00", **changes)
    with pytest.raises(UnsupportedFormatError) as rejected:
        decode_type0(payload)
    assert rejected.value.reason == reason


def test_nonpositive_dimensions_are_rejected():
    with pytest.raises(DecodeError) as rejected:
        decode_type0(image(0, 1, b"\x00\x00\x00"))
    assert (rejected.value.offset, rejected.value.reason) == (4, "nonpositive DIB dimensions")


def test_truncated_payload_is_rejected():
    with pytest.raises(TruncatedError):
        decode_type0(b"\x28\x00\x00\x00")


def test_checked_info_geometry():
    info = checked_info(image(100, 7, b"")[:DIB_BYTES])
    assert (info.width, info.height, info.stride, info.visible_bytes) == (100, 7, 16, 13)


def test_hand_derived_row_decodes_two_symbols():
    """One control decision and one pixel decision."""
    for decoder in (decode_type0, decode_type0_reference):
        assert decoder(image(1, 1, b"\x00\x00\x00")).symbols_decoded == 2


@pytest.mark.parametrize("header_size", [0, 39, 41, 0xFFFFFFFF])
def test_header_size_must_be_40(header_size):
    payload = bytearray(image(8, 1, b"\x00\x00\x00"))
    payload[0:4] = struct.pack("<I", header_size)
    with pytest.raises(UnsupportedFormatError) as rejected:
        decode_type0(bytes(payload))
    assert (rejected.value.offset, rejected.value.reason) == (0, "DIB header size")


@pytest.mark.parametrize(
    ("changes", "offset", "reason"),
    [
        ({"planes": 2}, 12, "DIB planes"),
        ({"colors": 3}, 32, "DIB colors used"),
        ({"colors": 0}, None, None),  # zero means the default: two colors
    ],
)
def test_planes_and_color_count(changes, offset, reason):
    payload = image(8, 1, b"\x00\x00\x00", **changes)
    if reason is None:
        assert decode_type0(payload).info.width == 8
        return
    with pytest.raises(UnsupportedFormatError) as rejected:
        decode_type0(payload)
    assert (rejected.value.offset, rejected.value.reason) == (offset, reason)


def test_declared_image_size_may_be_zero_or_exact():
    coded = b"\x00\x00\x00"
    assert decode_type0(image(9, 3, coded, declared_size=0)).info.stride == 4
    assert decode_type0(image(9, 3, coded, declared_size=12)).info.height == 3
    with pytest.raises(DecodeError) as rejected:
        decode_type0(image(9, 3, coded, declared_size=13))
    assert (rejected.value.offset, rejected.value.reason) == (
        20,
        "DIB image size differs from stride times height",
    )


def test_pixel_limit_is_refused_before_any_row_is_decoded():
    # 4000 x 3001 = 12,004,000 pixels, just above the 12,000,000 limit.
    with pytest.raises(LimitExceededError) as rejected:
        decode_type0(image(4000, 3001, b"\x00\x00\x00"))
    error = rejected.value
    assert (error.offset, error.resource, error.limit, error.attempted) == (
        4,
        "image pixels",
        12_000_000,
        12_004_000,
    )
    assert str(error) == (
        "HN/C8 image pixels limit exceeded at byte 4: maximum 12000000, attempted 12004000"
    )


def test_byte_47_of_the_wrapper_is_not_checked():
    """The reference project checks wrapper bytes 44-46 only."""
    payload = bytearray(image(8, 1, b"\x00\x00\x00"))
    payload[47] = 1
    assert decode_type0(bytes(payload)).info.width == 8
    payload[46] = 1
    with pytest.raises(UnsupportedFormatError) as rejected:
        decode_type0(bytes(payload))
    assert rejected.value.reason == "DIB palette"


def test_a_truncated_image_error_names_the_span_end_not_its_start():
    # The reference reports the span's end, not its start: a span no longer than
    # the 48-byte wrapper is truncated at that byte (jbig1.rs:263-267).
    with pytest.raises(TruncatedError) as rejected:
        decode_type0(b"\x28\x00\x00\x00")
    error = rejected.value
    assert (error.offset, error.expected, error.available, error.reason) == (
        4,
        49,
        4,
        "DIB and coded bytes",
    )
    assert str(error) == (
        "truncated HN/C8 at byte 4: DIB and coded bytes: expected 49 bytes, available 4"
    )


@pytest.mark.parametrize("image_offset", [0, 1, 17, 403626])
def test_both_decoders_honour_a_nonzero_image_offset(image_offset):
    """The payload is indexed relative to itself whatever its source offset: the
    reference decoder reads the coded span at the wrapper's end and decodes the
    rows the kernel does, as Type0Decoder::new does with a source-absolute span
    over the whole input (jbig1.rs:344-372)."""
    payload = image(3, 2, bytes(8))
    expected = decode_type0(payload)
    for decoder in (decode_type0, decode_type0_reference):
        result = decoder(payload, image_offset=image_offset)
        assert result.rows == expected.rows
        assert result.info == expected.info
        assert (result.symbols_decoded, result.coded_bytes_consumed) == (
            expected.symbols_decoded,
            expected.coded_bytes_consumed,
        )


@pytest.mark.parametrize("image_offset", [-1, U64_MAX + 1])
def test_an_image_offset_outside_the_u64_range_is_refused(image_offset):
    """Rust's `Type0Span::offset` is a u64: the port refuses what the type cannot hold."""
    for decoder in (decode_type0, decode_type0_reference):
        with pytest.raises(ValueError, match="image_offset"):
            decoder(image(3, 2, bytes(8)), image_offset=image_offset)


@pytest.mark.parametrize("use_numba", [False, True])
def test_streaming_decoder_checks_cancellation_on_every_row_and_in_finish(
    use_numba: bool,
) -> None:
    """jbig1.rs:408, 437-443, 458-473: check_span (1), then per row: row-start (1) +
    write_counted before/after (2) = 3 queries per row, plus 2 in finish()."""
    import io

    payload = image(3, 3, bytes(8))
    span = Type0Span(0, 17, len(payload))
    signal = CancelAfter.never()
    sink = io.BytesIO()
    dec = Type0Decoder(
        Payload(17, payload), span, sink, cancellation=signal, use_numba=use_numba
    )
    while dec.decode_next_row():
        pass
    report = dec.finish()
    # 1 (check_span) + 3 rows * 3 + 2 (finish before & after flush) = 12
    assert signal.queries == 12
    assert report.progress.rows_written == 3
    assert len(sink.getvalue()) == 12

    # Tripping before row 1, row 2, row 3, or finish all report exact coded offset 17+48+3=68
    for allowed in (1, 4, 7, 10, 11):
        sig = CancelAfter(allowed)
        out = io.BytesIO()
        d = Type0Decoder(
            Payload(17, payload), span, out, cancellation=sig, use_numba=use_numba
        )
        with pytest.raises(OperationCancelledError) as rejected:
            while d.decode_next_row():
                pass
            d.finish()
        err = rejected.value
        assert (err.offset, err.context, err.reason) == (17 + DIB_BYTES + 3, HNC8, "")
        assert str(err) == "operation cancelled in HN/C8 at byte 68"


@pytest.mark.parametrize("use_numba", [False, True])
def test_streaming_decoder_uses_three_row_working_memory_and_stages_sink_errors(
    use_numba: bool,
) -> None:
    """HANDOVER section 8.2 & jbig1.rs:344-485: Type0Decoder holds only 3 rows in memory,
    so a tall image succeeds under a tight max_allocation_bytes that refuses decode_type0."""
    import io

    payload = image(8, 200, bytes(16))  # stride 4 -> 3*4 + 2726 = 2738 working bytes
    span = Type0Span(0, 0, len(payload))
    tight = Limits(max_allocation_bytes=4 * 3 + TYPE0_WORKING_FIXED_BYTES)
    sink = io.BytesIO()
    dec = Type0Decoder(payload, span, sink, limits=tight, use_numba=use_numba)
    while dec.decode_next_row():
        pass
    rep = dec.finish()
    assert rep.progress.rows_written == 200
    assert rep.progress.output_bytes_written == 800
    assert len(sink.getvalue()) == 800

    # Premature finish() before all rows are decoded is Malformed
    partial = Type0Decoder(payload, span, io.BytesIO(), limits=tight, use_numba=use_numba)
    assert partial.decode_next_row() is True
    with pytest.raises(DecodeError) as incomplete:
        partial.finish()
    assert incomplete.value.reason == "not all type-0 rows were decoded"

    # Sink failure is staged at Hnc8Stage.PDF
    class BadSink:
        def write(self, data: bytes, /) -> int:
            raise OSError("disk full")

    failing = Type0Decoder(payload, span, BadSink(), limits=tight, use_numba=use_numba)
    with pytest.raises(IoFailureError) as sink_err:
        failing.decode_next_row()
    assert sink_err.value.context == Hnc8Context(stage=Hnc8Stage.PDF)


def test_read_type0_info_reads_header_in_bounded_chunks() -> None:
    payload = b"prefix" + image(100, 7, b"\x00\x00\x00")
    span = Type0Span(0, 6, len(payload) - 6)
    info = read_type0_info(BytesSource(payload), span, Limits(io_chunk_bytes=16))
    assert (info.width, info.height, info.dib_stride, info.visible_bytes) == (100, 7, 16, 13)


def test_the_collected_rows_are_bounded_by_the_allocation_limit():
    """The Rust decoder streams its rows to a sink; this port collects them, so
    the memory they will occupy (stride times height plus about 40 bytes per
    row) is checked against max_allocation_bytes before any row is decoded,
    located like the preflight limits of checked_info (jbig1.rs:143-198).  The
    image is large enough for that bound to exceed the working allocation."""
    payload = image(3, 70, bytes(8))  # stride 4
    attempted = (4 + ROW_OVERHEAD_BYTES) * 70
    for decoder in (decode_type0, decode_type0_reference):
        assert len(decoder(payload, limits=Limits(max_allocation_bytes=attempted)).rows) == 70
        with pytest.raises(LimitExceededError) as rejected:
            decoder(payload, limits=Limits(max_allocation_bytes=attempted - 1), image_offset=17)
        error = rejected.value
        assert (error.resource, error.limit, error.attempted, error.offset) == (
            "allocation bytes",
            attempted - 1,
            attempted,
            17 + 4,
        )
        assert error.context == HNC8
        assert (
            str(error)
            == "HN/C8 allocation bytes limit exceeded at byte 21: maximum 3079, attempted 3080"
        )


def test_ten_context_positions_have_fixed_indices():
    """Bit 9 is the current row's x-2; bit 0 is the row two above at x+1."""
    width = 16
    x = 5
    positions = [
        ("current", -2),
        ("current", -1),
        ("previous", -2),
        ("previous", -1),
        ("previous", 0),
        ("previous", 1),
        ("previous", 2),
        ("previous_two", -1),
        ("previous_two", 0),
        ("previous_two", 1),
    ]
    blank = bytearray(4)
    for index, (row_name, dx) in enumerate(positions):
        rows = {"current": bytearray(4), "previous": bytearray(4), "previous_two": bytearray(4)}
        target = x + dx
        rows[row_name][target // 8] |= 0x80 >> (target % 8)
        context = _three_line_context(
            rows["previous_two"], rows["previous"], rows["current"], width, x
        )
        assert context == 1 << (9 - index), (row_name, dx)
    # At the left edge the out-of-image neighbours read as zero.
    left = bytearray(4)
    left[0] = 0xC0  # x = 0 and x = 1 set
    # previous x = 0 and x = 1 set: bits 4 and 3 of the ten-bit context.
    assert _three_line_context(blank, left, blank, width, 0) == 0b000011_0000
    assert _three_line_context(blank, blank, left, width, 0) == 0


def test_dib_hashes_follow_bottom_up_row_order():
    top = b"\x0f\x00\x00\x00"
    bottom = b"\xf0\x00\x00\x00"
    result = Type0Result(Type0Info(8, 2, 4, 1), [top, bottom], 0, 0)
    raw, visible = dib_hashes(result)
    # Rows are display ordered; the hashes read them bottom-up.
    assert raw == hashlib.sha256(bottom + top).hexdigest()
    assert visible == hashlib.sha256(b"\xf0\x0f").hexdigest()


@pytest.mark.parametrize(
    ("width", "height", "length"),
    [
        (1, 1, 1),
        (1, 1, 3),
        (7, 2, 10),
        (9, 1, 60),
        (13, 3, 200),
        (33, 2, 500),
        (64, 5, 1500),
        (257, 131, 40000),  # large enough to reach the rare decoding paths
    ],
)
def test_kernel_matches_the_reference_decoder(width, height, length):
    """The numba kernel and the plain-Python reference decode identically."""
    rng = np.random.default_rng(width * 1000 + height * 10 + length)
    coded = rng.integers(0, 256, size=length, dtype=np.uint8).tobytes()
    payload = image(width, height, coded)
    fast = decode_type0(payload)
    slow = decode_type0_reference(payload)
    assert fast.rows == slow.rows
    assert fast.coded_bytes_consumed == slow.coded_bytes_consumed
    assert fast.symbols_decoded == slow.symbols_decoded


def test_the_span_input_limit_admits_a_span_of_exactly_the_limit() -> None:
    """jbig1.rs:270-279: image.length > max_input_bytes refuses only a longer span."""
    payload = image(8, 1, b"\x00\x00\x00")
    span = Type0Span(0, 0, len(payload))
    check_span(len(payload), span, Limits(max_input_bytes=len(payload)))
    with pytest.raises(LimitExceededError) as oversized:
        check_span(len(payload), span, Limits(max_input_bytes=len(payload) - 1))
    assert (oversized.value.resource, oversized.value.limit, oversized.value.attempted) == (
        "image span bytes",
        len(payload) - 1,
        len(payload),
    )


def test_the_pixel_limit_admits_an_image_of_exactly_the_limit() -> None:
    """jbig1.rs:137-145: pixels > max_image_pixels; 4000 by 3000 is the default."""
    header = image(4000, 3000, b"")[:DIB_BYTES]
    assert checked_info(header, limits=Limits()).width == 4000
    with pytest.raises(LimitExceededError) as oversized:
        checked_info(header, limits=Limits(max_image_pixels=12_000_000 - 1))
    assert (oversized.value.resource, oversized.value.attempted, oversized.value.offset) == (
        "image pixels",
        12_000_000,
        4,
    )


def test_the_output_limit_admits_an_output_of_exactly_the_limit() -> None:
    """jbig1.rs:153-161: output > max_output_bytes."""
    header = image(8, 2, b"")[:DIB_BYTES]
    output = checked_info(header, limits=Limits()).stride * 2
    assert checked_info(header, limits=Limits(max_output_bytes=output)).height == 2
    with pytest.raises(LimitExceededError) as oversized:
        checked_info(header, limits=Limits(max_output_bytes=output - 1))
    assert (oversized.value.resource, oversized.value.attempted) == ("output bytes", output)
