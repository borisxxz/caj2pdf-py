"""caj2pdf-py: convert CNKI CAJ-family documents to PDF.

Converts image-based HN and C8 documents to PDF (`convert`) and inspects bounded
metadata (`inspect`).  The CLI (`python -m caj2pdf_py`) exposes `convert`,
`inspect`, `gui`, and `web` subcommands.
"""

from .core.convert import ConversionReport, ConvertOptions, ImageCounts, convert
from .core.detect import InputFormat
from .core.error import Caj2pdfError
from .core.hnc8 import Bookmark, Variant
from .core.inspect import (
    DocumentInfo,
    InspectOptions,
    PageVisitor,
    Structure,
    inspect,
    inspect_pages,
)
from .core.limits import Limits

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
    "Variant",
    "convert",
    "core",
    "inspect",
    "inspect_pages",
]
