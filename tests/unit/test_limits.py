"""Resource limits: the checks of limits.rs and the places that apply them.

limits.rs has no inline tests; the expectations below are derived from its
source, with the integration cases of arith.rs:155-184, qm.rs:237-272 and
jbig1/tests.rs:337-443 and 787-881.
"""

from __future__ import annotations

import struct

import pytest

from caj2pdf_py.core.error import (
    HNC8,
    U64_MAX,
    ErrorKind,
    LimitExceededError,
    MalformedError,
    NoContext,
    OperationCancelledError,
    TruncatedError,
    UnsupportedFormatError,
    invalid,
    limit,
)
from caj2pdf_py.core.iosrc import CancelAfter
from caj2pdf_py.core.jbig1 import (
    DIB_BYTES,
    TYPE0_WORKING_FIXED_BYTES,
    Type0Span,
    check_span,
    checked_info,
)
from caj2pdf_py.core.jbig1 import decode_type0_reference as decode_type0_image
from caj2pdf_py.core.limits import DEFAULT_IO_CHUNK, MAX_IO_CHUNK, Limits
from caj2pdf_py.core.qm import CONTEXT_COUNT, ArithmeticDecoder, ContextBank


def image(
    width: int,
    height: int,
    coded: bytes = b"",
    *,
    planes: int = 1,
    declared_size: int = 0,
) -> bytes:
    """A 48-byte DIB wrapper followed by `coded` bytes."""
    header = bytearray(
        struct.pack(
            "<IiiHHIIiiII",
            40,
            width,
            height,
            planes,
            1,
            0,
            declared_size,
            11811,
            11811,
            2,
            0,
        )
    )
    header += b"\xff\xff\xff\x00\x00\x00\x00\x00"
    return bytes(header) + coded


def test_defaults_match_limits_rs():
    limits = Limits()
    assert limits == Limits(
        io_chunk_bytes=262144,
        max_input_bytes=8 * 1024**3,
        max_output_bytes=16 * 1024**3,
        max_allocation_bytes=64 * 1024 * 1024,
        max_pages=100_000,
        max_bookmarks=100_000,
        max_image_pixels=12_000_000,
        max_symbols=8192,
    )
    assert DEFAULT_IO_CHUNK == 262144
    assert MAX_IO_CHUNK == 1048576
    assert Limits() == Limits()
    assert Limits(io_chunk_bytes=1) != Limits()


def test_limits_refuse_values_rust_cannot_hold():
    with pytest.raises(ValueError, match="max_pages"):
        Limits(max_pages=2**32)
    with pytest.raises(ValueError, match="max_symbols"):
        Limits(max_symbols=-1)
    with pytest.raises(ValueError, match="max_input_bytes"):
        Limits(max_input_bytes=U64_MAX + 1)


def test_validate_rejects_a_zero_chunk_as_malformed():
    with pytest.raises(MalformedError) as rejected:
        Limits(io_chunk_bytes=0).validate()
    error = rejected.value
    assert error.kind is ErrorKind.MALFORMED
    assert error.reason == "I/O chunk size must be nonzero"
    assert (error.offset, error.context) == (None, type(error.context)())
    assert str(error) == "invalid input: I/O chunk size must be nonzero"


def test_validate_rejects_an_oversized_chunk_as_a_limit():
    with pytest.raises(LimitExceededError) as rejected:
        Limits(io_chunk_bytes=MAX_IO_CHUNK + 1).validate()
    error = rejected.value
    assert (error.resource, error.limit, error.attempted) == (
        "I/O chunk bytes",
        MAX_IO_CHUNK,
        MAX_IO_CHUNK + 1,
    )
    assert (error.offset, error.reason) == (None, "")
    assert (
        str(error)
        == f"I/O chunk bytes limit exceeded: maximum {MAX_IO_CHUNK}, attempted {MAX_IO_CHUNK + 1}"
    )


def test_validate_applies_the_allocation_limit_to_the_chunk():
    with pytest.raises(LimitExceededError) as rejected:
        Limits(io_chunk_bytes=1024, max_allocation_bytes=1023).validate()
    assert rejected.value.resource == "allocation bytes"
    assert (rejected.value.limit, rejected.value.attempted) == (1023, 1024)
    # Equal to the limit passes.
    Limits(io_chunk_bytes=1024, max_allocation_bytes=1024).validate()
    Limits().validate()


@pytest.mark.parametrize(
    ("method", "arguments", "resource"),
    [
        ("check_allocation", (5,), "allocation bytes"),
        ("check_input_size", (5,), "input bytes"),
        ("check_pages", (5,), "pages"),
        ("check_image_pixels", (5,), "image pixels"),
        ("check_symbols", (5,), "symbols"),
        ("check_bookmarks", (5,), "bookmarks"),
        ("check_output_bytes", (5,), "output bytes"),
    ],
)
def test_checks_compare_strictly_and_report_the_resource(method, arguments, resource):
    limits = Limits(
        max_allocation_bytes=4,
        max_input_bytes=4,
        max_pages=4,
        max_bookmarks=4,
        max_image_pixels=4,
        max_symbols=4,
        max_output_bytes=4,
    )
    check = getattr(limits, method)
    with pytest.raises(LimitExceededError) as rejected:
        check(*arguments)
    error = rejected.value
    assert error.kind is ErrorKind.LIMIT_EXCEEDED
    assert (error.resource, error.limit, error.attempted) == (resource, 4, 5)
    # Every check is unlocated: no offset, no context, no reason.
    assert (error.offset, error.reason) == (None, "")
    assert error.context == NoContext()
    assert str(error) == f"{resource} limit exceeded: maximum 4, attempted 5"
    # Equality passes.
    check(4)
    check(0)


def test_each_check_reads_and_reports_its_own_field():
    """limits.rs:68-136: every check compares with its own field and names that
    field's value as the limit, whatever the other fields hold."""
    limits = Limits(
        max_allocation_bytes=11,
        max_input_bytes=12,
        max_pages=13,
        max_bookmarks=14,
        max_image_pixels=15,
        max_symbols=16,
        max_output_bytes=17,
    )
    for method, resource, own in (
        ("check_allocation", "allocation bytes", 11),
        ("check_input_size", "input bytes", 12),
        ("check_pages", "pages", 13),
        ("check_bookmarks", "bookmarks", 14),
        ("check_image_pixels", "image pixels", 15),
        ("check_symbols", "symbols", 16),
        ("check_output_bytes", "output bytes", 17),
    ):
        check = getattr(limits, method)
        check(own)  # equal to its own limit passes, though above other fields
        with pytest.raises(LimitExceededError) as rejected:
            check(own + 1)
        error = rejected.value
        assert (error.resource, error.limit, error.attempted) == (resource, own, own + 1)


def test_validate_reports_the_chunk_ceiling_before_the_allocation_limit():
    """limits.rs:54-66: the chunk ceiling is checked before `check_allocation`,
    so a configuration breaking both reports "I/O chunk bytes"."""
    with pytest.raises(LimitExceededError) as rejected:
        Limits(io_chunk_bytes=MAX_IO_CHUNK + 1, max_allocation_bytes=1).validate()
    assert rejected.value.resource == "I/O chunk bytes"


def test_check_output_bytes_counts_the_operation_total():
    limits = Limits(max_output_bytes=10)
    limits.check_output_bytes(10)
    with pytest.raises(LimitExceededError) as rejected:
        limits.check_output_bytes(11)
    assert (rejected.value.limit, rejected.value.attempted) == (10, 11)


def test_allocation_refused_reports_the_allocation_limit():
    limits = Limits(max_allocation_bytes=100)
    error = limits.allocation_refused("payload bytes", 100)
    assert (error.resource, error.limit, error.attempted) == ("payload bytes", 100, 100)
    assert error.offset is None
    assert error.context == NoContext()


def test_context_bank_applies_the_allocation_limit():
    """arith.rs:155-184, adapted to the type-0 entry point."""
    with pytest.raises(LimitExceededError) as rejected:
        ContextBank(limits=Limits(max_allocation_bytes=1))
    error = rejected.value
    assert (error.resource, error.limit, error.attempted) == (
        "allocation bytes",
        1,
        CONTEXT_COUNT * 2,
    )
    assert error.offset is None
    bank = ContextBank(limits=Limits(max_allocation_bytes=CONTEXT_COUNT * 2))
    assert len(bank.state_index) == CONTEXT_COUNT
    bank.state_index[1] = 7
    bank.reset()
    assert (bank.state_index[1], bank.mps[1]) == (0, False)
    with pytest.raises(MalformedError) as wrong_count:
        ContextBank(0)
    assert wrong_count.value.reason == "expected exactly 1024 arithmetic contexts"
    assert wrong_count.value.offset == 0
    assert wrong_count.value.context == HNC8


def test_arithmetic_decoder_validates_the_span_before_the_input():
    """qm.rs:237-272."""
    bank = ContextBank()
    with pytest.raises(MalformedError) as overflow:
        ArithmeticDecoder([0, 0, 0], U64_MAX, 2, bank)
    assert overflow.value.offset == U64_MAX
    assert overflow.value.reason == "coded span end overflows u64"
    with pytest.raises(LimitExceededError) as oversized:
        ArithmeticDecoder([0, 0, 0], 1, 3, bank, limits=Limits(max_input_bytes=2))
    error = oversized.value
    assert (error.resource, error.limit, error.attempted, error.offset) == ("input bytes", 2, 3, 1)
    assert error.context == NoContext()
    assert str(error) == "input bytes limit exceeded at byte 1: maximum 2, attempted 3"
    # A rejected span leaves the adapted contexts alone.
    bank.state_index[1] = 3
    with pytest.raises(MalformedError):
        ArithmeticDecoder([0, 0, 0], 2, 2, bank)
    assert bank.state_index[1] == 3
    with pytest.raises(ValueError):
        ArithmeticDecoder([0, 0, 0], -1, 1, bank)
    with pytest.raises(ValueError):
        ArithmeticDecoder([0, 0, 0], 0, -1, bank)


def test_checked_info_reports_each_limit_with_its_resource():
    header = image(9, 1)[:DIB_BYTES]
    assert TYPE0_WORKING_FIXED_BYTES == 2726
    with pytest.raises(LimitExceededError) as allocation:
        checked_info(header, 17, Limits(max_allocation_bytes=100))
    error = allocation.value
    assert (error.resource, error.limit, error.attempted, error.offset) == (
        "working allocation bytes",
        100,
        4 * 3 + 2726,
        21,
    )
    with pytest.raises(LimitExceededError) as output:
        checked_info(header, 17, Limits(max_output_bytes=3))
    assert (output.value.resource, output.value.attempted, output.value.offset) == (
        "output bytes",
        4,
        21,
    )
    with pytest.raises(LimitExceededError) as pixels:
        checked_info(header, 17, Limits(max_image_pixels=8))
    assert (pixels.value.resource, pixels.value.limit, pixels.value.attempted) == (
        "image pixels",
        8,
        9,
    )
    assert (
        str(pixels.value) == "HN/C8 image pixels limit exceeded at byte 21: maximum 8, attempted 9"
    )
    # The pixel limit is checked before the declared size, as in jbig1.rs.
    wrong = bytearray(header)
    wrong[20:24] = struct.pack("<I", 5)
    with pytest.raises(LimitExceededError):
        checked_info(bytes(wrong), 17, Limits(max_image_pixels=8))


def test_maximal_dimensions_are_refused_by_the_pixel_limit():
    """jbig1/tests.rs:856-881."""
    biggest = 2**31 - 1
    header = image(biggest, biggest)[:DIB_BYTES]
    with pytest.raises(LimitExceededError) as rejected:
        checked_info(header, 100)
    error = rejected.value
    assert (error.offset, error.resource) == (104, "image pixels")
    assert (error.limit, error.attempted) == (12_000_000, biggest * biggest)


def test_check_span_orders_cancellation_type_and_bounds():
    """jbig1.rs:247-280 and jbig1/tests.rs:382-417, 787-854."""
    payload = image(3, 1, b"\x00\x00\x00")
    span = Type0Span(0, 0, len(payload))
    check_span(len(payload), span)
    with pytest.raises(OperationCancelledError) as cancelled_error:
        check_span(len(payload), span, cancellation=CancelAfter.always())
    assert cancelled_error.value.offset == 0
    assert cancelled_error.value.context == HNC8
    assert str(cancelled_error.value) == "operation cancelled in HN/C8 at byte 0"
    for record_type in (1, 2, 3, 2**32 - 1):
        with pytest.raises(UnsupportedFormatError) as wrong_type:
            check_span(len(payload), Type0Span(record_type, 0, len(payload)))
        error = wrong_type.value
        assert (error.offset, error.reason, error.context) == (0, "HN/C8 image record type", HNC8)
        assert str(error) == "unsupported HN/C8 at byte 0: HN/C8 image record type"
    with pytest.raises(MalformedError) as overflow:
        check_span(0, Type0Span(0, U64_MAX, 1))
    assert (overflow.value.offset, overflow.value.reason) == (
        U64_MAX,
        "image span end overflows u64",
    )
    with pytest.raises(TruncatedError) as short:
        check_span(len(payload), Type0Span(0, 5, DIB_BYTES))
    error = short.value
    assert (error.offset, error.expected, error.available, error.reason) == (
        53,
        49,
        48,
        "DIB and coded bytes",
    )
    assert error.context == HNC8
    assert (
        str(error)
        == "truncated HN/C8 at byte 53: DIB and coded bytes: expected 49 bytes, available 48"
    )
    with pytest.raises(MalformedError) as outside:
        check_span(len(payload) - 1, span)
    assert (outside.value.offset, outside.value.reason) == (0, "image span is outside the source")
    with pytest.raises(LimitExceededError) as oversized:
        check_span(len(payload), span, Limits(max_input_bytes=len(payload) - 1))
    error = oversized.value
    assert (error.resource, error.limit, error.attempted, error.offset) == (
        "image span bytes",
        len(payload) - 1,
        len(payload),
        0,
    )


def test_decode_entry_points_run_the_preflight_with_the_limits():
    """The limit errors reach a caller of `decode_type0` located in HN/C8."""
    payload = image(9, 1, b"\x00\x00\x00")
    with pytest.raises(LimitExceededError) as rejected:
        decode_type0_image(payload, limits=Limits(max_input_bytes=len(payload) - 1))
    assert (rejected.value.resource, rejected.value.offset) == ("image span bytes", 0)
    with pytest.raises(LimitExceededError) as pixels:
        decode_type0_image(payload, limits=Limits(max_image_pixels=8), image_offset=17)
    assert (pixels.value.resource, pixels.value.offset) == ("image pixels", 21)
    with pytest.raises(OperationCancelledError):
        decode_type0_image(payload, cancellation=CancelAfter.always())
    with pytest.raises(UnsupportedFormatError):
        decode_type0_image(image(9, 1, b"\x00\x00\x00", planes=2), image_offset=17)
    # An image offset shifts every reported position.
    with pytest.raises(UnsupportedFormatError) as planes:
        decode_type0_image(image(9, 1, b"\x00\x00\x00", planes=2), image_offset=17)
    assert (planes.value.offset, planes.value.reason) == (17 + 12, "DIB planes")
    assert str(planes.value) == "unsupported HN/C8 at byte 29: DIB planes"
    # The declared size is checked after the pixel limit.
    with pytest.raises(MalformedError) as declared:
        decode_type0_image(image(9, 3, b"\x00\x00\x00", declared_size=13))
    assert (declared.value.offset, declared.value.reason) == (
        20,
        "DIB image size differs from stride times height",
    )


def test_a_truncated_image_is_reported_at_its_end():
    with pytest.raises(TruncatedError) as rejected:
        decode_type0_image(b"\x28\x00\x00\x00", image_offset=5)
    error = rejected.value
    assert (error.offset, error.expected, error.available) == (9, 49, 4)


def test_unlocated_errors_are_distinct_from_limit_errors():
    assert invalid("x").kind is ErrorKind.MALFORMED
    assert limit("r", 1, 2).kind is ErrorKind.LIMIT_EXCEEDED
    assert isinstance(limit("r", 1, 2), LimitExceededError)
    assert not isinstance(invalid("x"), LimitExceededError)
