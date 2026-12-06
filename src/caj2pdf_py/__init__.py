"""caj2pdf-py: convert CNKI CAJ-family documents to PDF.

Converts PDF (including measured TTKN response-auth files), KDH, and image-based
HN and C8 documents to PDF (`convert`, `convert_with_ttkn_response`) and inspects
bounded metadata (`inspect`, `index_pdf`).  The CLI (`python -m caj2pdf_py`)
exposes `convert`, `inspect`, `gui`, and `web` subcommands.
"""

from .core.convert import (
    ConversionReport,
    ConvertOptions,
    ImageCounts,
    convert,
    convert_with_ttkn_response,
)
from .core.detect import InputFormat
from .core.error import Caj2pdfError
from .core.hnc8 import Bookmark, Variant
from .core.inspect import (
    DocumentInfo,
    InspectOptions,
    PageVisitor,
    Structure,
    index_pdf,
    inspect,
    inspect_pages,
)
from .core.limits import Limits
from .core.pdf import TtknResponse

__all__ = [
    "Bookmark",
    "Caj2pdfError",
    "ConversionReport",
    "ConvertOptions",
    "DocumentInfo",
    "ImageCounts",
    "InputFormat",
    "InspectOptions",
    "Limits",
    "PageVisitor",
    "Structure",
    "TtknResponse",
    "Variant",
    "convert",
    "convert_with_ttkn_response",
    "core",
    "index_pdf",
    "inspect",
    "inspect_pages",
]
