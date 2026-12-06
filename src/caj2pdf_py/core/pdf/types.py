"""Low-level PDF object identifiers and byte ranges.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/pdf/types.rs` and
`crates/caj2pdf-core/src/pdf/writer.rs:19-46` (MIT licence).
"""

from __future__ import annotations

import operator
from dataclasses import dataclass
from typing import Generic, TypeVar

from ..error import (
    U16_MAX,
    U32_MAX,
    U64_MAX,
    Caj2pdfError,
    ErrorKind,
    PdfContext,
    from_kind,
    invalid,
    limit,
)

_T = TypeVar("_T")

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


@dataclass(frozen=True, slots=True)
class OmittedPage:
    """One damaged CAJ page replaced with a blank page under `--allow-damaged`.

    Ported from `operations/convert.rs:90-94` (`OmittedPage { page_index, offset }`).
    `page_index` is zero-based; `offset` is the absolute input byte offset.
    """

    page_index: int
    offset: int


def pdf_range(source_size: int, header_offset: int) -> PdfRange:
    """Range of a PDF starting at `header_offset` inside a source of `source_size` bytes."""
    length = max(0, source_size - header_offset)
    return PdfRange(offset=header_offset, length=length)


def pdf_error(
    kind: ErrorKind,
    offset: int,
    obj: tuple[int, int] | None,
    reason: str,
) -> Caj2pdfError:
    """Build a located PDF problem (`Error::pdf`, `pdf/mod.rs:39-46`)."""
    err = from_kind(kind).with_offset(offset).with_reason(reason)
    if obj is None:
        return err.in_pdf(None)
    return err.in_pdf(obj[0], obj[1])


def ambiguous_repair(error: Caj2pdfError) -> Caj2pdfError:
    """Mark a located PDF error as an ambiguous repair (`pdf/mod.rs:50-58`)."""
    if isinstance(error.context, PdfContext):
        return error.within(PdfContext(error.context.object, repair=True))
    return error


def is_pdf_problem(error: Caj2pdfError) -> bool:
    """Whether `error` is a located malformed/encrypted/unsupported PDF problem."""
    return isinstance(error.context, PdfContext) and error.kind in (
        ErrorKind.MALFORMED,
        ErrorKind.ENCRYPTED,
        ErrorKind.UNSUPPORTED_FORMAT,
    )


def is_malformed_pdf(error: Caj2pdfError) -> bool:
    """Whether `error` is a located malformed PDF error, excluding ambiguous repairs."""
    return (
        error.kind is ErrorKind.MALFORMED
        and isinstance(error.context, PdfContext)
        and not error.context.repair
    )


class BoundedCapacity:
    """Tracks doubling Rust `Vec<T>` reservation capacity against `max_bytes` (`fallible.rs:66`)."""

    __slots__ = ("_capacity", "_elem_bytes")

    def __init__(self, elem_bytes: int) -> None:
        self._capacity = 0
        self._elem_bytes = elem_bytes

    def push(self, items: list[_T], item: _T, max_bytes: int, resource: str) -> None:
        next_len = len(items) + 1
        if next_len > U64_MAX:
            raise invalid("PDF index length overflows address space")
        if next_len > self._capacity:
            target = max(self._capacity * 2, 4, next_len)
            attempted = target * self._elem_bytes
            if attempted > U64_MAX:
                raise invalid("PDF index allocation overflows address space")
            if attempted > max_bytes:
                raise limit(resource, max_bytes, attempted)
            self._capacity = target
        items.append(item)


class BoundedList(Generic[_T]):
    """A list paired with its simulated Rust doubling capacity check."""

    __slots__ = ("items", "_cap")

    def __init__(self, elem_bytes: int) -> None:
        self.items: list[_T] = []
        self._cap = BoundedCapacity(elem_bytes)

    def push(self, item: _T, max_bytes: int, resource: str) -> None:
        self._cap.push(self.items, item, max_bytes, resource)

    def __len__(self) -> int:
        return len(self.items)

