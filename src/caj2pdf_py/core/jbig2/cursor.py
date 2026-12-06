"""Bounded forward cursor over JBIG2 segment and region header fields.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/jbig2/cursor.rs` (MIT licence).
"""

from __future__ import annotations

from dataclasses import dataclass

from ..error import U64_MAX, Caj2pdfError, cancelled, from_os_error, malformed, truncated
from ..iosrc import Cancellation, RangedSource


@dataclass(frozen=True)
class FieldFault(Exception):
    """Why a header field could not be read at a `FieldCursor` (`cursor.rs:23-44`)."""

    kind: str  # "overflow" | "past_end" | "cancelled" | "source" | "overread" | "ended"
    expected: int = 0
    available: int = 0
    is_cancelled: bool = False
    source_error: Caj2pdfError | None = None

    def to_error(self, at: int, field: str) -> Caj2pdfError:
        """Build the unlocated error for this fault while reading `field` at `at`."""
        if self.kind == "overflow":
            return malformed(at, "header field offset overflows")
        if self.kind == "past_end":
            return truncated(at, self.expected, self.available).with_reason(field)
        if self.kind == "cancelled" or (self.kind == "ended" and self.is_cancelled):
            return cancelled().with_offset(at)
        if self.kind == "ended":
            return truncated(at, self.expected, 0).with_reason(field)
        if self.kind == "source":
            assert self.source_error is not None
            return self.source_error
        return malformed(at, "source returned more bytes than requested")


class FieldCursor:
    """Forward cursor within `start..end`, reading at most `request_bytes` per call."""

    __slots__ = ("start", "at", "end", "fetched", "request_bytes")

    def __init__(self, start: int, end: int, request_bytes: int, fetched: int = 0) -> None:
        self.start = start
        self.at = start
        self.end = end
        self.fetched = fetched
        self.request_bytes = max(1, request_bytes)

    def check_room(self, additional: int) -> None:
        """Verify `additional` more header bytes fit in `at..end` (`cursor.rs:71-85`)."""
        future = self.at + additional
        if future > U64_MAX:
            raise FieldFault("overflow", expected=additional)
        if future > self.end:
            raise FieldFault("past_end", expected=additional, available=self.end - self.at)

    def read_exact(
        self,
        source: RangedSource,
        cancellation: Cancellation,
        count: int,
    ) -> bytes:
        """Read `count` bytes from `self.at` and advance (`cursor.rs:89-124`)."""
        self.check_room(count)
        if count == 0:
            if cancellation.is_cancelled():
                raise FieldFault("cancelled")
            return b""
        buf = bytearray(count)
        done = 0
        while done < count:
            if cancellation.is_cancelled():
                raise FieldFault("cancelled")
            request = min(count - done, self.request_bytes)
            try:
                chunk = source.read_at(self.at, request)
            except OSError as exc:
                raise FieldFault("source", source_error=from_os_error(exc)) from None
            except Caj2pdfError as error:
                raise FieldFault("source", source_error=error) from None
            got = len(chunk)
            if got > request:
                raise FieldFault("overread")
            if got == 0:
                raise FieldFault(
                    "ended",
                    is_cancelled=cancellation.is_cancelled(),
                    expected=count - done,
                )
            buf[done : done + got] = chunk
            self.at += got
            self.fetched = min(U64_MAX, self.fetched + got)
            done += got
        if cancellation.is_cancelled():
            raise FieldFault("cancelled")
        return bytes(buf)
