"""Bounded I/O: ports of the io.rs tests and the source, payload and counting contracts."""

from __future__ import annotations

import errno
import io
import pathlib
import threading

import pytest

from caj2pdf_py.core.error import (
    U64_MAX,
    ErrorKind,
    IoFailureError,
    LimitExceededError,
    MalformedError,
    NoContext,
    OperationCancelledError,
    TruncatedError,
    cancelled,
    invalid,
    malformed,
    to_os_error,
)
from caj2pdf_py.core.iosrc import (
    NEVER_CANCEL,
    ByteCounter,
    BytesSource,
    CancelAfter,
    CountingSource,
    EventCancellation,
    FileSource,
    NeverCancel,
    Payload,
    read_exact_at,
    read_payload,
    write_all,
    write_counted,
)
from caj2pdf_py.core.limits import MAX_IO_CHUNK, Limits


class ShortSource:
    """A source that returns at most `limit` bytes per read, recording every request."""

    def __init__(self, data: bytes, limit: int, size: int | None = None) -> None:
        self._data = data
        self._limit = limit
        self._size = len(data) if size is None else size
        self.reads: list[tuple[int, int]] = []

    def size(self) -> int:
        return self._size

    def read_at(self, offset: int, length: int) -> bytes:
        if offset > len(self._data):
            raise invalid("read starts beyond source size")
        self.reads.append((offset, length))
        count = min(length, self._limit, len(self._data) - offset)
        return self._data[offset : offset + count]


class OverreportingSource:
    """A source that returns one byte more than requested."""

    def __init__(self, data: bytes = b"abcdef") -> None:
        self._data = data

    def size(self) -> int:
        return len(self._data)

    def read_at(self, offset: int, length: int) -> bytes:
        return self._data[offset : offset + length + 1]


class HugeSource:
    """A source whose size is the u64 maximum and whose reads return zero bytes."""

    def size(self) -> int:
        return U64_MAX

    def read_at(self, offset: int, length: int) -> bytes:
        return b""


class Bounded:
    """A sink that accepts at most `limit` bytes in total, then fails."""

    def __init__(self, limit: int) -> None:
        self.bytes = bytearray()
        self.limit = limit

    def write(self, data: bytes) -> int:
        count = min(len(data), self.limit - len(self.bytes))
        if count == 0:
            raise OSError("sink full")
        self.bytes.extend(data[:count])
        return count


class Trickle:
    """A sink that accepts one byte per write."""

    def __init__(self) -> None:
        self.bytes = bytearray()

    def write(self, data: bytes) -> int:
        self.bytes.append(data[0])
        return 1


class ZeroSink:
    """A sink that accepts nothing: Rust's `Ok(0)`."""

    def __init__(self, result: int | None = 0) -> None:
        self.result = result

    def write(self, data: bytes) -> int | None:
        return self.result


# ---------------------------------------------------------------- sources


def test_bytes_source_is_a_source_of_its_own_length():
    source = BytesSource(b"abcdef")
    assert source.size() == 6
    assert source.read_at(1, 4) == b"bcde"
    assert source.read_at(4, 10) == b"ef"  # a short read at the end
    assert source.read_at(6, 1) == b""  # the end itself is allowed
    assert source.read_at(0, 0) == b""
    with pytest.raises(MalformedError) as beyond:
        source.read_at(7, 1)
    assert beyond.value.reason == "read starts beyond source size"
    with pytest.raises(MalformedError) as negative:
        source.read_at(-1, 1)
    assert negative.value.reason == "read starts beyond source size"
    with pytest.raises(ValueError):
        source.read_at(0, -1)


def test_bytes_source_accepts_bytes_bytearrays_and_memoryviews():
    for data in (b"abc", bytearray(b"abc"), memoryview(b"abc")):
        source = BytesSource(data)
        assert (source.size(), source.read_at(1, 5)) == (3, b"bc")


def test_file_source_snapshots_the_size_and_reads_at_offsets(tmp_path):
    path = tmp_path / "sample.bin"
    path.write_bytes(b"hello world")
    with FileSource(path) as source:
        assert source.size() == 11
        assert source.read_at(6, 5) == b"world"
        assert source.read_at(11, 1) == b""
        with pytest.raises(MalformedError) as beyond:
            source.read_at(12, 1)
        assert beyond.value.reason == "read starts beyond source size"
        with pytest.raises(LimitExceededError) as too_big:
            source.read_at(0, MAX_IO_CHUNK + 1)
        assert too_big.value.resource == "I/O request bytes"
    # A caller-owned handle stays open; its position was restored.
    handle = io.BytesIO(b"abc")
    source = FileSource(handle)
    assert (source.size(), handle.tell()) == (3, 0)
    source.close()
    assert not handle.closed
    with pytest.raises(IoFailureError) as missing:
        FileSource(tmp_path / "missing.bin")
    assert isinstance(missing.value.__cause__, FileNotFoundError)
    assert (missing.value.offset, missing.value.reason) == (None, "")


def test_file_source_reports_io_errors_as_unlocated_io_failures():
    class Closed(io.BytesIO):
        def seek(self, *args: object) -> int:
            raise OSError(errno.EIO, "seek failed")

    with pytest.raises(IoFailureError) as failed:
        FileSource(Closed(b"abc"))
    error = failed.value
    assert error.kind is ErrorKind.IO
    assert error.context == NoContext()
    assert error.__cause__ is not None
    assert error.error.errno == errno.EIO


def test_file_source_closes_owned_handle_when_size_probe_fails(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "probe.bin"
    path.write_bytes(b"abc")
    opened: list[io.BytesIO] = []

    class FailingOwned(io.BytesIO):
        def seek(self, *args: object) -> int:
            raise OSError(errno.ESPIPE, "illegal seek")

    def fake_open(*args: object, **kwargs: object) -> FailingOwned:
        handle = FailingOwned(b"abc")
        opened.append(handle)
        return handle

    monkeypatch.setattr("builtins.open", fake_open)
    with pytest.raises(IoFailureError):
        FileSource(path)
    assert len(opened) == 1
    assert opened[0].closed


# ---------------------------------------------------------------- payload


def test_payload_addresses_its_bytes_in_source_coordinates():
    payload = Payload(3, b"abc")
    assert (payload.offset, payload.data, payload.end(), payload.size()) == (3, b"abc", 6, 6)
    assert payload.get(3, 3) == b"abc"
    assert payload.get(4, 2) == b"bc"
    assert payload.get(6, 0) == b""  # zero length at the end
    assert payload.get(2, 1) is None  # before the payload
    assert payload.get(5, 2) is None  # past the end
    assert payload.get(7, 0) is None
    assert payload.get(3, -1) is None
    assert payload.read_at(4, 1) == b"b"
    assert payload.read_at(3, 1) == b"a"  # the first byte: checked_sub allows equality
    assert payload.read_at(6, 1) == b""
    with pytest.raises(MalformedError) as before:
        payload.read_at(2, 1)
    assert before.value.reason == "read starts before the payload"
    with pytest.raises(MalformedError) as beyond:
        payload.read_at(7, 1)
    assert beyond.value.reason == "read starts beyond source size"
    assert Payload.from_bytes(b"x") == Payload(0, b"x")
    assert Payload() == Payload(0, b"")


def test_payload_end_must_fit_a_u64():
    with pytest.raises(MalformedError) as overflow:
        Payload(U64_MAX, b"ab")
    assert overflow.value.reason == "payload end overflows 64-bit offset"
    assert Payload(U64_MAX - 2, b"ab").end() == U64_MAX
    assert Payload(0, memoryview(b"ab")).data == b"ab"
    with pytest.raises(ValueError):
        Payload(-1, b"")


# ---------------------------------------------------------------- read_exact_at


def test_read_exact_at_fills_across_short_reads():
    source = ShortSource(b"abcdef", 2)
    assert read_exact_at(source, 1, 5, Limits()) == b"bcdef"
    assert source.reads == [(1, 5), (3, 3), (5, 1)]
    assert read_exact_at(source, 0, 0, Limits()) == b""
    assert len(source.reads) == 3  # a zero-length read touches no source


def test_read_exact_at_reports_a_range_past_the_source():
    source = BytesSource(b"abc")
    with pytest.raises(TruncatedError) as rejected:
        read_exact_at(source, 1, 5, Limits())
    error = rejected.value
    assert (error.offset, error.expected, error.available) == (1, 5, 2)
    assert str(error) == "truncated input at byte 1: expected 5 bytes, available 2"
    with pytest.raises(MalformedError) as beyond:
        read_exact_at(source, 4, 0, Limits())
    assert beyond.value.reason == "range starts beyond source size"
    with pytest.raises(MalformedError) as overflow:
        read_exact_at(HugeSource(), U64_MAX, 1, Limits())
    assert overflow.value.reason == "range end overflows 64-bit offset"
    read_exact_at(BytesSource(b"abc"), 3, 0, Limits())  # the end with nothing to read


def test_read_exact_at_reports_a_zero_read_before_the_end():
    source = ShortSource(b"abc", 2, size=10)
    with pytest.raises(TruncatedError) as rejected:
        read_exact_at(source, 0, 5, Limits())
    error = rejected.value
    assert (error.offset, error.expected, error.available) == (0, 5, 3)
    assert source.reads == [(0, 5), (2, 3), (3, 2)]


def test_read_exact_at_rejects_a_request_over_the_chunk():
    with pytest.raises(LimitExceededError) as rejected:
        read_exact_at(BytesSource(b"abcdef"), 0, 5, Limits(io_chunk_bytes=4))
    error = rejected.value
    assert (error.resource, error.limit, error.attempted, error.offset) == (
        "I/O request bytes",
        4,
        5,
        None,
    )
    assert str(error) == "I/O request bytes limit exceeded: maximum 4, attempted 5"


def test_read_exact_at_checks_the_input_size_before_the_chunk():
    limits = Limits(io_chunk_bytes=4, max_input_bytes=3)
    with pytest.raises(LimitExceededError) as rejected:
        read_exact_at(BytesSource(b"abcdef"), 0, 5, limits)
    assert rejected.value.resource == "input bytes"
    assert (rejected.value.limit, rejected.value.attempted) == (3, 5)
    # A read within both bounds succeeds.
    assert read_exact_at(BytesSource(b"abcd"), 0, 3, limits) == b"abc"


def test_read_exact_at_checks_the_range_before_cancellation():
    signal = CancelAfter.always()
    with pytest.raises(MalformedError):
        read_exact_at(BytesSource(b"abc"), 4, 0, Limits(), signal)
    assert signal.queries == 0


def test_read_exact_at_cancellation_points():
    # A zero-length read makes exactly one cancellation check, before any read.
    signal = CancelAfter(0)
    with pytest.raises(OperationCancelledError):
        read_exact_at(BytesSource(b"abc"), 0, 0, Limits(), signal)
    assert signal.queries == 1
    signal = CancelAfter(1)
    assert read_exact_at(BytesSource(b"abc"), 0, 0, Limits(), signal) == b""
    assert signal.queries == 1
    # The check after the first read trips even though the read completed.
    signal = CancelAfter(1)
    with pytest.raises(OperationCancelledError):
        read_exact_at(BytesSource(b"abc"), 0, 3, Limits(), signal)
    assert signal.queries == 2
    # Short reads of two bytes over five: one check before and one after each
    # of the three reads; the last check, after the final read, still counts.
    for allowed, trips in ((3, True), (4, False)):
        signal = CancelAfter(allowed)
        source = ShortSource(b"abcdef", 2)
        if trips:
            with pytest.raises(OperationCancelledError):
                read_exact_at(source, 0, 5, Limits(), signal)
        else:
            assert read_exact_at(source, 0, 5, Limits(), signal) == b"abcde"
        assert signal.queries == 4


def test_read_exact_at_rejects_a_source_that_overreports():
    with pytest.raises(MalformedError) as rejected:
        read_exact_at(OverreportingSource(), 0, 3, Limits())
    assert rejected.value.reason == "source reported more bytes than requested"


def test_read_exact_at_converts_a_raw_os_error_and_returns_carried_errors():
    class Failing(BytesSource):
        def read_at(self, offset: int, length: int) -> bytes:
            raise OSError(errno.EIO, "read failed")

    with pytest.raises(IoFailureError) as failed:
        read_exact_at(Failing(b"abc"), 0, 1, Limits())
    error = failed.value
    assert (error.offset, error.reason, error.context) == (None, "", NoContext())
    assert error.__cause__ is not None
    assert error.error.errno == errno.EIO
    assert str(error) == "I/O error: [Errno 5] read failed"

    class Carrying(BytesSource):
        def read_at(self, offset: int, length: int) -> bytes:
            raise to_os_error(malformed(5, "carried"))

    with pytest.raises(MalformedError) as carried:
        read_exact_at(Carrying(b"abc"), 0, 1, Limits())
    assert (carried.value.offset, carried.value.reason, carried.value.context) == (
        5,
        "carried",
        NoContext(),
    )
    assert carried.value.__cause__ is None


# ---------------------------------------------------------------- read_payload


def test_read_payload_reads_in_chunks_of_the_io_chunk():
    source = ShortSource(b"0123456789", 10)
    payload = read_payload(source, 3, 5, Limits(io_chunk_bytes=2))
    assert (payload.offset, payload.data) == (3, b"34567")
    assert source.reads == [(3, 2), (5, 2), (7, 1)]
    payload = read_payload(source, 0, 10, Limits())
    assert payload.data == b"0123456789"
    assert source.reads[-1] == (0, 10)


def test_read_payload_checks_the_allocation_limit_first():
    source = BytesSource(b"abcdef")
    with pytest.raises(LimitExceededError) as rejected:
        read_payload(source, 0, 5, Limits(max_allocation_bytes=4, io_chunk_bytes=1))
    error = rejected.value
    assert (error.resource, error.limit, error.attempted) == ("allocation bytes", 4, 5)
    assert (error.offset, error.reason) == (None, "")
    read_payload(source, 0, 4, Limits(max_allocation_bytes=4, io_chunk_bytes=1))


def test_read_payload_zero_length_touches_neither_source_nor_cancellation():
    signal = CancelAfter(0)
    payload = read_payload(BytesSource(b"abc"), 2, 0, Limits(), signal)
    assert (payload.offset, payload.data, payload.end()) == (2, b"", 2)
    assert signal.queries == 0


def test_read_payload_reports_a_refused_allocation():
    with pytest.raises(LimitExceededError) as rejected:
        read_payload(BytesSource(b""), 0, 2**62, Limits(max_allocation_bytes=U64_MAX))
    error = rejected.value
    assert (error.resource, error.limit, error.attempted) == ("payload bytes", U64_MAX, 2**62)


def test_read_payload_propagates_read_errors_unlocated():
    with pytest.raises(TruncatedError) as rejected:
        read_payload(BytesSource(b"abc"), 1, 5, Limits())
    assert (rejected.value.offset, rejected.value.expected, rejected.value.available) == (1, 5, 2)
    assert rejected.value.context == NoContext()
    with pytest.raises(OperationCancelledError) as cancelled_error:
        read_payload(BytesSource(b"abc"), 0, 2, Limits(), CancelAfter(1))
    assert cancelled_error.value.context == NoContext()


# ---------------------------------------------------------------- counting


def test_counting_source_counts_successful_reads_and_saturates():
    counter = ByteCounter()
    source = CountingSource(BytesSource(b"abc"), counter)
    assert source.size() == 3
    assert source.read_at(0, 2) == b"ab"
    assert counter.value == 2
    with pytest.raises(MalformedError):
        source.read_at(9, 1)
    assert counter.value == 2  # a failing read counts nothing
    counter.value = U64_MAX
    assert source.read_at(2, 1) == b"c"
    assert counter.value == U64_MAX
    assert ByteCounter(5).value == 5
    with pytest.raises(ValueError):
        ByteCounter(-1)
    counter = ByteCounter(U64_MAX - 1)
    counter.saturating_add(3)
    assert counter.value == U64_MAX
    assert CountingSource(BytesSource(b"a")).bytes_read.value == 0


def test_counting_source_passes_an_overread_on_uncounted_or_rejects_it():
    counter = ByteCounter()
    source = CountingSource(OverreportingSource(), counter)
    assert source.read_at(0, 3) == b"abcd"  # left for read_exact_at to reject
    assert counter.value == 0
    with pytest.raises(MalformedError) as rejected:
        read_exact_at(source, 0, 3, Limits())
    assert rejected.value.reason == "source reported more bytes than requested"
    reason = "CAJ source reported more bytes than requested"
    rejecting = CountingSource(OverreportingSource(), counter).rejecting_overread(reason)
    assert rejecting is not None
    with pytest.raises(MalformedError) as rejected:
        rejecting.read_at(0, 3)
    assert (rejected.value.reason, rejected.value.offset, counter.value) == (reason, None, 0)
    assert rejecting.read_at(1, 10) == b"bcdef"  # a short read counts
    assert counter.value == 5


# ---------------------------------------------------------------- write_counted


def chunked(chunk: int) -> Limits:
    return Limits(io_chunk_bytes=chunk)


def test_counted_writes_check_the_output_limit_before_the_first_byte():
    """io.rs:345-375."""
    sink = io.BytesIO()
    limits = Limits(max_output_bytes=5)
    counter = ByteCounter(4)
    with pytest.raises(LimitExceededError) as rejected:
        write_counted(sink, b"xy", limits, counter)
    error = rejected.value
    assert (error.resource, error.limit, error.attempted, error.offset) == (
        "output bytes",
        5,
        6,
        None,
    )
    assert (counter.value, sink.getvalue()) == (4, b"")
    counter = ByteCounter(U64_MAX)
    with pytest.raises(MalformedError) as overflow:
        write_counted(sink, b"x", Limits(), counter)
    assert overflow.value.reason == "output byte count overflows 64 bits"
    assert str(overflow.value) == "invalid input: output byte count overflows 64 bits"
    assert sink.getvalue() == b""


def test_counted_writes_count_completed_chunks_before_a_failure():
    """io.rs:377-394."""
    sink = Bounded(3)
    counter = ByteCounter()
    with pytest.raises(IoFailureError) as failed:
        write_counted(sink, b"abcde", chunked(2), counter)
    error = failed.value
    assert (error.offset, error.reason, error.context) == (None, "", NoContext())
    assert error.__cause__ is not None
    assert str(error) == "I/O error: sink full"
    assert (counter.value, bytes(sink.bytes)) == (2, b"abc")


def test_counted_writes_observe_cancellation_between_chunks():
    """io.rs:396-410."""
    sink = io.BytesIO()
    counter = ByteCounter()
    signal = CancelAfter(1)  # the check before the first chunk passes; the one after it trips
    with pytest.raises(OperationCancelledError):
        write_counted(sink, b"abc", chunked(1), counter, signal)
    assert (counter.value, sink.getvalue()) == (1, b"a")
    signal = CancelAfter(3)
    write_counted(sink, b"ab", chunked(1), counter, signal)
    assert (counter.value, sink.getvalue(), signal.queries) == (3, b"aab", 3)
    with pytest.raises(OperationCancelledError):
        write_counted(io.BytesIO(), b"a", chunked(1), ByteCounter(), CancelAfter(0))


def test_core_errors_cross_an_io_write_adapter_unchanged():
    """io.rs:412-435, through a sink that raises the adapter's OSError."""

    class Carrying:
        def __init__(self, error: OSError) -> None:
            self.error = error

        def write(self, data: bytes) -> int:
            raise self.error

    carried = to_os_error(cancelled())
    with pytest.raises(OperationCancelledError) as cancelled_error:
        write_counted(Carrying(carried), b"x", Limits(), ByteCounter())
    assert cancelled_error.value.context == NoContext()
    plain = OSError("disk failed")
    with pytest.raises(IoFailureError) as failed:
        write_counted(Carrying(plain), b"x", Limits(), ByteCounter())
    assert failed.value.error is plain
    broken = to_os_error(IoFailureError(OSError(errno.EPIPE, "x")))
    with pytest.raises(IoFailureError) as piped:
        write_counted(Carrying(broken), b"x", Limits(), ByteCounter())
    assert piped.value.error.errno == errno.EPIPE
    # A located core error keeps its location through the adapter.
    located = to_os_error(malformed(7, "synthetic sink failure").in_caj(None))
    with pytest.raises(MalformedError) as synthetic:
        write_counted(Carrying(located), b"x", Limits(), ByteCounter())
    assert (synthetic.value.offset, synthetic.value.reason) == (7, "synthetic sink failure")
    assert str(synthetic.value) == "malformed CAJ at byte 7: synthetic sink failure"


def test_write_all_loops_over_partial_and_interrupted_writes():
    sink = Trickle()
    write_all(sink, b"abc")
    assert bytes(sink.bytes) == b"abc"

    class Interrupted(Trickle):
        interrupted = True

        def write(self, data: bytes) -> int:
            if self.interrupted:
                self.interrupted = False
                raise InterruptedError(errno.EINTR, "interrupted")
            return super().write(data)

    sink = Interrupted()
    write_all(sink, b"ab")
    assert bytes(sink.bytes) == b"ab"
    sink = io.BytesIO()
    write_all(sink, b"")
    assert sink.getvalue() == b""


@pytest.mark.parametrize("result", [0, None])
def test_write_all_rejects_a_write_that_accepts_nothing(result):
    with pytest.raises(IoFailureError) as rejected:
        write_all(ZeroSink(result), b"x")
    assert str(rejected.value) == "I/O error: failed to write whole buffer"


def test_write_all_rejects_a_sink_that_overreports():
    class Greedy:
        def write(self, data: bytes) -> int:
            return len(data) + 1

    with pytest.raises(ValueError):
        write_all(Greedy(), b"x")


def test_write_counted_empty_data_still_checks_limit_and_cancellation():
    sink = io.BytesIO()
    counter = ByteCounter()
    with pytest.raises(OperationCancelledError):
        write_counted(sink, b"", Limits(), counter, CancelAfter(0))
    signal = CancelAfter(1)
    write_counted(sink, b"", Limits(), counter, signal)
    assert (signal.queries, counter.value, sink.getvalue()) == (1, 0, b"")


def test_write_counted_accepts_bytearrays_and_memoryviews():
    sink = io.BytesIO()
    counter = ByteCounter()
    write_counted(sink, bytearray(b"ab"), chunked(1), counter)
    write_counted(sink, memoryview(b"cd"), chunked(1), counter)
    assert (sink.getvalue(), counter.value) == (b"abcd", 4)


# ---------------------------------------------------------------- cancellation


def test_never_cancel_and_event_cancellation():
    assert NeverCancel().is_cancelled() is False
    assert NEVER_CANCEL.is_cancelled() is False
    event = threading.Event()
    signal = EventCancellation(event)
    assert signal.is_cancelled() is False
    event.set()
    assert signal.is_cancelled() is True


def test_cancel_after_counts_every_query():
    signal = CancelAfter(2)
    assert [signal.is_cancelled() for _ in range(4)] == [False, False, True, True]
    assert signal.queries == 4
    assert CancelAfter.always().is_cancelled() is True
    assert CancelAfter.never().is_cancelled() is False
    with pytest.raises(TypeError):
        CancelAfter("1")  # type: ignore[arg-type]


def test_file_source_admits_a_request_of_exactly_the_hard_ceiling() -> None:
    """native.rs:37-42: only a request longer than MAX_IO_CHUNK is refused; a file
    shorter than the request answers with the bytes it has."""
    source = FileSource(io.BytesIO(b"abc"))
    assert source.read_at(0, MAX_IO_CHUNK) == b"abc"
    with pytest.raises(LimitExceededError) as oversized:
        source.read_at(0, MAX_IO_CHUNK + 1)
    assert (oversized.value.resource, oversized.value.limit, oversized.value.attempted) == (
        "I/O request bytes",
        MAX_IO_CHUNK,
        MAX_IO_CHUNK + 1,
    )
