"""Resource limits applied before allocation and during I/O.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/limits.rs` (MIT licence).

These are the only resource bounds of an operation.  Each public entry
point validates them once; format handlers derive every other bound from
these fields or from the format itself.  Every check compares strictly
(`>`): a value equal to its limit passes, and every error a check raises is
unlocated, for the caller to place with the builders of `error.py`.
"""

from __future__ import annotations

import operator
from dataclasses import dataclass

from .error import U32_MAX, U64_MAX, Caj2pdfError, invalid, limit

DEFAULT_IO_CHUNK = 256 * 1024
"""Default payload per read or write call: 256 KiB (limits.rs:5-6)."""

MAX_IO_CHUNK = 1024 * 1024
"""Hard payload ceiling per read or write call: 1 MiB (limits.rs:7-8)."""


def _field(name: str, value: int, maximum: int) -> int:
    number = operator.index(value)
    if number < 0 or number > maximum:
        raise ValueError(f"{name} must be in 0..{maximum}, got {number}")
    return number


@dataclass(frozen=True)
class Limits:
    """The resource bounds of one operation (limits.rs:14-35).

    Rust holds `io_chunk_bytes` as a `usize` and the u64 fields as `u64`;
    both are checked here against 64 bits, and the u32 fields against 32.
    """

    io_chunk_bytes: int = DEFAULT_IO_CHUNK
    """Maximum payload per source/sink call. Must be in `1..=MAX_IO_CHUNK`."""

    max_input_bytes: int = 8 * 1024 * 1024 * 1024
    """Maximum selected input bytes: a whole source, PDF range, or sum of fragment spans."""

    max_output_bytes: int = 16 * 1024 * 1024 * 1024
    """Maximum total output bytes for an operation."""

    max_allocation_bytes: int = 64 * 1024 * 1024
    """Maximum single dynamic allocation; also caps one image payload, one symbol store,
    one page or region bitmap."""

    max_pages: int = 100_000
    """Maximum pages accepted from an input document (u32)."""

    max_bookmarks: int = 100_000
    """Maximum bookmarks accepted from an input document (u32)."""

    max_image_pixels: int = 12_000_000
    """Maximum pixels of one decoded image, page, region or symbol bitmap."""

    max_symbols: int = 8192
    """Maximum symbols in one JBIG2 symbol dictionary, including imported (u32)."""

    def __post_init__(self) -> None:
        for name in (
            "io_chunk_bytes",
            "max_input_bytes",
            "max_output_bytes",
            "max_allocation_bytes",
            "max_image_pixels",
        ):
            _field(name, getattr(self, name), U64_MAX)
        for name in ("max_pages", "max_bookmarks", "max_symbols"):
            _field(name, getattr(self, name), U32_MAX)

    def validate(self) -> None:
        """Reject invalid configurations before any I/O or allocation occurs (limits.rs:53-66)."""
        if self.io_chunk_bytes == 0:
            raise invalid("I/O chunk size must be nonzero")
        if self.io_chunk_bytes > MAX_IO_CHUNK:
            raise limit("I/O chunk bytes", MAX_IO_CHUNK, self.io_chunk_bytes)
        self.check_allocation(self.io_chunk_bytes)

    def check_allocation(self, bytes: int) -> None:
        """Check the size of a requested single allocation (limits.rs:68-78)."""
        if bytes > self.max_allocation_bytes:
            raise limit("allocation bytes", self.max_allocation_bytes, bytes)

    def allocation_refused(self, resource: str, attempted: int) -> Caj2pdfError:
        """The unlocated error for an allocation that passed `check_allocation` but the
        allocator refused (limits.rs:80-84)."""
        return limit(resource, self.max_allocation_bytes, attempted)

    def check_input_size(self, bytes: int) -> None:
        """Check the selected input byte count for one operation (limits.rs:86-92)."""
        if bytes > self.max_input_bytes:
            raise limit("input bytes", self.max_input_bytes, bytes)

    def check_pages(self, count: int) -> None:
        """Check a page count before indexing or allocating pages (limits.rs:94-104)."""
        if count > self.max_pages:
            raise limit("pages", self.max_pages, count)

    def check_image_pixels(self, pixels: int) -> None:
        """Check the pixel count of one image, page, region or symbol bitmap (limits.rs:106-112)."""
        if pixels > self.max_image_pixels:
            raise limit("image pixels", self.max_image_pixels, pixels)

    def check_symbols(self, symbols: int) -> None:
        """Check the symbol count of one JBIG2 symbol dictionary (limits.rs:114-124)."""
        if symbols > self.max_symbols:
            raise limit("symbols", self.max_symbols, symbols)

    def check_bookmarks(self, count: int) -> None:
        """Check a bookmark count before indexing or allocating bookmarks (limits.rs:126-136)."""
        if count > self.max_bookmarks:
            raise limit("bookmarks", self.max_bookmarks, count)

    def check_output_bytes(self, attempted: int) -> None:
        """Check the operation-wide output count that a write would reach.

        `write_counted`, io.rs:292-298.

        `attempted` is the total of the counter and the bytes about to be written,
        not just the new bytes.
        """
        if attempted > self.max_output_bytes:
            raise limit("output bytes", self.max_output_bytes, attempted)


__all__ = ["DEFAULT_IO_CHUNK", "MAX_IO_CHUNK", "Limits"]
