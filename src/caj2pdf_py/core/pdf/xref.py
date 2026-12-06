"""Classic PDF cross-reference table and trailer serialization.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/pdf/xref.rs` (MIT licence).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from ..error import U16_MAX, invalid, limit
from .types import MAX_CLASSIC_PDF_BYTES, PdfRef

ROWS_PER_WRITE = 200
"""Batch size (200 * 20 = 4000 bytes) when streaming xref entries (`xref.rs:13`)."""

XREF_ROW_BYTES = 20


@dataclass(frozen=True)
class Trailer:
    """Classic PDF trailer dictionary fields (`xref.rs:15-24`)."""

    size: int
    root: PdfRef
    prev: int | None = None
    info: PdfRef | None = None
    id: tuple[bytes, int] | None = None


def check_classic_pdf_bytes(size: int) -> None:
    """Reject a PDF larger than the 10-digit classic xref limit (`xref.rs:26-31`)."""
    if size > MAX_CLASSIC_PDF_BYTES:
        raise limit("classic PDF file bytes", MAX_CLASSIC_PDF_BYTES, size)


def xref_row(value: int, generation: int, state: str) -> bytes:
    """Format one exact 20-byte classic xref entry (`xref.rs:128-140`)."""
    if state not in ("n", "f"):
        raise ValueError(f"invalid xref state {state!r}")
    if value < 0 or value > MAX_CLASSIC_PDF_BYTES:
        raise ValueError(f"xref field out of 10-digit range: {value}")
    if generation < 0 or generation > U16_MAX:
        raise ValueError(f"xref generation out of u16 range: {generation}")
    encoded = f"{value:010d} {generation:05d} {state} \n".encode("ascii")
    assert len(encoded) == XREF_ROW_BYTES
    return encoded


def in_use_row(offset: int, generation: int) -> bytes:
    """Format an `n` entry, checking the 10-digit classic offset ceiling (`xref.rs:142-150`)."""
    if offset > MAX_CLASSIC_PDF_BYTES:
        raise limit("classic PDF object offset", MAX_CLASSIC_PDF_BYTES, offset)
    return xref_row(offset, generation, "n")


def trailer_bytes(trailer: Trailer, start: int) -> bytes:
    """Format `trailer ... startxref ... %%EOF` (`xref.rs:100-126`)."""
    out = bytearray()
    root_part = (
        f"trailer\n<< /Size {trailer.size} "
        f"/Root {trailer.root.number} {trailer.root.generation} R"
    )
    out.extend(root_part.encode("ascii"))
    if trailer.prev is not None:
        out.extend(f" /Prev {trailer.prev}".encode("ascii"))
    if trailer.info is not None:
        out.extend(f" /Info {trailer.info.number} {trailer.info.generation} R".encode("ascii"))
    if trailer.id is not None:
        first_id, second_id = trailer.id
        out.extend(b" /ID [")
        out.extend(first_id)
        out.extend(f" <{second_id:032X}>]".encode("ascii"))
    out.extend(f" >>\nstartxref\n{start}\n%%EOF\n".encode("ascii"))
    return bytes(out)


def dense_xref_len(trailer: Trailer, start: int) -> int:
    """Exact byte length `write_xref(..., dense=True)` will emit (`xref.rs:92-97`)."""
    header_len = len(f"xref\n0 {trailer.size}\n".encode("ascii"))
    rows_len = trailer.size * XREF_ROW_BYTES
    return header_len + rows_len + len(trailer_bytes(trailer, start))


def write_xref(
    write_fn: Callable[[bytes], None],
    entries: Sequence[tuple[PdfRef, int]],
    trailer: Trailer,
    start: int,
    *,
    dense: bool = True,
) -> None:
    """Serialize a dense or subsectioned xref table and trailer (`xref.rs:42-90`)."""
    if trailer.size <= 0:
        raise invalid("PDF trailer /Size must be at least 1")
    check_classic_pdf_bytes(start)

    # Validate sorted unique object numbers < trailer.size
    prev_num = 0
    for ref, offset in entries:
        if ref.number == 0:
            raise invalid("PDF object zero cannot be in use")
        if ref.number >= trailer.size:
            raise invalid("PDF xref entry exceeds trailer /Size")
        if ref.number <= prev_num:
            raise invalid("PDF xref entries must be strictly sorted by object number")
        if offset < 0:
            raise invalid("PDF object offset must be nonnegative")
        prev_num = ref.number

    if dense:
        write_fn(f"xref\n0 {trailer.size}\n".encode("ascii"))
        # Stream forward in O(1) memory (`xref.rs:48-66, 152-175`), flushing every
        # 200 rows so output-size limits and cancellation apply immediately even on
        # sparse object tables.
        used_idx = 0
        total_entries = len(entries)
        batch = bytearray()
        count_in_batch = 0
        for number in range(trailer.size):
            if number != 0 and used_idx < total_entries and entries[used_idx][0].number == number:
                ref, offset = entries[used_idx]
                used_idx += 1
                batch.extend(in_use_row(offset, ref.generation))
            else:
                gen = 65535 if number == 0 else 0
                cand = number + 1
                probe = used_idx
                while cand < trailer.size and probe < total_entries:
                    if entries[probe][0].number == cand:
                        probe += 1
                        cand += 1
                    else:
                        break
                nxt = cand if cand < trailer.size else 0
                batch.extend(xref_row(nxt, gen, "f"))
            count_in_batch += 1
            if count_in_batch == ROWS_PER_WRITE:
                write_fn(bytes(batch))
                batch.clear()
                count_in_batch = 0
        if batch:
            write_fn(bytes(batch))
    else:
        write_fn(b"xref\n")
        idx = 0
        total = len(entries)
        while idx < total:
            run_end = idx + 1
            while (
                run_end < total
                and entries[run_end][0].number == entries[run_end - 1][0].number + 1
            ):
                run_end += 1
            first_num = entries[idx][0].number
            run_len = run_end - idx
            write_fn(f"{first_num} {run_len}\n".encode("ascii"))
            batch = bytearray()
            for sub_idx in range(idx, run_end):
                ref, offset = entries[sub_idx]
                batch.extend(in_use_row(offset, ref.generation))
                if len(batch) >= ROWS_PER_WRITE * XREF_ROW_BYTES:
                    write_fn(bytes(batch))
                    batch.clear()
            if batch:
                write_fn(bytes(batch))
            idx = run_end

    write_fn(trailer_bytes(trailer, start))
