"""Checked, ranged PDF input for classic tables, bounded xref streams, and TTKN profiles.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/pdf/input/` (MIT licence).
"""

from __future__ import annotations

from .index import GapPatch, ObjectLocation, PdfIndex, RepairObject
from .parser import DictEntry
from .ttkn import TtknResponse, convert_ttkn

__all__ = [
    "DictEntry",
    "GapPatch",
    "ObjectLocation",
    "PdfIndex",
    "RepairObject",
    "TtknResponse",
    "convert_ttkn",
]
