"""caj2pdf-py: convert CNKI CAJ-family documents to PDF.

Converts PDF (including measured TTKN response-auth files), CAJ, KDH, and
HN/C8 (image and native text pages with external OpenType fonts) documents to
PDF (`convert`, `convert_with_ttkn_response`) and inspects bounded metadata
(`inspect`, `index_pdf`, `read_outline`).  The CLI (`python -m caj2pdf_py`)
exposes `convert`, `inspect`, `gui`, and `web` subcommands.
"""

from .core.convert import (
    ConversionReport,
    ConvertOptions,
    Fonts,
    ImageCounts,
    OmittedPage,
    convert,
    convert_with_ttkn_response,
    native_font_mode,
    needs_fonts,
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
    read_outline,
)
from .core.limits import Limits
from .core.pdf import FontEmbedding, OpenTypeFont, TtknResponse

__all__ = [
    "Bookmark",
    "Caj2pdfError",
    "ConversionReport",
    "ConvertOptions",
    "DocumentInfo",
    "FontEmbedding",
    "Fonts",
    "ImageCounts",
    "InputFormat",
    "InspectOptions",
    "Limits",
    "OmittedPage",
    "OpenTypeFont",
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
    "native_font_mode",
    "needs_fonts",
    "read_outline",
]
