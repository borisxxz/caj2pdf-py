"""Bounded, positioned I/O: sources, payloads, counted reads and writes.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/io.rs` (MIT licence);
`FileSource` ports the `SeekableSource` adapter of `native.rs`, and
`CancelAfter` the test helper of `test_support.rs`.

Rust reads into a caller's buffer and returns a count.  Python cannot write
into `bytes`, so a `RangedSource.read_at(offset, length)` returns the bytes
it read and the count is their length.  Short reads are allowed as in Rust,
including zero at the end of the input; the helpers reject a source that
reports more bytes than requested exactly as io.rs does.  Rust integer
widths are kept explicit: offsets and counters are checked against 64 bits
where the Rust code relies on a checked conversion.
"""

from __future__ import annotations

import operator
import os
import threading
from dataclasses import dataclass
from typing import BinaryIO, NoReturn, Protocol, Self

from .error import U64_MAX, IoFailureError, from_os_error, invalid, limit, truncated
from .error import cancelled as _cancelled
from .limits import MAX_IO_CHUNK, Limits


class Cancellation(Protocol):
    """A platform-provided cancellation signal, checked between rows, pages and I/O chunks."""

    def is_cancelled(self) -> bool: ...


class NeverCancel:
    """A cancellation signal for operations that cannot be cancelled (io.rs:202-210)."""

    def is_cancelled(self) -> bool:
        return False


NEVER_CANCEL = NeverCancel()
"""The shared signal that never trips."""


class EventCancellation:
    """A cancellation signal backed by a `threading.Event`: cancelled once the event is set."""

    def __init__(self, event: threading.Event) -> None:
        self._event = event

    def is_cancelled(self) -> bool:
        return self._event.is_set()


class CancelAfter:
    """Allows the first `allowed` cancellation queries and reports cancellation from then on,
    counting every query (test_support.rs:32-73)."""

    def __init__(self, allowed: int) -> None:
        self._allowed = operator.index(allowed)
        self._queries = 0

    @classmethod
    def never(cls) -> Self:
        """A signal that never trips; use it to count a run's checkpoints."""
        return cls(U64_MAX)

    @classmethod
    def always(cls) -> Self:
        """A signal that is cancelled from the first query."""
        return cls(0)

    @property
    def queries(self) -> int:
        """The number of cancellation queries observed so far."""
        return self._queries

    def is_cancelled(self) -> bool:
        query = self._queries
        self._queries += 1
        return query >= self._allowed


def check_cancelled(cancellation: Cancellation) -> None:
    """Raise the unlocated `Cancelled` error when the signal trips (io.rs:212-218)."""
    if cancellation.is_cancelled():
        raise _cancelled()


class RangedSource(Protocol):
    """A source with a stable size snapshot and positioned reads (io.rs:15-18).

    `size()` is a stable snapshot for one operation.  `read_at` reads at an
    absolute offset and may return fewer bytes than requested, including zero
    at the end of the input; it must never return more than `length` bytes.
    Callers bound each request to `MAX_IO_CHUNK`.  A raw `OSError` from an
    implementation is converted by the helpers below, as Rust's `?` converts
    an `io::Error`.
    """

    def size(self) -> int: ...

    def read_at(self, offset: int, length: int) -> bytes: ...


class ByteSink(Protocol):
    """A writable binary stream; `write` returns the count accepted, or `None` for none."""

    def write(self, data: bytes, /) -> int | None: ...


def _length(length: int) -> int:
    """A Rust `usize` length: never negative."""
    count = operator.index(length)
    if count < 0:
        raise ValueError("length must be nonnegative")
    return count


def _offset(offset: int) -> int:
    """A Rust `u64` offset."""
    value = operator.index(offset)
    if value < 0 or value > U64_MAX:
        raise ValueError(f"offset must be in 0..{U64_MAX}")
    return value


def _rethrow(exc: OSError) -> NoReturn:
    """Convert `exc` as `From<io::Error> for Error` does and raise the result.

    Called from inside an `except OSError` block; the raise happens here, so
    a carried core error keeps `__cause__` unset while an I/O failure keeps
    the `OSError` as its cause.
    """
    error = from_os_error(exc)
    raise error from error.__cause__


def _slice_read_at(data: bytes | memoryview, offset: int, length: int) -> bytes:
    """The `RangedSource` implementation of a byte slice (io.rs:83-98).

    An offset outside `0..len(data)` starts beyond the source size; Rust
    rejects one that does not fit a `usize` the same way.
    """
    if not 0 <= offset <= len(data):
        raise invalid("read starts beyond source size")
    count = min(length, len(data) - offset)
    return bytes(data[offset : offset + count])


class BytesSource:
    """A byte slice is a source of its own length (io.rs:83-98)."""

    def __init__(self, data: bytes | bytearray | memoryview) -> None:
        self._data: memoryview = memoryview(data).cast("B")
        self._size = len(self._data)

    def size(self) -> int:
        return self._size

    def read_at(self, offset: int, length: int) -> bytes:
        # Rust converts the u64 offset to usize; a negative one cannot exist
        # there and is reported as starting beyond the source, like any other
        # offset outside the slice.
        return _slice_read_at(self._data, offset, _length(length))


class FileSource:
    """A positioned source over a path or a caller-owned binary file (`SeekableSource`, native.rs).

    The size is snapshotted at construction and the handle's position restored.
    A path opens a file this source owns and closes with `close()`; a file
    object stays the caller's and is left open.
    """

    def __init__(self, source: str | bytes | os.PathLike[str] | BinaryIO) -> None:
        handle: BinaryIO
        if isinstance(source, (str, bytes, os.PathLike)):
            self._owns = True
            try:
                handle = open(source, "rb")  # owned by this source; closed by close()
            except OSError as exc:
                _rethrow(exc)
        else:
            self._owns = False
            handle = source
        self._file = handle
        try:
            original = self._file.tell()
            self._file.seek(0, os.SEEK_END)
            size = self._file.tell()
            self._file.seek(original)
        except OSError as exc:
            if self._owns:
                self._file.close()
            _rethrow(exc)
        self._size = size

    def size(self) -> int:
        return self._size

    def read_at(self, offset: int, length: int) -> bytes:
        length = _length(length)
        if length > MAX_IO_CHUNK:
            raise limit("I/O request bytes", MAX_IO_CHUNK, length)
        if not 0 <= offset <= self._size:
            raise invalid("read starts beyond source size")
        if offset + length > U64_MAX:
            raise invalid("read end overflows 64-bit offset")
        try:
            self._file.seek(offset)
            return self._file.read(length)
        except OSError as exc:
            _rethrow(exc)

    def close(self) -> None:
        """Close the file this source opened; a caller-owned handle is left open."""
        if self._owns:
            self._file.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


@dataclass
class ByteCounter:
    """A mutable holder for an operation-wide byte counter (the Rust `&mut u64`)."""

    value: int = 0

    def __post_init__(self) -> None:
        self.value = _offset(self.value)

    def saturating_add(self, count: int) -> None:
        """Add `count`, saturating at the u64 maximum."""
        self.value = min(self.value + _length(count), U64_MAX)


class CountingSource:
    """A source adapter that adds each count its source returns to a caller-owned counter
    (io.rs:20-70).

    An inner error propagates unchanged and nothing is counted.  A count above
    the request is passed on uncounted for the caller's helper to reject,
    unless `rejecting_overread` makes this adapter reject it first.
    """

    def __init__(self, source: RangedSource, bytes_read: ByteCounter | None = None) -> None:
        self.source = source
        self.bytes_read = bytes_read if bytes_read is not None else ByteCounter()
        self._overread: str | None = None

    def rejecting_overread(self, reason: str) -> Self:
        """Reject a count above the request as an invalid-input error with `reason`."""
        self._overread = reason
        return self

    def size(self) -> int:
        return self.source.size()

    def read_at(self, offset: int, length: int) -> bytes:
        data = self.source.read_at(offset, length)
        read = len(data)
        if read <= length:
            self.bytes_read.saturating_add(read)
        elif self._overread is not None:
            raise invalid(self._overread)
        return data


@dataclass(frozen=True)
class Payload:
    """Bytes read into memory, with the source offset of their first byte (io.rs:100-162).

    The image decoders read a payload from memory but address it in source
    coordinates, so their errors keep naming source offsets.  As a source it
    has the size of its end offset; bytes before its start are not readable.
    """

    offset: int = 0
    data: bytes = b""

    def __post_init__(self) -> None:
        offset = _offset(self.offset)
        data = bytes(self.data)
        if offset + len(data) > U64_MAX:
            raise invalid("payload end overflows 64-bit offset")
        object.__setattr__(self, "offset", offset)
        object.__setattr__(self, "data", data)

    @classmethod
    def from_bytes(cls, data: bytes | bytearray | memoryview) -> Payload:
        """A payload starting at source offset zero (`From<&[u8]>`, io.rs:144-149)."""
        return cls(0, bytes(data))

    def end(self) -> int:
        """The source offset just past the last byte; checked by construction."""
        return self.offset + len(self.data)

    def get(self, start: int, length: int) -> bytes | None:
        """The `length` bytes at source offset `start`, or `None` unless all lie in this payload."""
        if start < self.offset or length < 0:
            return None
        first = start - self.offset
        last = first + length
        if last > len(self.data):
            return None
        return self.data[first:last]

    def size(self) -> int:
        return self.end()

    def read_at(self, offset: int, length: int) -> bytes:
        if offset < self.offset:
            raise invalid("read starts before the payload")
        return _slice_read_at(self.data, offset - self.offset, _length(length))


def check_range(source_size: int, offset: int, length: int) -> None:
    """The range checks of `read_exact_at` (io.rs:220-231), in order."""
    offset = _offset(offset)
    length = _length(length)
    end = offset + length
    if end > U64_MAX:
        raise invalid("range end overflows 64-bit offset")
    if offset > source_size:
        raise invalid("range starts beyond source size")
    if end > source_size:
        raise truncated(offset, length, source_size - offset)


def read_exact_at(
    source: RangedSource,
    offset: int,
    length: int,
    limits: Limits,
    cancellation: Cancellation = NEVER_CANCEL,
) -> bytes:
    """Fill one bounded range from a positioned source, tolerating short reads (io.rs:233-275).

    A request larger than the configured I/O chunk is rejected; a format
    handler must loop for larger ranges.  Only this read's length counts
    against the input limit.
    """
    offset = _offset(offset)
    length = _length(length)
    limits.check_input_size(length)
    if length > limits.io_chunk_bytes:
        raise limit("I/O request bytes", limits.io_chunk_bytes, length)
    check_range(source.size(), offset, length)
    check_cancelled(cancellation)

    parts: list[bytes] = []
    done = 0
    while done < length:
        current = offset + done
        if current > U64_MAX:
            raise invalid("read offset overflows 64-bit offset")
        remaining = length - done
        try:
            data = source.read_at(current, remaining)
        except OSError as exc:
            _rethrow(exc)
        read = len(data)
        if read > remaining:
            raise invalid("source reported more bytes than requested")
        parts.append(data)
        done += read
        check_cancelled(cancellation)
        if read == 0:
            raise truncated(offset, length, done)
    return b"".join(parts)


def read_payload(
    source: RangedSource,
    offset: int,
    length: int,
    limits: Limits,
    cancellation: Cancellation = NEVER_CANCEL,
) -> Payload:
    """Read `length` bytes at `offset` into memory, in requests of at most one I/O chunk
    (io.rs:164-194).

    The length must fit `limits.max_allocation_bytes`.  Errors from the
    reads propagate unchanged and unlocated; `length == 0` touches neither
    the source nor the cancellation signal.
    """
    offset = _offset(offset)
    length = _length(length)
    limits.check_allocation(length)
    try:
        buffer = bytearray(length)
    except (MemoryError, OverflowError) as exc:
        raise limits.allocation_refused("payload bytes", length) from exc
    # A zero chunk size is refused by `Limits.validate` at the entry point;
    # `read_exact_at` then refuses each nonempty chunk.
    chunk_bytes = max(limits.io_chunk_bytes, 1)
    position = 0
    while position < length:
        count = min(chunk_bytes, length - position)
        at = offset + position
        if at > U64_MAX:
            raise invalid("payload offset overflows 64-bit offset")
        buffer[position : position + count] = read_exact_at(source, at, count, limits, cancellation)
        position += count
    return Payload(offset, bytes(buffer))


def write_all(sink: ByteSink, data: bytes) -> None:
    """Write all of `data`, looping over partial writes as `io::Write::write_all` does.

    A write that accepts nothing is the Rust `WriteZero` error; an
    interrupted write is retried.
    """
    position = 0
    while position < len(data):
        try:
            count = sink.write(data[position:])
        except InterruptedError:
            continue
        except OSError as exc:
            _rethrow(exc)
        if count is None or count == 0:
            raise IoFailureError(OSError("failed to write whole buffer"))
        if count > len(data) - position:
            raise ValueError("sink reported more bytes than offered")
        position += count


def write_counted(
    stream: ByteSink,
    data: bytes | bytearray | memoryview,
    limits: Limits,
    counter: ByteCounter,
    cancellation: Cancellation = NEVER_CANCEL,
) -> None:
    """Write all bytes in chunks of at most `limits.io_chunk_bytes`, checking the output
    limit before the first byte and cancellation between chunks (io.rs:277-308).

    `counter` is an operation-wide count of output bytes.  It counts every
    completed chunk, including when a later chunk or cancellation fails.
    """
    data = bytes(data)
    attempted = counter.value + len(data)
    if attempted > U64_MAX:
        raise invalid("output byte count overflows 64 bits")
    limits.check_output_bytes(attempted)
    check_cancelled(cancellation)
    # A zero chunk size is refused by `Limits.validate` at the entry point.
    chunk_bytes = max(limits.io_chunk_bytes, 1)
    for start in range(0, len(data), chunk_bytes):
        chunk = data[start : start + chunk_bytes]
        write_all(stream, chunk)
        # Bounded by `attempted` above.
        counter.value += len(chunk)
        check_cancelled(cancellation)


__all__ = [
    "NEVER_CANCEL",
    "ByteCounter",
    "ByteSink",
    "BytesSource",
    "Cancellation",
    "CancelAfter",
    "CountingSource",
    "EventCancellation",
    "FileSource",
    "NeverCancel",
    "Payload",
    "RangedSource",
    "check_cancelled",
    "check_range",
    "read_exact_at",
    "read_payload",
    "write_all",
    "write_counted",
]
