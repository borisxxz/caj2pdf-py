"""caj2pdf-py: convert CNKI CAJ-family documents to PDF.

This build only inspects documents and converts none of them yet: `inspect`
reads bounded metadata, and the command line (`python -m caj2pdf_py inspect
INPUT`) prints it as text or JSON.
"""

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
    "DocumentInfo",
    "InputFormat",
    "InspectOptions",
    "Limits",
    "PageVisitor",
    "Structure",
    "Variant",
    "inspect",
    "inspect_pages",
    "core",
]
