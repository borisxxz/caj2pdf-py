"""Streaming PDF `/Outlines` (bookmark hierarchy) builder.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/pdf/outline.rs` (MIT licence).
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum, auto

from ..bookmarks import Bookmark
from ..error import invalid
from .types import ObjectId
from .writer import PdfWriter

MAX_OUTLINE_DEPTH = 256
"""Maximum outline depth used by PDF append/fragment builders (`outline.rs:17`)."""

_HEX_CHUNK_UTF16_BYTES = 2048
"""2048 UTF-16BE bytes = 4096 hex characters per write chunk (`outline.rs:18`)."""

_OPEN_ITEM_BYTES = 80
"""Rust `size_of::<OpenItem<ObjectId>>()` on 64-bit targets (`outline.rs:317-358`)."""


class BookmarkView(Enum):
    """Destination zoom mode of an emitted outline item (`outline.rs:23-28`)."""

    FIT = auto()
    """`[page 0 R /Fit]`."""

    XYZ = auto()
    """`[page 0 R /XYZ null null null]` (used by HN-A outline import)."""


def write_utf16be_hex_string(writer: PdfWriter, text: str) -> None:
    """Write `<FEFF...>` uppercase UTF-16BE hex string in bounded chunks (`outline.rs:91-109`)."""
    raw = text.encode("utf-16-be")
    if not raw:
        writer.write_bytes(b"<FEFF>")
        return
    writer.write_bytes(b"<FEFF")
    for offset in range(0, len(raw), _HEX_CHUNK_UTF16_BYTES):
        chunk = raw[offset : offset + _HEX_CHUNK_UTF16_BYTES]
        writer.write_bytes(chunk.hex().upper().encode("ascii"))
    writer.write_bytes(b">")


@dataclass
class _OutlineNode:
    obj_id: ObjectId
    parent_id: ObjectId
    page_id: ObjectId
    view: BookmarkView
    prev_id: ObjectId | None = None
    first_child: ObjectId | None = None
    last_child: ObjectId | None = None
    descendants: int = 0


@dataclass
class _OpenEntry:
    node: _OutlineNode
    title: str
    title_bytes: int
    ordinal: int


class OutlineBuilder:
    """Streaming PDF outline hierarchy keeping only active ancestors open (`outline.rs:201-412`)."""

    def __init__(self) -> None:
        self._root_id: ObjectId | None = None
        self._first_root_child: ObjectId | None = None
        self._last_root_child: ObjectId | None = None
        self._open: list[_OpenEntry] = []
        self._open_title_bytes: int = 0
        self._written: int = 0
        self._failed: bool = False

    @property
    def written(self) -> int:
        return self._written

    @property
    def root_id(self) -> ObjectId | None:
        return self._root_id

    def ensure_intact(self) -> None:
        if self._failed:
            raise invalid("PDF outline cannot continue after a failed bookmark operation")

    def add(
        self,
        writer: PdfWriter,
        bookmark: Bookmark,
        page_id: ObjectId,
        view: BookmarkView = BookmarkView.FIT,
    ) -> None:
        """Add one bookmark in document traversal order (`outline.rs:219-299`)."""
        self.ensure_intact()
        writer.ensure_idle()
        depth = bookmark.depth
        if depth < 0 or depth > len(self._open):
            raise invalid("bookmark depth skips a parent")

        title_utf8_len = len(bookmark.title.encode("utf-8"))
        released_titles = sum(entry.title_bytes for entry in self._open[depth:])
        next_titles = self._open_title_bytes - released_titles + title_utf8_len
        next_nodes = depth + 1
        writer.limits.check_allocation(next_nodes * _OPEN_ITEM_BYTES + next_titles)

        need_objects = 2 if self._root_id is None else 1
        writer.prepare_objects(need_objects)
        if self._root_id is None:
            self._root_id = writer.reserve_object()
        item_id = writer.reserve_object()

        self._failed = True
        previous_at_depth = self._close_to(writer, depth)

        assert self._root_id is not None
        if depth == 0:
            parent_id = self._root_id
            prev_id = self._last_root_child
            if self._first_root_child is None:
                self._first_root_child = item_id
            self._last_root_child = item_id
        else:
            parent_node = self._open[-1].node
            parent_id = parent_node.obj_id
            prev_id = parent_node.last_child
            if parent_node.first_child is None:
                parent_node.first_child = item_id
            parent_node.last_child = item_id

        if previous_at_depth is not None:
            self._emit_item(writer, previous_at_depth, next_id=item_id)

        node = _OutlineNode(
            obj_id=item_id,
            parent_id=parent_id,
            page_id=page_id,
            view=view,
            prev_id=prev_id,
        )
        self._open.append(
            _OpenEntry(
                node=node,
                title=bookmark.title,
                title_bytes=title_utf8_len,
                ordinal=self._written,
            )
        )
        self._open_title_bytes = next_titles
        self._written += 1
        self._failed = False

    def finish(self, writer: PdfWriter) -> ObjectId | None:
        """Emit remaining open items and the `/Outlines` root (`outline.rs:301-315`)."""
        self.ensure_intact()
        if self._root_id is None:
            return None
        self._failed = True
        last_top = self._close_to(writer, 0)
        if last_top is not None:
            self._emit_item(writer, last_top, next_id=None)
        assert self._first_root_child is not None and self._last_root_child is not None
        body = (
            f"<< /Type /Outlines /First {self._first_root_child.number} 0 R "
            f"/Last {self._last_root_child.number} 0 R /Count {self._written} >>"
        ).encode("ascii")
        writer.write_object(self._root_id, body)
        self._failed = False
        return self._root_id

    def _close_to(self, writer: PdfWriter, depth: int) -> _OpenEntry | None:
        closed: _OpenEntry | None = None
        while len(self._open) > depth:
            if closed is not None:
                self._emit_item(writer, closed, next_id=None)
            popped = self._open.pop()
            self._open_title_bytes -= popped.title_bytes
            popped.node.descendants = self._written - (popped.ordinal + 1)
            closed = popped
        return closed

    def _emit_item(
        self,
        writer: PdfWriter,
        entry: _OpenEntry,
        *,
        next_id: ObjectId | None,
    ) -> None:
        node = entry.node
        dest_view = (
            "/Fit" if node.view is BookmarkView.FIT else "/XYZ null null null"
        )
        writer.begin_object(node.obj_id)
        writer.write_bytes(b"<< /Title ")
        write_utf16be_hex_string(writer, entry.title)
        parent_dest = (
            f" /Parent {node.parent_id.number} 0 R "
            f"/Dest [{node.page_id.number} 0 R {dest_view}]"
        )
        tail = bytearray(parent_dest.encode("ascii"))
        if node.prev_id is not None:
            tail.extend(f" /Prev {node.prev_id.number} 0 R".encode("ascii"))
        if next_id is not None:
            tail.extend(f" /Next {next_id.number} 0 R".encode("ascii"))
        if node.first_child is not None and node.last_child is not None:
            tail.extend(
                f" /First {node.first_child.number} 0 R /Last {node.last_child.number} 0 R "
                f"/Count {node.descendants}".encode("ascii")
            )
        tail.extend(b" >>")
        writer.write_bytes(bytes(tail))
        writer.end_object()
