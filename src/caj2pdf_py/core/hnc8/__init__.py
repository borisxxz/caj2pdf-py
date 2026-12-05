"""The HN/C8 container: variant recognition, header, page index and image records.

This package ports the `hnc8` module of caj2pdf-rust `crates/caj2pdf-core/src/hnc8.rs`
(MIT licence).  `container.py` holds the container reader; later stages add
`outline.py`, `structure.py`, `jpeg.py` and `appinfo.py` here and extend these
re-exports.  `Location`, the reader's `limits`, `cancellation` and
`current_page` accessors serve the sibling modules, which read the private
fields directly in Rust.
"""

from .container import (
    COMPACT_PAGE_ROW_BYTES,
    IMAGE_RECORD_BYTES,
    MAX_RECORD_TYPE,
    OUTLINE_RECORD_BYTES,
    PAGE_ROW_BYTES,
    SPAN_BOUND,
    CurrentPage,
    Header,
    Hnc8Reader,
    ImageRecord,
    Location,
    PageRecord,
    Span,
    Variant,
    checked_span,
    nonnegative32,
    overlaps_protected,
    read_fixed,
    signed16,
    signed32,
)
from .jpeg import JpegColor, JpegInfo, read_type2_jpeg_info
from .outline import (
    MAX_RECORDED_OUTLINE_DEFECTS,
    Bookmark,
    BookmarkVisitor,
    OutlineDefect,
    OutlineRepair,
    OutlineReport,
    declared_bookmark_count,
    visit_bookmarks,
)
from .structure import (
    TRAILER_DEFECTS,
    ApplicationInfoTail,
    TextFraming,
    TextStructure,
    Trailer,
    application_info_tail,
    application_info_trailer,
    inspect_text,
    page_row_bytes,
)

__all__ = [
    "COMPACT_PAGE_ROW_BYTES",
    "MAX_RECORDED_OUTLINE_DEFECTS",
    "TRAILER_DEFECTS",
    "ApplicationInfoTail",
    "TextFraming",
    "TextStructure",
    "Trailer",
    "Bookmark",
    "BookmarkVisitor",
    "OutlineDefect",
    "OutlineRepair",
    "OutlineReport",
    "IMAGE_RECORD_BYTES",
    "MAX_RECORD_TYPE",
    "OUTLINE_RECORD_BYTES",
    "PAGE_ROW_BYTES",
    "SPAN_BOUND",
    "CurrentPage",
    "Header",
    "Hnc8Reader",
    "ImageRecord",
    "JpegColor",
    "JpegInfo",
    "Location",
    "PageRecord",
    "Span",
    "Variant",
    "application_info_tail",
    "application_info_trailer",
    "checked_span",
    "declared_bookmark_count",
    "inspect_text",
    "nonnegative32",
    "overlaps_protected",
    "page_row_bytes",
    "read_fixed",
    "read_type2_jpeg_info",
    "signed16",
    "signed32",
    "visit_bookmarks",
]
