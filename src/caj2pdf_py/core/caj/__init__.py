"""CAJ (`CAJ\\0`) container metadata reading and PDF reconstruction.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/caj/` (MIT licence).
"""

from .converter import CajConvertSummary, convert_caj
from .metadata import (
    MAGIC,
    PAGE_COUNT_OFFSET,
    PAGE_ROW_BYTES,
    PAGE_TABLE_BATCH_BYTES,
    PAGE_TABLE_BATCH_ROWS,
    PAGE_TABLE_POINTER_OFFSET,
    TOC_COUNT_OFFSET,
    TOC_RECORD_BYTES,
    TOC_RECORDS_OFFSET,
    CajMetadata,
    CajPageRow,
    parse_metadata,
)

__all__ = [
    "MAGIC",
    "PAGE_COUNT_OFFSET",
    "PAGE_ROW_BYTES",
    "PAGE_TABLE_BATCH_BYTES",
    "PAGE_TABLE_BATCH_ROWS",
    "PAGE_TABLE_POINTER_OFFSET",
    "TOC_COUNT_OFFSET",
    "TOC_RECORDS_OFFSET",
    "TOC_RECORD_BYTES",
    "CajConvertSummary",
    "CajMetadata",
    "CajPageRow",
    "convert_caj",
    "parse_metadata",
]
