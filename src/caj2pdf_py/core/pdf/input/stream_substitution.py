"""Measured four-to-two-byte expansion recovery inside damaged CAJ Flate streams.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/pdf/input/stream_substitution.rs`
(MIT licence).  Never performs unrestricted text replacement: original lengths,
zlib checksums, SHA-256 digests, and every original page-table anchor must
corroborate it.
"""

from __future__ import annotations

import hashlib
import zlib
from bisect import bisect_left, bisect_right
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ...error import U64_MAX, Caj2pdfError, ErrorKind, IoFailureError, from_os_error, invalid
from ...error import cancelled as _cancelled
from ...iosrc import Cancellation, RangedSource, read_exact_at
from ...limits import Limits
from ..types import PdfRange, pdf_error
from .fragment_inspect import PageKind
from .index import Reader

if TYPE_CHECKING:
    from ...caj.metadata import CajMetadata
    from ..fragment import FragmentObject
    from .fragment_scan import FragmentScan, StreamFailure

_EXPANDED = b"\xca\xa7\xc2\xe4"
_ORIGINAL = b"\xb5\xf4"
_WINDOW = 4096
_MAX_ENCODED = 256 * 1024
_MAX_DECODED = 4 * 1024 * 1024
MAX_CANDIDATES = 64

# 64-bit Rust `size_of` values.
_CANDIDATE_BYTES = 96  # FragmentObject (24) + PdfRange (16) + [u8; 32] (32) + Vec<u64> (24)
_SITE_BYTES = 16  # u64 + u64
_U64_BYTES = 8
_PAGE_ANCHOR_BYTES = 16  # (u32, u64) padded


@dataclass(slots=True)
class Candidate:
    """One verified Flate stream substitution candidate (`stream_substitution.rs:23-34`)."""

    object: FragmentObject
    encoded: PdfRange
    digest: bytes
    positions: list[int]

    def retained_bytes(self) -> int:
        return _CANDIDATE_BYTES + len(self.positions) * _U64_BYTES

    def verify(
        self,
        source: RangedSource,
        limits: Limits,
        cancellation: Cancellation,
    ) -> None:
        hasher = hashlib.sha256()
        at = 0
        while at < self.encoded.length:
            count = min(self.encoded.length - at, _WINDOW, limits.io_chunk_bytes)
            chunk = read_exact_at(
                source, self.encoded.offset + at, count, limits, cancellation
            )
            hasher.update(chunk)
            at += count
        if hasher.digest() != self.digest:
            raise pdf_error(
                ErrorKind.MALFORMED,
                self.encoded.offset,
                (self.object.reference.number, 0),
                "source stream changed after substitution validation",
            )


def candidate(
    reader: Reader,
    start: int,
    stream: StreamFailure,
    corrected: int,
    end: int,
) -> Candidate | None:
    """Probe a uniquely framed, understated direct-Length simple Flate stream (`L38-130`)."""
    from ..fragment import FragmentObject

    assert stream.length is not None
    declared = stream.length
    extra = corrected - declared
    if (
        not stream.simple_flate
        or stream.reference.generation != 0
        or stream.inspection_error is not None
        or extra % 2 != 0
        or declared < 7
        or not (8 <= corrected <= _MAX_ENCODED)
    ):
        return None
    data_at = start + stream.data_start
    if reader.byte(data_at + corrected - 1) != 10:  # b'\n'
        return None
    encoded = PdfRange(offset=reader.absolute(data_at), length=corrected - 1)
    positions: list[int] = []
    hasher = hashlib.sha256()
    max_sites = extra // 2
    min_start = 2
    max_start = encoded.length - 8  # start + 4 <= encoded.length - 4
    tail = b""
    consumed = 0
    while consumed < encoded.length:
        amount = min(encoded.length - consumed, _WINDOW)
        chunk = reader.read_bytes(data_at + consumed, amount)
        hasher.update(chunk)
        buf = tail + chunk
        base = consumed - len(tail)
        search_from = 0
        while True:
            idx = buf.find(_EXPANDED, search_from)
            if idx < 0:
                break
            rel_start = base + idx
            search_from = idx + 1
            if min_start <= rel_start <= max_start:
                if len(positions) == max_sites:
                    return None
                reader.limits.check_allocation((len(positions) + 1) * _U64_BYTES)
                positions.append(encoded.offset + rel_start)
        tail = buf[-3:] if len(buf) >= 3 else buf
        consumed += amount
    if not positions or len(positions) * 2 != extra:
        return None
    digest = hasher.digest()
    # Check the decoder's bounded state allocation before constructing it.
    reader.limits.check_allocation(64 * 1024)
    orig_status, _ = _inflate(reader.source, encoded, reader.limits, reader.cancellation)
    if orig_status != "invalid":
        return None
    site_list = _sites(positions, reader.limits)
    sub_source = SubstitutedSource(reader.source, site_list, reader.limits, reader.cancellation)
    repaired = PdfRange(offset=encoded.offset, length=declared - 1)
    try:
        rep_status, rep_in = _inflate(sub_source, repaired, reader.limits, reader.cancellation)
    except Caj2pdfError as exc:
        raise sub_source.locate(exc) from None
    if rep_status != "valid" or rep_in != repaired.length:
        return None
    result = Candidate(
        object=FragmentObject(
            reference=stream.reference,
            range=PdfRange(offset=reader.absolute(start), length=end - start),
        ),
        encoded=encoded,
        digest=digest,
        positions=positions,
    )
    result.verify(reader.source, reader.limits, reader.cancellation)
    return result


def _inflate(
    source: RangedSource,
    pdf_span: PdfRange,
    limits: Limits,
    cancellation: Cancellation,
) -> tuple[str, int]:
    """Bounded zlib decompression check matching `flate2::Decompress::new(true)` (`L139-188`)."""
    decoder = zlib.decompressobj(15)
    fetched = 0
    total_fed = 0
    total_out = 0
    pending = b""
    while True:
        if cancellation.is_cancelled():
            raise _cancelled()
        if not pending and fetched < pdf_span.length:
            take = min(pdf_span.length - fetched, _WINDOW, limits.io_chunk_bytes)
            pending = read_exact_at(source, pdf_span.offset + fetched, take, limits, cancellation)
            fetched += take
            total_fed += take
        before_pending = len(pending)
        try:
            out = decoder.decompress(pending, _WINDOW)
        except zlib.error:
            return ("invalid", 0)
        pending = decoder.unconsumed_tail
        total_out += len(out)
        limits.check_allocation(total_out)
        if total_out > _MAX_DECODED:
            return ("outside", 0)
        if decoder.eof:
            # In CPython zlib, after a prior partial-output step (`max_length`),
            # both `unconsumed_tail` and `unused_data` mirror the trailing bytes
            # past Z_STREAM_END; subtract `unused_data` only once.
            total_in = total_fed - len(decoder.unused_data)
            return ("valid", total_in)
        if len(pending) == before_pending and not out:
            return ("invalid", 0)


@dataclass(frozen=True, slots=True)
class Site:
    """Mapping from one 4-byte physical expansion to its 2-byte logical offset."""

    source: int
    logical: int


def _sites(positions: Sequence[int], limits: Limits) -> list[Site]:
    needed = len(positions) * _SITE_BYTES
    limits.check_allocation(needed)
    return [Site(source=pos, logical=pos - 2 * i) for i, pos in enumerate(positions)]


class Plan:
    """Whole-file verified Flate stream substitution plan (`L251-350`)."""

    def __init__(self, sites: list[Site], candidates: list[Candidate]) -> None:
        self._sites = sites
        self._candidates = candidates

    @classmethod
    def from_scan(
        cls,
        scan: FragmentScan,
        metadata: CajMetadata,
        limits: Limits,
    ) -> Plan | None:
        candidates = scan.substitutions
        scan.substitutions = []
        if (
            not candidates
            or scan.damaged
            or any(o.inspection_error is not None or o.inspection is None for o in scan.objects)
        ):
            return None
        positions: list[int] = []
        for item in candidates:
            if not any(o.object == item.object for o in scan.objects):
                return None
            needed = (len(positions) + len(item.positions)) * _U64_BYTES
            limits.check_allocation(needed)
            positions.extend(item.positions)
        positions.sort()
        for i in range(1, len(positions)):
            if positions[i - 1] + 4 > positions[i]:
                return None
        site_list = _sites(positions, limits)
        source_ends = [s.source + 4 for s in site_list]
        page_count = len(metadata.page_rows)
        limits.check_allocation(page_count * _PAGE_ANCHOR_BYTES)
        pages: list[tuple[int, int]] = []
        for obj in scan.objects:
            assert obj.inspection is not None
            if isinstance(obj.inspection.kind, PageKind):
                if obj.object.reference.generation != 0 or len(pages) == page_count:
                    return None
                pages.append((obj.object.reference.number, obj.object.range.offset))
        if len(pages) != page_count:
            return None
        pages.sort()
        page_nums = [p[0] for p in pages]
        moved = False
        for row in metadata.page_rows:
            idx = bisect_left(page_nums, row.page_object_id)
            if idx >= len(page_nums) or page_nums[idx] != row.page_object_id:
                return None
            physical = pages[idx][1]
            count = bisect_right(source_ends, physical)
            if physical - count * 2 != row.offset:
                return None
            if physical != row.offset:
                moved = True
        return cls(site_list, candidates) if moved else None

    def source(
        self,
        source: RangedSource,
        limits: Limits,
        cancellation: Cancellation,
    ) -> SubstitutedSource:
        return SubstitutedSource(source, self._sites, limits, cancellation)

    def verify(
        self,
        source: RangedSource,
        limits: Limits,
        cancellation: Cancellation,
    ) -> None:
        for item in self._candidates:
            item.verify(source, limits, cancellation)


class _SourceFailure(OSError):
    """Sentinel wrapping a physical-offset error from the underlying source."""

    def __init__(self, original: Caj2pdfError) -> None:
        super().__init__(str(original))
        self.original = original


def _wrap_source_error(exc: Caj2pdfError) -> IoFailureError:
    return IoFailureError(_SourceFailure(exc))


class SubstitutedSource:
    """Sparse ranged view reversing verified 4-to-2-byte expansions (`L353-474`)."""

    def __init__(
        self,
        source: RangedSource,
        sites: Sequence[Site],
        limits: Limits,
        cancellation: Cancellation,
    ) -> None:
        original_size = source.size()
        delta = len(sites) * 2
        if original_size < delta:
            raise invalid("CAJ substitution size underflows")
        self._source = source
        self._sites = sites
        self._logical_ends = [s.logical + 2 for s in sites]
        self._size = original_size - delta
        self._original_size = original_size
        self._limits = limits
        self._cancellation = cancellation

    def size(self) -> int:
        return self._size

    def locate(self, error: Caj2pdfError) -> Caj2pdfError:
        """Restore underlying physical errors or map a logical offset to physical (`L383-397`)."""
        if isinstance(error, IoFailureError) and isinstance(error.error, _SourceFailure):
            return error.error.original
        if error.offset is not None:
            idx = bisect_right(self._logical_ends, error.offset)
            mapped = min(error.offset + 2 * idx, U64_MAX)
            return error.with_offset(mapped)
        return error

    def read_at(self, offset: int, length: int) -> bytes:
        if self._cancellation.is_cancelled():
            raise _cancelled()
        if self._source.size() != self._original_size:
            raise invalid("source size changed after substitution validation")
        if offset >= self._size or length == 0:
            return b""
        index = bisect_right(self._logical_ends, offset)
        site = self._sites[index] if index < len(self._sites) else None
        if site is not None and offset >= site.logical:
            actual = bytearray()
            chunk_max = self._limits.io_chunk_bytes
            done = 0
            while done < 4:
                step = min(4 - done, chunk_max)
                try:
                    actual.extend(
                        read_exact_at(
                            self._source,
                            site.source + done,
                            step,
                            self._limits,
                            self._cancellation,
                        )
                    )
                except Caj2pdfError as exc:
                    raise _wrap_source_error(exc) from None
                done += step
            if bytes(actual) != _EXPANDED:
                raise pdf_error(
                    ErrorKind.MALFORMED,
                    site.logical,
                    None,
                    "source bytes changed after substitution validation",
                )
            start = offset - site.logical
            count = min(length, 2 - start, chunk_max)
            return _ORIGINAL[start : start + count]
        end = self._size if site is None else site.logical
        count = min(end - offset, length, self._limits.io_chunk_bytes)
        try:
            data = self._source.read_at(offset + 2 * index, count)
        except OSError as exc:
            raise _wrap_source_error(from_os_error(exc)) from None
        except Caj2pdfError as exc:
            raise _wrap_source_error(exc) from None
        if len(data) > count:
            raise invalid("CAJ substitution source over-read")
        return data


__all__ = ["MAX_CANDIDATES", "Candidate", "Plan", "Site", "SubstitutedSource", "candidate"]
