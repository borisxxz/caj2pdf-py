"""Forward-only PDF 1.7 writer, XObjects, page tree and outlines.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/pdf/` (MIT licence).
"""

from __future__ import annotations

from .document import (
    DEFLATE_CHUNK_BYTES,
    DEFLATE_RESERVATION_BYTES,
    MAX_PAGE_IMAGE_PLACEMENTS,
    MAX_TREE_PAGES,
    PAGE_TREE_FANOUT,
    BilevelImageSpec,
    BilevelImageWriter,
    ImageEncoding,
    ImageObject,
    ImagePlacement,
    ImageSpec,
    PageSpec,
    PdfDocument,
    PdfWriteSummary,
    format_matrix_decimals,
    format_page_dimension,
)
from .outline import MAX_OUTLINE_DEPTH, BookmarkView, OutlineBuilder, write_utf16be_hex_string
from .types import (
    MAX_CLASSIC_PDF_BYTES,
    MAX_PDF_INTEGER,
    MAX_PDF_OBJECTS,
    ObjectId,
    PdfRange,
    PdfRef,
)
from .writer import HEADER, PdfWriter, checked_object_number
from .xref import Trailer, check_classic_pdf_bytes, dense_xref_len, in_use_row, write_xref, xref_row

__all__ = [
    "DEFLATE_CHUNK_BYTES",
    "DEFLATE_RESERVATION_BYTES",
    "HEADER",
    "MAX_CLASSIC_PDF_BYTES",
    "MAX_OUTLINE_DEPTH",
    "MAX_PAGE_IMAGE_PLACEMENTS",
    "MAX_PDF_INTEGER",
    "MAX_PDF_OBJECTS",
    "MAX_TREE_PAGES",
    "PAGE_TREE_FANOUT",
    "BilevelImageSpec",
    "BilevelImageWriter",
    "BookmarkView",
    "ImageEncoding",
    "ImageObject",
    "ImagePlacement",
    "ImageSpec",
    "ObjectId",
    "OutlineBuilder",
    "PageSpec",
    "PdfDocument",
    "PdfRange",
    "PdfRef",
    "PdfWriteSummary",
    "PdfWriter",
    "Trailer",
    "check_classic_pdf_bytes",
    "checked_object_number",
    "dense_xref_len",
    "format_matrix_decimals",
    "format_page_dimension",
    "in_use_row",
    "write_utf16be_hex_string",
    "write_xref",
    "xref_row",
]
