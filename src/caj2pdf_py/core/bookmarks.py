"""Outline entries as the inspection reports present them.

Ports the bookmark definitions of caj2pdf-rust `crates/caj2pdf-core/src/operations.rs:187-200`
(MIT licence).  `Bookmark` and `BookmarkVisitor` are defined together with the
HN-A outline reader that produces them, in `caj2pdf_py.core.hnc8.outline`, and
are re-exported here unchanged so that a report never depends on a second
bookmark type.  This module adds what the text and JSON reports of `inspect`
need from a bookmark (its one-based destination page) and the two visitors of
`operations/inspect.rs:211-255`: one that keeps the entries and accounts for
their memory against the allocation limit, and one that only counts them.

Rust sizes the memory a listed outline needs: `size_of::<Bookmark>()` is 32
bytes on the 64-bit target the reference tests assume, and each visited
entry adds the capacity of its decoded title.  A Python string has no
capacity, so the title cost is the length of its UTF-8 form, the lower bound
the Rust decoder reserves (`String::with_capacity(bytes.len())`).  The
reference tests pin only that the accounting refuses, not the exact count.
"""

from __future__ import annotations

from typing import cast

from .hnc8.outline import Bookmark, BookmarkVisitor, MapPage
from .limits import Limits

__all__ = [
    "BOOKMARK_RECORD_BYTES",
    "Bookmark",
    "BookmarkVisitor",
    "Collected",
    "CountingVisitor",
    "MapPage",
    "page_number",
    "title_capacity",
]

BOOKMARK_RECORD_BYTES = 32
"""Memory the reference reserves per listed entry: `size_of::<Bookmark>()` on its
64-bit target (a u32 depth, a 24-byte String and a u32 page index)."""


def title_capacity(title: str) -> int:
    """The memory cost of a retained title: its UTF-8 length, the capacity the Rust
    decoder reserves before decoding (inspect.rs:239)."""
    return len(title.encode("utf-8"))


def page_number(bookmark: Bookmark) -> int:
    """The one-based destination page a report shows for a bookmark (inspect.rs:340-341)."""
    return bookmark.page_index + 1


class Collected:
    """Keeps the visited bookmarks, counting them against `limits` (inspect.rs:211-246).

    The declared record count is reserved up front, each visited title is added
    as it arrives, and the first total above `max_allocation_bytes` fails the
    traversal.  A count above `max_bookmarks` reserves nothing: the outline
    traversal refuses it before visiting an entry.
    """

    def __init__(self, count: int, limits: Limits) -> None:
        self.items: list[Bookmark] = []
        self._limits = limits
        self.bytes = count * BOOKMARK_RECORD_BYTES
        if count <= limits.max_bookmarks:
            limits.check_allocation(self.bytes)
            try:
                # try_reserve_exact: hold the declared number of slots now, so an
                # allocation refusal is reported here and not while visiting.
                reserved = cast("list[Bookmark]", [None] * count)
            except MemoryError as error:
                raise limits.allocation_refused("HN-A outline metadata", self.bytes) from error
            reserved.clear()
            self.items = reserved

    def visit(self, bookmark: Bookmark) -> None:
        """Account for one more retained title; a total over the limit fails the traversal."""
        self.bytes += title_capacity(bookmark.title)
        self._limits.check_allocation(self.bytes)
        self.items.append(bookmark)


class CountingVisitor:
    """Validates and counts bookmarks without keeping them (inspect.rs:248-255)."""

    def visit(self, bookmark: Bookmark) -> None:
        return None
