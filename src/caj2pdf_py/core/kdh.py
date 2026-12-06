"""Ranged KDH decoding over the bounded PDF input and repair layer.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/kdh.rs` (MIT licence).

Keeps only a bounded scan buffer and exposes decrypted PDF bytes on demand via
the cyclic 6-byte XOR key `b"FZHMEI"` starting at byte offset 254.
"""

from __future__ import annotations

from .error import (
    U64_MAX,
    Caj2pdfError,
    KdhContext,
    PdfContext,
    from_os_error,
    invalid,
    malformed,
    truncated,
)
from .iosrc import NEVER_CANCEL, ByteSink, Cancellation, RangedSource, read_exact_at
from .limits import Limits
from .pdf.append import PdfCopySummary, copy_pdf

PDF_START = 254
HEADER_SIGNATURE = b"KDH 2.00 Copyright(C) 2000 CAJCD"
"""The only measured KDH wrapper signature, 32 bytes at offset zero (`kdh.rs:16`)."""

_XOR_KEY = b"FZHMEI"
_SCAN_CHUNK = 64 * 1024
_HISTORY_BYTES = 160
_VALID_VERSIONS = (b"\x00\x00\x02\x00", b"\x01\x00\x00\x00")
_ASCII_WS = frozenset((9, 10, 12, 13, 32))
_TAIL_WS = frozenset((9, 10, 13, 32))

# Pre-tiled 64 KiB + 6 XOR mask so arbitrary chunk phases slice cleanly.
_MASK_CHUNK = 64 * 1024
_KEY_TILE = _XOR_KEY * ((_MASK_CHUNK + 6) // len(_XOR_KEY) + 1)


def xor_bytes(offset: int, data: bytes) -> bytes:
    """Apply the cyclic 6-byte KDH XOR key starting at payload-relative `offset`."""
    length = len(data)
    if length == 0:
        return b""
    if length <= _MASK_CHUNK:
        phase = offset % 6
        mask = _KEY_TILE[phase : phase + length]
        xored = int.from_bytes(data, "little") ^ int.from_bytes(mask, "little")
        return xored.to_bytes(length, "little")
    parts: list[bytes] = []
    pos = 0
    while pos < length:
        step = min(_MASK_CHUNK, length - pos)
        phase = (offset + pos) % 6
        mask = _KEY_TILE[phase : phase + step]
        xored = int.from_bytes(data[pos : pos + step], "little") ^ int.from_bytes(mask, "little")
        parts.append(xored.to_bytes(step, "little"))
        pos += step
    return b"".join(parts)


def _read_in_chunks(
    source: RangedSource,
    offset: int,
    length: int,
    limits: Limits,
    cancellation: Cancellation,
) -> bytes:
    if length == 0:
        return b""
    chunk_max = limits.io_chunk_bytes
    if length <= chunk_max:
        return read_exact_at(source, offset, length, limits, cancellation)
    parts: list[bytes] = []
    done = 0
    while done < length:
        count = min(length - done, chunk_max)
        parts.append(read_exact_at(source, offset + done, count, limits, cancellation))
        done += count
    return b"".join(parts)


def _startxref_before_eof(tail: bytes) -> int | None:
    """Parse `startxref <digits> %%EOF` inside a <=160-byte history ending in `%%EOF`."""
    if len(tail) < 5 or not tail.endswith(b"%%EOF"):
        return None
    eof_at = len(tail) - 5
    if eof_at == 0 or tail[eof_at - 1] not in (13, 10):
        return None
    marker_at = tail.rfind(b"startxref", 0, eof_at)
    if marker_at < 0:
        return None
    if marker_at > 0 and tail[marker_at - 1] not in (13, 10):
        return None
    at = marker_at + 9
    while at < eof_at and tail[at] in _TAIL_WS:
        at += 1
    first_digit = at
    xref = 0
    while at < eof_at and 48 <= tail[at] <= 57:
        xref = xref * 10 + (tail[at] - 48)
        if xref > U64_MAX:
            return None
        at += 1
    if at == first_digit or not all(byte in _TAIL_WS for byte in tail[at:eof_at]):
        return None
    return xref


def _xref_target_is_plausible(
    source: RangedSource,
    relative_offset: int,
    size: int,
    limits: Limits,
    cancellation: Cancellation,
) -> tuple[bool, int]:
    absolute = PDF_START + relative_offset
    count = min(size - absolute, 32)
    raw = _read_in_chunks(source, absolute, count, limits, cancellation)
    prefix = xor_bytes(relative_offset, raw)
    if prefix.startswith(b"xref") and len(prefix) > 4 and prefix[4] in _ASCII_WS:
        return (True, count)
    at = 0
    plen = len(prefix)
    for _ in range(2):
        first = at
        while at < plen and 48 <= prefix[at] <= 57:
            at += 1
        if at == first or at >= plen or prefix[at] not in _ASCII_WS:
            return (False, count)
        while at < plen and prefix[at] in _ASCII_WS:
            at += 1
    valid = (
        prefix[at : at + 3] == b"obj"
        and at + 3 < plen
        and prefix[at + 3] in _ASCII_WS
    )
    return (valid, count)


class KdhPdfSource:
    """A KDH input presented as a ranged PDF source without buffering the payload."""

    def __init__(
        self,
        source: RangedSource,
        pdf_len: int,
        trailing_len: int,
        scan_bytes_read: int,
    ) -> None:
        self._source = source
        self._pdf_len = pdf_len
        self._trailing_len = trailing_len
        self._scan_bytes_read = scan_bytes_read

    @classmethod
    def open(
        cls,
        source: RangedSource,
        limits: Limits | None = None,
        cancellation: Cancellation = NEVER_CANCEL,
    ) -> KdhPdfSource:
        """Validate the KDH wrapper and locate the unique `startxref`/`%%EOF` boundary."""
        resolved = Limits() if limits is None else limits
        resolved.validate()
        size = source.size()
        resolved.check_input_size(size)
        if size < PDF_START:
            raise truncated(0, PDF_START, size)

        header = _read_in_chunks(source, 0, PDF_START, resolved, cancellation)
        if header[: len(HEADER_SIGNATURE)] != HEADER_SIGNATURE:
            raise malformed(0, "KDH signature is invalid").within(KdhContext())
        if header[0x28:0x2C] not in _VALID_VERSIONS:
            raise malformed(0x28, "KDH version field is invalid").within(KdhContext())
        if size - PDF_START < 8:
            raise truncated(PDF_START, 8, size - PDF_START)
        pdf_header = xor_bytes(0, _read_in_chunks(source, PDF_START, 8, resolved, cancellation))
        if not pdf_header.startswith(b"%PDF-"):
            raise malformed(
                PDF_START,
                "decoded payload does not start with a PDF header",
            ).within(KdhContext())

        chunk_size = min(resolved.io_chunk_bytes, _SCAN_CHUNK)
        tail_carry = b""
        eof: tuple[int, int] | None = None
        candidate_bytes_read = 0
        at = PDF_START
        while at < size:
            count = min(size - at, chunk_size)
            raw = read_exact_at(source, at, count, resolved, cancellation)
            decoded = xor_bytes(at - PDF_START, raw)
            carry_len = len(tail_carry)
            combined = tail_carry + decoded
            search_from = max(0, carry_len - 4)
            while True:
                pos = combined.find(b"%%EOF", search_from)
                if pos < 0:
                    break
                end_pos = pos + 5
                search_from = pos + 1
                if end_pos <= carry_len:
                    continue
                marker = at + pos - carry_len
                hist_start = max(0, end_pos - _HISTORY_BYTES)
                xref = _startxref_before_eof(combined[hist_start:end_pos])
                if (
                    xref is not None
                    and xref < marker - PDF_START
                    and (eof is None or xref > eof[0] - PDF_START)
                ):
                    valid, bytes_read = _xref_target_is_plausible(
                        source, xref, size, resolved, cancellation
                    )
                    candidate_bytes_read += bytes_read
                    if candidate_bytes_read > U64_MAX:
                        raise invalid("KDH input byte count overflows")
                    if valid:
                        if eof is not None:
                            raise malformed(
                                marker, "ambiguous PDF end in KDH trailer"
                            ).within(KdhContext())
                        eof = (marker, xref)
            tail_carry = combined[-(_HISTORY_BYTES - 1) :]
            at += count

        if eof is None:
            raise malformed(
                size, "decoded PDF startxref and EOF were not found"
            ).within(KdhContext())
        eof_marker, _ = eof
        after_marker = eof_marker + 5
        eol_read = min(size - after_marker, 2)
        eol = b""
        if eol_read != 0:
            raw_eol = _read_in_chunks(source, after_marker, eol_read, resolved, cancellation)
            eol = xor_bytes(after_marker - PDF_START, raw_eol)
        if eol_read >= 2 and eol == b"\r\n":
            eol_len = 2
        elif eol_read >= 1 and eol[0] in (13, 10):
            eol_len = 1
        else:
            eol_len = 0
        pdf_end = after_marker + eol_len
        pdf_len = pdf_end - PDF_START
        resolved.check_input_size(pdf_len)
        scan_bytes_read = size + 8 + eol_read + candidate_bytes_read
        if scan_bytes_read > U64_MAX:
            raise invalid("KDH input byte count overflows")
        return cls(
            source=source,
            pdf_len=pdf_len,
            trailing_len=size - pdf_end,
            scan_bytes_read=scan_bytes_read,
        )

    @property
    def pdf_len(self) -> int:
        return self._pdf_len

    @property
    def trailing_len(self) -> int:
        return self._trailing_len

    @property
    def scan_bytes_read(self) -> int:
        return self._scan_bytes_read

    def size(self) -> int:
        return self._pdf_len

    def read_at(self, offset: int, length: int) -> bytes:
        if offset > self._pdf_len:
            raise invalid("KDH PDF read starts beyond payload end")
        count = min(self._pdf_len - offset, length)
        if count == 0:
            return b""
        try:
            data = self._source.read_at(PDF_START + offset, count)
        except OSError as exc:
            err = from_os_error(exc)
            raise err from err.__cause__
        read = len(data)
        if read > count:
            raise invalid("KDH source reported more bytes than requested")
        if read == 0:
            raise truncated(PDF_START + offset, count, 0)
        return xor_bytes(offset, data)


def map_pdf_offset(error: Caj2pdfError) -> Caj2pdfError:
    """Shift located `PdfContext` offsets from KDH payload coordinates to file coordinates."""
    if isinstance(error.context, PdfContext) and error.offset is not None:
        return error.with_offset(min(error.offset + PDF_START, U64_MAX))
    return error


def convert_kdh(
    source: RangedSource,
    sink: ByteSink,
    limits: Limits | None = None,
    cancellation: Cancellation = NEVER_CANCEL,
) -> PdfCopySummary:
    """Decode KDH and normalize its embedded PDF (`kdh.rs:231-245`)."""
    resolved = Limits() if limits is None else limits
    decoded = KdhPdfSource.open(source, resolved, cancellation)
    scan_bytes_read = decoded.scan_bytes_read
    try:
        summary = copy_pdf(decoded, sink, resolved, cancellation)
    except Caj2pdfError as exc:
        raise map_pdf_offset(exc) from exc.__cause__
    total_in = summary.input_bytes_read + scan_bytes_read
    if total_in > U64_MAX:
        raise invalid("KDH input byte count overflows")
    return PdfCopySummary(
        input_bytes_read=total_in,
        output_bytes_written=summary.output_bytes_written,
        pages_converted=summary.pages_converted,
        bookmarks_written=summary.bookmarks_written,
    )


__all__ = [
    "HEADER_SIGNATURE",
    "PDF_START",
    "KdhPdfSource",
    "convert_kdh",
    "map_pdf_offset",
    "xor_bytes",
]
