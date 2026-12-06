"""Forward-only PDF 1.7 indirect object and stream serializer.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/pdf/writer.rs` (MIT licence).
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum, auto

from ..error import U64_MAX, Caj2pdfError, from_os_error, invalid, limit
from ..iosrc import (
    NEVER_CANCEL,
    ByteCounter,
    ByteSink,
    Cancellation,
    check_cancelled,
    write_counted,
)
from ..limits import Limits
from .types import MAX_PDF_INTEGER, MAX_PDF_OBJECTS, ObjectId, PdfRef
from .xref import Trailer, check_classic_pdf_bytes, dense_xref_len, write_xref

HEADER = b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n"
"""15-byte binary PDF 1.7 header (`writer.rs:26`)."""

_OFFSET_SLOT_BYTES = 8
"""`size_of::<u64>()` in Rust's `offsets: Vec<u64>`."""


def checked_object_number(number: int) -> int:
    if number > MAX_PDF_OBJECTS:
        raise limit("PDF object count", MAX_PDF_OBJECTS, number)
    return number


class _WriterMode(Enum):
    IDLE = auto()
    OBJECT = auto()
    STREAM = auto()


@dataclass
class _StreamState:
    length_id: ObjectId
    data_start: int


class _Output:
    """Counted, limit-checked sink wrapper with permanent failure poisoning (`writer.rs:53-125`)."""

    def __init__(
        self,
        sink: ByteSink,
        limits: Limits,
        cancellation: Cancellation,
    ) -> None:
        self._sink = sink
        self.limits = limits
        self.cancellation = cancellation
        self._counter = ByteCounter(0)
        self.failed = False

    @property
    def position(self) -> int:
        return self._counter.value

    @position.setter
    def position(self, value: int) -> None:
        self._counter.value = value

    def ensure_healthy(self) -> None:
        if self.failed:
            raise invalid("PDF writer cannot continue after a sink failure")

    def write_unbounded(self, data: bytes | bytearray | memoryview) -> None:
        """Write without the 10-digit classic xref ceiling (used for clean PDF pass-through)."""
        self.ensure_healthy()
        try:
            write_counted(
                self._sink,
                data,
                self.limits,
                self._counter,
                self.cancellation,
            )
        except Caj2pdfError:
            self.failed = True
            raise

    def write(self, data: bytes | bytearray | memoryview) -> None:
        self.ensure_healthy()
        attempted = self.position + len(data)
        if attempted > U64_MAX:
            raise invalid("PDF output byte count overflows 64 bits")
        # Checked before touching the sink and without poisoning `failed` (`writer.rs:94`).
        check_classic_pdf_bytes(attempted)
        try:
            write_counted(
                self._sink,
                data,
                self.limits,
                self._counter,
                self.cancellation,
            )
        except Caj2pdfError:
            self.failed = True
            raise

    def flush(self) -> None:
        self.ensure_healthy()
        check_cancelled(self.cancellation)
        flush_fn = getattr(self._sink, "flush", None)
        if flush_fn is not None:
            try:
                flush_fn()
            except OSError as exc:
                self.failed = True
                raise from_os_error(exc) from None
        check_cancelled(self.cancellation)


class PdfWriter:
    """Forward-only PDF 1.7 serializer (`writer.rs:143-426`)."""

    def __init__(
        self,
        sink: ByteSink,
        limits: Limits | None = None,
        cancellation: Cancellation = NEVER_CANCEL,
    ) -> None:
        resolved = Limits() if limits is None else limits
        resolved.validate()
        self._out = _Output(sink, resolved, cancellation)
        self._offsets: list[int] = []
        self._capacity: int = 0
        self._mode = _WriterMode.IDLE
        self._stream: _StreamState | None = None
        self._finished = False
        self._out.write(HEADER)

    @property
    def limits(self) -> Limits:
        return self._out.limits

    @property
    def cancellation(self) -> Cancellation:
        return self._out.cancellation

    def position(self) -> int:
        return self._out.position

    def ensure_healthy(self) -> None:
        self._out.ensure_healthy()

    def ensure_idle(self) -> None:
        self.ensure_healthy()
        if self._finished:
            raise invalid("PDF writer has already finished")
        if self._mode is not _WriterMode.IDLE:
            raise invalid("another PDF object is already open")

    def prepare_objects(self, additional: int) -> None:
        """Preflight object-count and offset-table allocation bounds (`writer.rs:190-224`)."""
        if additional < 0:
            raise ValueError("additional must be nonnegative")
        self.ensure_healthy()
        if self._finished:
            raise invalid("PDF writer has already finished")
        if additional == 0:
            return
        next_count = checked_object_number(len(self._offsets) + additional)
        if next_count <= self._capacity:
            return
        max_slots = min(
            self.limits.max_allocation_bytes // _OFFSET_SLOT_BYTES,
            MAX_PDF_OBJECTS,
        )
        grown = 4 if self._capacity == 0 else self._capacity * 2
        next_capacity = max(min(grown, max_slots), next_count)
        self.limits.check_allocation(next_capacity * _OFFSET_SLOT_BYTES)
        self._capacity = next_capacity

    def reserve_object(self) -> ObjectId:
        """Reserve the next sequential generation-0 object number (`writer.rs:180-185`)."""
        self.prepare_objects(1)
        self._offsets.append(0)
        return ObjectId(len(self._offsets))

    def _validate_unwritten_id(self, obj_id: ObjectId) -> int:
        number = obj_id.number
        if number == 0:
            raise invalid("PDF object number zero is reserved")
        if number > len(self._offsets):
            raise invalid("PDF object number was not reserved")
        idx = number - 1
        if self._offsets[idx] != 0:
            raise invalid("PDF object has already been written")
        return idx

    def begin_object(self, obj_id: ObjectId) -> None:
        self.ensure_idle()
        idx = self._validate_unwritten_id(obj_id)
        offset = self._out.position
        self._out.write(f"{obj_id.number} 0 obj\n".encode("ascii"))
        self._offsets[idx] = offset
        self._mode = _WriterMode.OBJECT

    def write_bytes(self, data: bytes | bytearray | memoryview) -> None:
        self.ensure_healthy()
        if self._mode is not _WriterMode.OBJECT:
            raise invalid("PDF bytes require an open ordinary object")
        self._out.write(data)

    def end_object(self) -> None:
        self.ensure_healthy()
        if self._mode is not _WriterMode.OBJECT:
            raise invalid("no ordinary PDF object is open")
        self._out.write(b"\nendobj\n")
        self._mode = _WriterMode.IDLE

    def write_object(self, obj_id: ObjectId, body: bytes | bytearray | memoryview) -> None:
        self.begin_object(obj_id)
        self.write_bytes(body)
        self.end_object()

    def begin_stream(
        self,
        stream_id: ObjectId,
        length_id: ObjectId,
        dictionary_entries: bytes,
    ) -> None:
        """Start an indirect stream object with an indirect `/Length` (`writer.rs:271-298`)."""
        self.ensure_idle()
        if stream_id == length_id:
            raise invalid("PDF stream and length objects must be distinct")
        self._validate_unwritten_id(stream_id)
        self._validate_unwritten_id(length_id)

        self.begin_object(stream_id)
        header = bytearray(f"<<\n/Length {length_id.number} 0 R\n".encode("ascii"))
        if dictionary_entries:
            header.extend(dictionary_entries)
            if not dictionary_entries.endswith(b"\n"):
                header.append(ord("\n"))
        header.extend(b">>\nstream\n")
        self._out.write(bytes(header))
        self._mode = _WriterMode.STREAM
        self._stream = _StreamState(length_id=length_id, data_start=self._out.position)

    def write_stream_bytes(self, data: bytes | bytearray | memoryview) -> None:
        self.ensure_healthy()
        if self._mode is not _WriterMode.STREAM or self._stream is None:
            raise invalid("no PDF stream is open")
        current_len = self._out.position - self._stream.data_start
        attempted = current_len + len(data)
        if attempted > MAX_PDF_INTEGER:
            raise limit("PDF stream length", MAX_PDF_INTEGER, attempted)
        self._out.write(data)

    def end_stream(self) -> None:
        self.ensure_healthy()
        if self._mode is not _WriterMode.STREAM or self._stream is None:
            raise invalid("no PDF stream is open")
        stream_state = self._stream
        length = self._out.position - stream_state.data_start
        self._out.write(b"\nendstream\nendobj\n")
        self._mode = _WriterMode.IDLE
        self._stream = None
        self.write_object(stream_state.length_id, str(length).encode("ascii"))

    def finish(self, root_id: ObjectId) -> int:
        return self.finish_with_info(root_id, None)

    def finish_with_info(self, root_id: ObjectId, info_id: ObjectId | None) -> int:
        """Emit dense xref + trailer, flush the sink, and return total bytes written."""
        self.ensure_idle()
        if root_id.number == 0 or root_id.number > len(self._offsets):
            raise invalid("PDF catalog object number was not reserved")
        if self._offsets[root_id.number - 1] == 0:
            raise invalid("PDF catalog object has not been written")
        if info_id is not None:
            if info_id.number == 0 or info_id.number > len(self._offsets):
                raise invalid("PDF Info object number was not reserved")
            if self._offsets[info_id.number - 1] == 0:
                raise invalid("PDF Info object has not been written")
        if any(off == 0 for off in self._offsets):
            raise invalid("a reserved PDF object has not been written")

        start = self._out.position
        trailer = Trailer(
            size=len(self._offsets) + 1,
            root=root_id.as_ref(),
            info=None if info_id is None else info_id.as_ref(),
        )
        final_size = start + dense_xref_len(trailer, start)
        if final_size > U64_MAX:
            raise invalid("PDF output byte count overflows 64 bits")
        check_classic_pdf_bytes(final_size)
        self.limits.check_output_bytes(final_size)

        entries = [
            (PdfRef(idx + 1, 0), offset) for idx, offset in enumerate(self._offsets)
        ]
        write_xref(self._out.write, entries, trailer, start, dense=True)
        self._out.flush()
        self._finished = True
        return self._out.position
