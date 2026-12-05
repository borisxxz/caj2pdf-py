"""Low-level PDF object identifiers and byte ranges.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/pdf/types.rs` and
`crates/caj2pdf-core/src/pdf/writer.rs:19-46` (MIT licence).
"""

from __future__ import annotations

import operator
from dataclasses import dataclass

from ..error import U16_MAX, U32_MAX, U64_MAX

MAX_CLASSIC_PDF_BYTES = 9_999_999_999
"""Largest file size representable by 10-digit classic xref offsets (`writer.rs:19`)."""

MAX_PDF_INTEGER = 2_147_483_647
"""Annex C / ISO 32000-1 32-bit signed integer upper bound (`writer.rs:21`)."""

MAX_PDF_OBJECTS = 8_388_607
"""Annex C indirect object count limit (`writer.rs:23`)."""


@dataclass(frozen=True, order=True)
class PdfRef:
    """Indirect PDF object reference (`number generation R`, `types.rs:7-10`)."""

    number: int
    generation: int = 0

    def __post_init__(self) -> None:
        num = operator.index(self.number)
        gen = operator.index(self.generation)
        if not 0 <= num <= U32_MAX:
            raise ValueError(f"PDF object number must fit u32, got {num}")
        if not 0 <= gen <= U16_MAX:
            raise ValueError(f"PDF generation must fit u16, got {gen}")
        object.__setattr__(self, "number", num)
        object.__setattr__(self, "generation", gen)


@dataclass(frozen=True)
class PdfRange:
    """Source byte span inside a PDF stream or container (`types.rs:14-24`)."""

    offset: int
    length: int

    def __post_init__(self) -> None:
        off = operator.index(self.offset)
        ln = operator.index(self.length)
        if not 0 <= off <= U64_MAX:
            raise ValueError(f"offset must fit u64, got {off}")
        if not 0 <= ln <= U64_MAX:
            raise ValueError(f"length must fit u64, got {ln}")
        object.__setattr__(self, "offset", off)
        object.__setattr__(self, "length", ln)

    def end(self) -> int | None:
        total = self.offset + self.length
        return None if total > U64_MAX else total


@dataclass(frozen=True, order=True)
class ObjectId:
    """Generation-zero indirect object identifier reserved on a `PdfWriter` (`writer.rs:30-46`)."""

    _number: int

    def __post_init__(self) -> None:
        num = operator.index(self._number)
        if not 0 <= num <= U32_MAX:
            raise ValueError(f"ObjectId must fit u32, got {num}")
        object.__setattr__(self, "_number", num)

    @property
    def number(self) -> int:
        return self._number

    def as_ref(self) -> PdfRef:
        return PdfRef(self._number, 0)
