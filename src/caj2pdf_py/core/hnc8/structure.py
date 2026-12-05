"""Structure-only diagnostics for unseen HN/C8 profiles.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/hnc8/structure.rs` (MIT
licence).  These helpers reuse the page-text readers and report which one
accepts a page, with counts and lengths only.  They never return text,
titles or image payload bytes, and they add no format interpretation.

`inspect_text` calls `read_page_text` and `visit_native_records`, and
`application_info_tail` calls the trailer reader of the C8 package.  Their
Rust sources (`hnc8/text.rs`, `hnc8/text/raw.rs`, `hnc8/text/records.rs`,
`hnc8/inflate.rs`, `hnc8/native.rs:184-483` and `hnc8/appinfo.rs:172-216`)
have no Python modules of their own yet, so this module carries private
ports of them, prefixed with an underscore, until dedicated modules exist.
Only framing, record counts and decoded lengths are reported; image
coordinates are parsed because the record grammar needs them, and are then
dropped.

The Rust `inflate.rs` drives the flate2 (miniz_oxide) decoder step by step
through caller-owned buffers; the port drives `zlib.decompressobj` the same
way, tracking the input each step consumed.  The four fault kinds
(`invalid`, `excess`, `end_mismatch`, `stalled`) and the reason text of
each are ported from inflate.rs and text.rs.  The offset of a fault, and
which kind a corrupt deflate stream produces, are decided by the decoder
backend, not by the port: the two backends consume input in different steps
and judge damaged streams differently, so on a corrupt stream or a wrong
declared length the reported offset and reason may differ from the
reference (an excess fault, for example, is located at the input offset
where the overrunning step began, and the two decoders take steps of
different sizes).  What agrees with the reference on every input is the
accept-or-reject decision, the framing, the record counts and the decoded
length.  Rust widths are kept explicit: the decoded
length is a u32, the restart of a u16 glyph index is checked, and the
saturating subtraction of the legacy layout is written as `max(0, ...)`.
"""

from __future__ import annotations

import zlib
from dataclasses import dataclass, replace
from enum import Enum, auto, unique
from typing import Protocol

from ..error import U32_MAX, U64_MAX, Caj2pdfError, TruncatedError
from ..iosrc import Cancellation, RangedSource, read_exact_at
from ..limits import Limits
from .container import (
    OUTLINE_RECORD_BYTES,
    PAGE_ROW_BYTES,
    Header,
    Hnc8Reader,
    Location,
    PageRecord,
    Span,
    Variant,
    read_fixed,
)

TEXT_HEADER_BYTES = 24
"""Bytes of the paired-8003 legacy compressed header (text.rs:14)."""

TEXT_CHUNK_BYTES = 64 * 1024
"""Largest source request or decoder output step of the text reader (text.rs:15)."""

TEXT_DECODER_RESERVATION_BYTES = 128 * 1024
"""Working reservation the reference backend needs for its decoder state (text.rs:23)."""

DIRECT_HEADER_BYTES = 16
"""Bytes of the direct `COMPRESSTEXT` header (text.rs:354-360)."""

COORDINATE_BYTES = 8
"""`size_of::<RawTextCoordinate>()`: four u16 words."""

I32_MAX = 2**31 - 1
"""The largest value the reference reads from an i32 field."""

TRAILER_WINDOW = 32
"""Bytes at the end of the source that may hold the application-info trailer (appinfo.rs:30)."""

TRAILER_MARKER = b"APPINFOSIGN "
"""The trailer marker, including its trailing space (appinfo.rs:27)."""

TRAILER_MARKER_NAME = b"APPINFOSIGN"
"""The marker without the space; its presence marks a malformed trailer (appinfo.rs:28)."""

TRAILER_DEFECTS: tuple[str, str] = (
    "application-info trailer: marker is not followed by a final decimal offset",
    "application-info trailer: offset overflows 64 bits",
)
"""The trailer defects that make the application-info tail absent rather than a
failure (appinfo.rs:33-36)."""


@unique
class TextFraming(Enum):
    """The page-text framing accepted by the existing readers (structure.rs:18-31)."""

    NONE = auto()
    """The indexed text span is empty."""

    RAW = auto()
    """Uncompressed HN-A records."""

    RAW_PAIRED = auto()
    """Uncompressed HN-A records after the paired `8003` page-size prefix."""

    COMPRESS_TEXT = auto()
    """A 16-byte direct `COMPRESSTEXT` header and one zlib frame."""

    LEGACY_24 = auto()
    """The 24-byte paired-`8003` and `COMPRESSTEXT` header and one zlib frame."""

    NATIVE = auto()
    """Raw C8/HN-B native records."""

    def as_str(self) -> str:
        """A stable lowercase label for reports (structure.rs:35-44)."""
        return _FRAMING_LABELS[self]


_FRAMING_LABELS: dict[TextFraming, str] = {
    TextFraming.NONE: "none",
    TextFraming.RAW: "raw",
    TextFraming.RAW_PAIRED: "raw-paired",
    TextFraming.COMPRESS_TEXT: "compresstext",
    TextFraming.LEGACY_24: "legacy-24",
    TextFraming.NATIVE: "native",
}


@dataclass(frozen=True)
class TextStructure:
    """How a page's text span is framed, without any of its content (structure.rs:49-55)."""

    framing: TextFraming
    records: int
    """Glyph, raw or native records counted by the accepting reader."""

    decoded_length: int | None
    """The inflated length of a compressed frame; `None` otherwise."""


@dataclass(frozen=True)
class ApplicationInfoTail:
    """The trailing application-info section; its contents are not parsed (structure.rs:59-65)."""

    offset: int
    """The decimal start offset declared by the trailer."""

    length: int | None
    """Bytes from `offset` to the end of the source, including the trailer;
    `None` when the declared offset is not inside the source."""


@dataclass(frozen=True)
class Trailer:
    """A final `APPINFOSIGN <decimal offset>` marker (appinfo.rs:170-171)."""

    marker: int
    """The source offset of the marker."""

    start: int
    """The decimal start offset it declares."""


def page_row_bytes(reader: Hnc8Reader) -> int:
    """Bytes per page-index row: 20, or 12 for the compact HN-B layout (structure.rs:78-80)."""
    return reader.page_row_bytes


def inspect_text(reader: Hnc8Reader) -> TextStructure:
    """Classify the current page's text with the reader that accepts it (structure.rs:89-136).

    Call after `next_page` and after reading its image descriptors.  HN-A
    and C8 use the compressed or raw page-text reader with the same
    coordinate-group rule as composition.  C8 spans whose compressed header
    is absent, and all HN-B spans, are framed as native records.  Errors are
    the first located error of the deciding reader.
    """
    header = reader.header
    limits: Limits = reader.limits
    cancellation: Cancellation = reader.cancellation
    loc = Location(header.variant, header.page_index.offset, None, None)
    current = reader.current_page
    if current is None:
        raise loc.malformed("no current page")
    page = current.page
    if page.text.length == 0:
        return TextStructure(TextFraming.NONE, 0, None)
    if header.variant is not Variant.HN_B:
        outcome = _read_page_text(reader.source, header, page, limits, cancellation)
        if isinstance(outcome, _Framed):
            text = outcome.text
            if text.zlib_frame is None and text.page_size is not None:
                framing = TextFraming.RAW_PAIRED
            elif text.zlib_frame is None:
                framing = TextFraming.RAW
            elif text.zlib_frame.offset - page.text.offset == DIRECT_HEADER_BYTES:
                framing = TextFraming.COMPRESS_TEXT
            else:
                framing = TextFraming.LEGACY_24
            return TextStructure(
                framing,
                text.record_count,
                text.decoded_length if text.zlib_frame is not None else None,
            )
        # C8 native text has neither compressed nor raw framing.
        if header.variant is Variant.C8:
            pass
        else:
            raise outcome.error
    records = _visit_native_records(reader, _Discard())
    return TextStructure(TextFraming.NATIVE, records, None)


def application_info_tail(reader: Hnc8Reader) -> ApplicationInfoTail | None:
    """Find a trailing `APPINFOSIGN <decimal offset>` marker that ends the source
    (structure.rs:143-153).

    Only its presence and extent are reported; the section itself is neither
    validated nor decoded, and a marker without a usable offset is reported
    as absent.  This does not affect the cursor.
    """
    size = reader.source.size()
    try:
        trailer = application_info_trailer(reader)
    except Caj2pdfError as error:
        if error.reason in TRAILER_DEFECTS:
            return None
        raise
    if trailer is None:
        return None
    start = trailer.start
    return ApplicationInfoTail(start, size - start if start < size else None)


def application_info_trailer(reader: Hnc8Reader) -> Trailer | None:
    """Locate a final `APPINFOSIGN <decimal start>` trailer in the last 32 bytes of the
    source, for any variant (appinfo.rs:172-216).

    `None` when that window holds no marker name; a marker that is not
    followed by a final decimal offset fitting 64 bits is malformed.
    Independent of the page cursor.
    """
    size = reader.source.size()
    loc = Location(reader.header.variant, 0, None, None)
    window_start = max(0, size - TRAILER_WINDOW)
    window = read_fixed(
        reader.source,
        reader.limits,
        reader.cancellation,
        window_start,
        size - window_start,
        loc.at(window_start),
        "application-info trailer",
    )
    digits = 0
    for byte in reversed(window):
        if not 0x30 <= byte <= 0x39:
            break
        digits += 1
    marker_at = len(window) - (digits + len(TRAILER_MARKER))
    marker_found = (
        marker_at >= 0 and window[marker_at : marker_at + len(TRAILER_MARKER)] == TRAILER_MARKER
    )
    if digits == 0 or not marker_found:
        at = window.find(TRAILER_MARKER_NAME)
        if at >= 0:
            raise loc.at(window_start + at).malformed(TRAILER_DEFECTS[0])
        return None
    marker = window_start + marker_at
    start = int(window[len(window) - digits :])
    if start > U64_MAX:
        raise loc.at(marker).malformed(TRAILER_DEFECTS[1])
    return Trailer(marker, start)


# --- Private port of hnc8/text.rs, text/raw.rs, text/records.rs and inflate.rs ---


@dataclass
class _RawTextCoordinate:
    """The position and display extent words of an image record (text.rs:27-35)."""

    x: int = 0
    y: int = 0
    width: int = 0
    height: int = 0


@dataclass(frozen=True)
class _TextCoordinates:
    """The fields of `TextCoordinates` (text.rs:40-57) that the structure report reads."""

    page_size: tuple[int, int] | None
    zlib_frame: Span | None
    decoded_length: int
    record_count: int


@dataclass(frozen=True)
class _Framed:
    """`PageText::Framed`: compressed or raw text with its framing."""

    text: _TextCoordinates


@dataclass(frozen=True)
class _Unframed:
    """`PageText::Unframed`: a span the coordinate readers do not frame (text.rs:60-70)."""

    error: Caj2pdfError


_PageText = _Framed | _Unframed


def _word(data: bytes | bytearray, at: int) -> int:
    return int.from_bytes(data[at : at + 2], "little")


def _text_location(header: Header, page: PageRecord) -> Location:
    """`location` (text.rs:162-168): the page's text span, located at its offset."""
    return Location(header.variant, page.text.offset, page.page_number, None)


def _read_page_text(
    source: RangedSource,
    header: Header,
    page: PageRecord,
    limits: Limits,
    cancellation: Cancellation,
) -> _PageText:
    """Validate either compressed HN-A/C8 text layout or uncompressed HN-A records
    (text.rs:104-160).

    Public header and page values are rechecked for consistent counts, row
    locations, nonoverlapping spans and source bounds.  HN-B is unsupported.
    Reads and decoder output are at most 64 KiB and respect
    `Limits.io_chunk_bytes`.
    """
    if header.variant is Variant.HN_B:
        raise _text_location(header, page).unsupported("text framing variant")
    loc = _text_location(header, page)
    _validate_metadata(header, page, source.size(), limits, loc)
    if page.text.length < TEXT_HEADER_BYTES:
        return _Unframed(loc.truncated("page text header", TEXT_HEADER_BYTES, page.text.length))
    prefix = bytearray(4)
    _read_chunks(source, page.text.offset, prefix, 4, limits, cancellation, loc)
    tag = _word(prefix, 0)
    # The same paired page-prefix records also precede uncompressed HN-A
    # records.  Decide only at the indexed start, never by marker searching.
    prefixed_raw = False
    page_size: tuple[int, int] | None = None
    if header.variant is Variant.HN_A and tag == 0x8003:
        following = bytearray(16)
        _read_chunks(source, page.text.offset + 4, following, 16, limits, cancellation, loc)
        if following[0:2] == b"\x03\x80":
            page_size = (_word(prefix, 2), _word(following, 2))
        prefixed_raw = following[0:2] == b"\x03\x80" and _word(following, 4) in (0x800A, 0x801C)
    # C8 also carries the direct tagged grammar without compression: the
    # measured profile starts with one unmarked image record.  Native C8's
    # 800a/d300 image records remain on their separate rendering path.
    raw_c8_image = (
        header.variant is Variant.C8
        and page.image_count == 1
        and tag == 0x800A
        and prefix[2:4] == b"\0\0"
    )
    if raw_c8_image or (
        header.variant is Variant.HN_A and (prefixed_raw or tag in (0x8001, 0x800A, 0x8004))
    ):
        if prefixed_raw or tag == 0x800A:
            records = _Records.tagged(prefixed_raw).decode_markers(header.variant is Variant.HN_A)
        else:
            records = _Records.ordered()
        text = _read_raw(source, page, limits, cancellation, loc, records)
    else:
        outcome = _read_compressed_text(source, header, page, limits, cancellation)
        if isinstance(outcome, _Unframed):
            return outcome
        text = outcome.text
    return _Framed(replace(text, page_size=page_size))


def _checked_end(span: Span, size: int, loc: Location, field: str, overflow: str) -> int:
    """`checked_end` (text.rs:170-184): `overflow` names the field and that its end overflows."""
    try:
        end = span.checked_end()
    except OverflowError:
        raise loc.at(span.offset).malformed(overflow) from None
    if end > size:
        raise loc.at(span.offset).truncated(field, span.length, max(0, size - span.offset))
    return end


def _validate_metadata(
    header: Header, page: PageRecord, size: int, limits: Limits, loc: Location
) -> None:
    """Recheck the public header and page values (text.rs:186-244)."""
    if size > limits.max_input_bytes:
        raise loc.limit("source bytes", limits.max_input_bytes, size)
    if header.page_count == 0 or header.page_count > I32_MAX:
        raise loc.malformed("page count: outside positive signed 32-bit range")
    if header.page_count > limits.max_pages:
        raise loc.limit("pages", limits.max_pages, header.page_count)
    if page.page_number == 0 or page.page_number > header.page_count:
        raise loc.malformed("page number: outside declared page index")
    if header.page_index.length != header.page_count * PAGE_ROW_BYTES:
        raise loc.malformed("page index: length differs from declared row count")
    index_end = _checked_end(
        header.page_index, size, loc, "page index", "page index: end overflows u64"
    )
    if header.variant is Variant.C8:
        index_start_valid = header.page_index.offset == 0x50
    else:
        # HN-B was rejected before metadata validation.
        records = header.page_index.offset - 0x15C
        index_start_valid = (
            records >= 0
            and records % OUTLINE_RECORD_BYTES == 0
            and records // OUTLINE_RECORD_BYTES <= I32_MAX
        )
    if not index_start_valid:
        raise loc.malformed("page index: start differs from observed variant layout")
    # The index end was checked and page_number is within page_count.
    row = header.page_index.offset + (page.page_number - 1) * PAGE_ROW_BYTES
    if page.row_offset != row:
        raise loc.at(page.row_offset).malformed("page row: offset differs from declared index")
    _checked_end(page.text, size, loc, "page text span", "page text span: end overflows u64")
    if page.text.offset < index_end:
        raise loc.malformed("page text span: overlaps protected container index")
    if page.text.offset > I32_MAX or page.text.length > I32_MAX:
        raise loc.malformed("page text span: outside nonnegative signed 32-bit range")


def _read_chunks(
    source: RangedSource,
    offset: int,
    buffer: bytearray,
    length: int,
    limits: Limits,
    cancellation: Cancellation,
    loc: Location,
) -> None:
    """Fill `buffer[:length]` at `offset` in chunks of at most one I/O chunk (text.rs:246-275)."""
    current = offset
    done = 0
    chunk_bytes = min(limits.io_chunk_bytes, TEXT_CHUNK_BYTES)
    while done < length:
        count = min(length - done, chunk_bytes)
        try:
            data = read_exact_at(source, current, count, limits, cancellation)
        except Caj2pdfError as error:
            if isinstance(error, TruncatedError):
                located = loc.at(min(current + error.available, U64_MAX)).truncated(
                    "page text read", count, error.available
                )
            else:
                located = loc.at(current).locate(error)
            raise located from None
        buffer[done : done + count] = data
        done += count
        # All callers validated the containing span, so this addition fits.
        current += count


def _check_allocation(count: int, item_bytes: int, limits: Limits, loc: Location) -> None:
    """`allocate` (text.rs:277-289): bound one buffer by the allocation limit."""
    bytes_ = count * item_bytes
    if bytes_ > limits.max_allocation_bytes:
        raise loc.limit("text allocation bytes", limits.max_allocation_bytes, bytes_)


def _read_compressed_text(
    source: RangedSource,
    header: Header,
    page: PageRecord,
    limits: Limits,
    cancellation: Cancellation,
) -> _PageText:
    """Read one compressed page text, legacy or direct (text.rs:291-522)."""
    loc = _text_location(header, page)
    fixed = bytearray(TEXT_HEADER_BYTES)
    _read_chunks(source, page.text.offset, fixed, TEXT_HEADER_BYTES, limits, cancellation, loc)
    # A direct marker selects compact records.  The older tagged prefix
    # selects the fixed glyph/tail layout; its +2/+6 payload words vary.
    # Both paths validate the declared length and complete zlib frame.
    if fixed[0:12] == b"COMPRESSTEXT":
        header_bytes = DIRECT_HEADER_BYTES
    elif fixed[0:2] == b"\x03\x80" and fixed[4:6] == b"\x03\x80" and fixed[8:20] == b"COMPRESSTEXT":
        header_bytes = TEXT_HEADER_BYTES
    else:
        return _Unframed(loc.malformed("page text prefix: unsupported compressed text header"))
    decoded_length = int.from_bytes(fixed[header_bytes - 4 : header_bytes], "little")
    decoded_bytes = decoded_length
    if decoded_bytes > limits.max_output_bytes:
        raise loc.limit("text decoded output bytes", limits.max_output_bytes, decoded_bytes)
    tail_bytes = page.image_count * 28
    image_regions: _ImageRegions | None = None
    if header_bytes == TEXT_HEADER_BYTES:
        glyph_bytes = decoded_bytes - (12 + tail_bytes)
        if glyph_bytes < 0:
            raise loc.malformed("decoded text layout: too short for declared image records")
        # The measured HN-A full-page JPEG profile has one or two additional
        # 28-byte region records.  Their count is uniquely framed by the
        # 16-byte glyph area; every marker and reserved word is checked below.
        if header.variant is Variant.HN_A and page.image_count == 1 and glyph_bytes % 16 == 12:
            regions = 1
        elif header.variant is Variant.HN_A and page.image_count == 1 and glyph_bytes % 16 == 8:
            regions = 2
        else:
            regions = 0
        if regions != 0:
            region_bytes = regions * 28
            glyph_bytes -= region_bytes
            if glyph_bytes < 0:
                raise loc.malformed("decoded text layout: too short for image regions")
            kind = bytearray(4)
            _read_chunks(
                source,
                page.text.offset + page.text.length,
                kind,
                4,
                limits,
                cancellation,
                loc,
            )
            if int.from_bytes(kind, "little") != 2:
                raise loc.malformed("decoded image regions require one JPEG descriptor")
            ordinal = page.page_number - 1
            if ordinal > 0xFFFF:
                raise loc.unsupported("image region page ordinal")
            image_regions = _ImageRegions(regions, (_word(fixed, 2), _word(fixed, 6)), ordinal)
            tail_bytes += region_bytes
        if glyph_bytes % 16 != 0:
            raise loc.malformed("decoded text layout: record area is not a multiple of 16")
        # At most u32::MAX / 16 records.
        record_count = glyph_bytes // 16
    else:
        glyph_bytes = 0
        record_count = 0
    zlib_frame = Span(page.text.offset + header_bytes, page.text.length - header_bytes)
    if zlib_frame.length < 6:
        raise loc.at(zlib_frame.offset).truncated("text zlib frame", 6, zlib_frame.length)
    chunk = min(limits.io_chunk_bytes, TEXT_CHUNK_BYTES)
    input_count = min(zlib_frame.length, chunk)
    output_count = min(decoded_bytes + 1, chunk)
    if TEXT_DECODER_RESERVATION_BYTES > limits.max_allocation_bytes:
        raise loc.limit(
            "text decoder allocation reservation",
            limits.max_allocation_bytes,
            TEXT_DECODER_RESERVATION_BYTES,
        )
    _check_allocation(input_count, 1, limits, loc)
    _check_allocation(output_count, 1, limits, loc)
    _check_allocation(page.image_count, COORDINATE_BYTES, limits, loc)
    input_buffer = bytearray(input_count)
    output_buffer = bytearray(output_count)
    coordinates = [_RawTextCoordinate() for _ in range(page.image_count)]
    if header_bytes == DIRECT_HEADER_BYTES:
        records = _Records.tagged(False)
    else:
        records = (
            _Records.fixed(8 + glyph_bytes, max(0, decoded_bytes - tail_bytes), record_count)
            .decode_markers(header.variant is Variant.HN_A)
            .image_regions(image_regions)
        )
    frame_loc = loc.at(zlib_frame.offset)
    inflate = _ExactInflate(zlib_frame.offset, zlib_frame.length, decoded_bytes)
    while True:
        if cancellation.is_cancelled():
            raise loc.at(inflate.position()).cancelled()
        read = inflate.next_read(input_count)
        if read is not None:
            at, length = read
            _read_chunks(source, at, input_buffer, length, limits, cancellation, loc)
        writable = inflate.writable(output_count)
        try:
            step = inflate.step(input_buffer, output_buffer, writable)
        except _InflateFault as fault:
            raise _inflate_error(loc, inflate, fault) from None
        if cancellation.is_cancelled():
            raise loc.at(inflate.position()).cancelled()
        try:
            inflate.check_length(step)
            records.consume(step.before_out, output_buffer[: step.produced], coordinates, frame_loc)
            finished = inflate.finished(step)
        except _InflateFault as fault:
            raise _inflate_error(loc, inflate, fault) from None
        if finished:
            break
    record_count = records.finish(coordinates, frame_loc)
    return _Framed(_TextCoordinates(None, zlib_frame, decoded_length, record_count))


_INFLATE_REASONS = {
    "invalid": "text zlib frame: invalid stream, dictionary or checksum",
    "excess": "decoded text length: output exceeds declared length",
    "end_mismatch": "text zlib frame: end differs from declared compressed/decoded span",
    "stalled": "text zlib frame: truncated stream or decoder made no progress",
}


class _InflateFault(Exception):
    """An inflate failure at an offset relative to the frame (inflate.rs:83-96).

    The kind is the Rust one.  The offset is where Python's zlib backend was
    when the step failed, which need not be the reference decoder's position.
    """

    def __init__(self, kind: str, relative: int) -> None:
        super().__init__(kind)
        self.kind = kind
        self.relative = relative


@dataclass(frozen=True)
class _Inflated:
    """What one `_ExactInflate.step` produced (inflate.rs:20-32)."""

    before_in: int
    before_out: int
    produced: int
    ended: bool


class _ExactInflate:
    """One zlib stream of declared compressed and decoded lengths (inflate.rs:15-151)."""

    def __init__(self, offset: int, compressed: int, decoded: int) -> None:
        self._decompressor = zlib.decompressobj()
        self.offset = offset
        self.compressed = compressed
        self.decoded = decoded
        self.total_in = 0
        self.total_out = 0
        self._fetched = 0
        self._buffered = 0
        self._used = 0

    def position(self) -> int:
        """The source offset of the next undecoded input byte."""
        return self.offset + self.total_in

    def next_read(self, capacity: int) -> tuple[int, int] | None:
        """The source offset and length to read into the input buffer, when the buffered
        input is used up (inflate.rs:66-76)."""
        if self._used < self._buffered or self._fetched == self.compressed:
            return None
        at = self.offset + self._fetched
        length = min(self.compressed - self._fetched, capacity)
        self._fetched += length
        self._buffered = length
        self._used = 0
        return at, length

    def writable(self, capacity: int) -> int:
        """The output window length that leaves one sentinel byte past the declared
        length (inflate.rs:78-81)."""
        return min(self.decoded - self.total_out + 1, capacity)

    def step(self, input_buffer: bytearray, output_buffer: bytearray, writable: int) -> _Inflated:
        """Inflate the buffered part of the input into the output (inflate.rs:83-107)."""
        before_in = self.total_in
        before_out = self.total_out
        data = bytes(input_buffer[self._used : self._buffered])
        try:
            produced = self._decompressor.decompress(data, writable)
        except zlib.error:
            raise _InflateFault("invalid", before_in) from None
        # The bytes zlib did not consume: those after the stream end, or those it
        # could not process within the output window.
        if self._decompressor.eof:
            leftover = self._decompressor.unused_data
        else:
            leftover = self._decompressor.unconsumed_tail
        consumed = len(data) - len(leftover)
        self._used += consumed
        self.total_in += consumed
        self.total_out += len(produced)
        output_buffer[: len(produced)] = produced
        return _Inflated(before_in, before_out, len(produced), self._decompressor.eof)

    def check_length(self, step: _Inflated) -> None:
        """Refuse output past the declared decoded length (inflate.rs:109-115)."""
        if self.total_out > self.decoded:
            raise _InflateFault("excess", step.before_in)

    def finished(self, step: _Inflated) -> bool:
        """Whether the stream ended, exactly at both declared lengths (inflate.rs:117-133)."""
        if step.ended:
            if self.total_in != self.compressed or self.total_out != self.decoded:
                raise _InflateFault("end_mismatch", self.total_in)
            return True
        if self.total_in == step.before_in and self.total_out == step.before_out:
            raise _InflateFault("stalled", step.before_in)
        return False


def _inflate_error(loc: Location, inflate: _ExactInflate, fault: _InflateFault) -> Caj2pdfError:
    """The located error of one inflate fault (the `fault` closure of text.rs:457-471)."""
    return loc.at(inflate.offset + fault.relative).malformed(_INFLATE_REASONS[fault.kind])


def _read_raw(
    source: RangedSource,
    page: PageRecord,
    limits: Limits,
    cancellation: Cancellation,
    loc: Location,
    records: _Records,
) -> _TextCoordinates:
    """Observed uncompressed HN-A records, with no text or whole-page buffering (raw.rs:7-59)."""
    bytes_ = page.text.length
    if bytes_ > limits.max_output_bytes:
        raise loc.limit("raw text bytes", limits.max_output_bytes, bytes_)
    chunk = min(limits.io_chunk_bytes, TEXT_CHUNK_BYTES, bytes_)
    _check_allocation(chunk, 1, limits, loc)
    _check_allocation(page.image_count, COORDINATE_BYTES, limits, loc)
    buffer = bytearray(chunk)
    coordinates = [_RawTextCoordinate() for _ in range(page.image_count)]
    offset = 0
    while offset < bytes_:
        length = min(bytes_ - offset, chunk)
        _read_chunks(source, page.text.offset + offset, buffer, length, limits, cancellation, loc)
        records.consume(page.text.offset + offset, buffer[:length], coordinates, loc)
        offset += length
    record_count = records.finish(coordinates, loc)
    return _TextCoordinates(None, None, bytes_, record_count)


class _Stage:
    """Where the ordered uncompressed HN-A record sequence is (records.rs:6-13)."""

    START = "start"
    X = "x"
    Y = "y"
    GLYPHS = "glyphs"
    IMAGES = "images"
    END = "end"


@dataclass(frozen=True)
class _ImageRegions:
    """Non-rendering regions following one full-page JPEG placement (records.rs:38-42)."""

    count: int
    page_size: tuple[int, int]
    ordinal: int

    def check_byte(self, at: int, glyph_end: int, byte: int, loc: Location) -> None:
        """Check the fixed prefix, the placement record and the terminator (records.rs:44-78)."""
        expected: int | None
        if at < 8:
            expected = (0x1C, 0x80, 0, 0, 0xCE, 0x80, 0, 0)[at]
        elif at < glyph_end:
            expected = None  # The fixed glyph parser checks its own markers.
        else:
            relative = at - glyph_end
            record = relative // 28
            within = relative % 28
            if record == self.count + 1:
                end = (4, 0x80, self.ordinal & 0xFF, self.ordinal >> 8)
                expected = end[within] if within < 4 else None
            elif record == 0:
                placement = [0] * 28
                placement[0:2] = [0x0A, 0x80]
                placement[8:10] = list(self.page_size[0].to_bytes(2, "little"))
                placement[10:12] = list(self.page_size[1].to_bytes(2, "little"))
                # Both observed values of this opaque placement flag render
                # identically in original viewer controls.  Other bits fail.
                if within == 12 and byte <= 1:
                    expected = None
                else:
                    expected = placement[within]
            elif within in (0, 1):
                expected = (0x0A, 0x80)[within]
            elif 4 <= within <= 11:
                expected = None  # Region coordinates do not place an image.
            elif within == 12:
                expected = record - 1
            else:
                expected = 0
        if expected is not None and expected != byte:
            raise loc.malformed("decoded image regions: invalid prefix, placement or record")


@dataclass(frozen=True)
class _Ordered:
    stage: str = _Stage.START


@dataclass(frozen=True)
class _Tagged:
    page_prefix: bool


@dataclass(frozen=True)
class _Fixed:
    glyph_end: int
    tail_start: int


_Grammar = _Ordered | _Tagged | _Fixed


def _decode_image_markers(marker: bytes | bytearray, coordinate: _RawTextCoordinate) -> None:
    """Decode the independently verified HN-A image marker (records.rs:363-371)."""
    if (
        marker == b"\x0a\x80\x00\xd3"
        and coordinate.x & 0xC000 == 0xC000
        and coordinate.width & 0xC000 == 0xC000
    ):
        coordinate.x &= 0x3FFF
        coordinate.width &= 0x3FFF


class _Records:
    """One streaming parser for every page-text record layout (records.rs:80-361)."""

    def __init__(self, grammar: _Grammar, limit: int) -> None:
        self.grammar = grammar
        self.bytes = bytearray(28)
        self.filled = 0
        self.needed = 4
        self.start = 0
        self.end = 0
        self.images = 0
        self.count = 0
        self.limit = limit
        self.ended = False
        self._decode_markers = False
        self._image_regions: _ImageRegions | None = None

    @classmethod
    def ordered(cls) -> _Records:
        """Ordered uncompressed HN-A records.  Errors are located at the record."""
        return cls(_Ordered(), U32_MAX)

    @classmethod
    def tagged(cls, page_prefix: bool) -> _Records:
        """Tagged records, accepting the paired `8003` page prefix and the `80ce`
        control of the raw profile when `page_prefix` is set (records.rs:103-107)."""
        return cls(_Tagged(page_prefix), U32_MAX)

    @classmethod
    def fixed(cls, glyph_end: int, tail_start: int, record_count: int) -> _Records:
        """The fixed glyph/tail layout of `record_count` checked glyph records
        (records.rs:109-117)."""
        records = cls(_Fixed(glyph_end, tail_start), record_count)
        records.count = record_count
        return records

    def decode_markers(self, decode: bool) -> _Records:
        """The verified HN-A profiles decode image marker bits; the others preserve raw words."""
        self._decode_markers = decode
        return self

    def image_regions(self, regions: _ImageRegions | None) -> _Records:
        self._image_regions = regions
        return self

    def consume(
        self,
        offset: int,
        data: bytes | bytearray,
        coordinates: list[_RawTextCoordinate],
        loc: Location,
    ) -> None:
        """Consume text bytes at `offset`, a source offset for raw text and a decoded
        offset for compressed text (records.rs:128-194)."""
        self.end = offset + len(data)
        if isinstance(self.grammar, _Fixed):
            self._consume_fixed(
                offset, data, coordinates, loc, self.grammar.glyph_end, self.grammar.tail_start
            )
            return
        for index, byte in enumerate(data):
            if self.ended:
                break  # Remaining indexed bytes are opaque, but still read and hashed.
            if self.filled == 0:
                self.start = offset + index
            self.bytes[self.filled] = byte
            self.filled += 1
            if self.filled != self.needed:
                continue
            at = loc.at(self.start) if isinstance(self.grammar, _Ordered) else loc
            if self.needed == 28:
                coordinate = _RawTextCoordinate(
                    _word(self.bytes, 4),
                    _word(self.bytes, 6),
                    _word(self.bytes, 8),
                    _word(self.bytes, 10),
                )
                if self._decode_markers:
                    _decode_image_markers(self.bytes[0:4], coordinate)
                coordinates[self.images] = coordinate
                self.images += 1
                if isinstance(self.grammar, _Ordered):
                    self.grammar = replace(
                        self.grammar,
                        stage=_Stage.END if self.images == len(coordinates) else _Stage.IMAGES,
                    )
            else:
                if self.count == self.limit:
                    raise at.limit("text records", self.limit, self.count + 1)
                self.count += 1
                kind, reason = self._next(len(coordinates))
                if kind == "image":
                    self.needed = 28
                    continue
                if kind == "end":
                    self.ended = True
                elif kind == "error":
                    raise at.malformed(reason)
            self.filled = 0
            self.needed = 4

    def _next(self, descriptors: int) -> tuple[str, str]:
        """Classify the completed four-byte record against the grammar (records.rs:197-241)."""
        tag = _word(self.bytes, 0)
        images_left = self.images < descriptors
        grammar = self.grammar
        if isinstance(grammar, _Ordered):
            stage = grammar.stage
            if stage in (_Stage.START, _Stage.GLYPHS) and tag == 0x8001:
                self.grammar = replace(grammar, stage=_Stage.X)
            elif stage == _Stage.X and tag == 0x8070:
                self.grammar = replace(grammar, stage=_Stage.Y)
            elif stage == _Stage.Y and tag == 0x8071:
                self.grammar = replace(grammar, stage=_Stage.GLYPHS)
            elif stage == _Stage.GLYPHS and tag <= 0x7FFF:
                self.grammar = replace(grammar, stage=_Stage.GLYPHS)
            elif stage in (_Stage.GLYPHS, _Stage.IMAGES) and tag == 0x800A and images_left:
                return "image", ""
            elif (
                stage in (_Stage.START, _Stage.GLYPHS, _Stage.END)
                and tag == 0x8004
                and not images_left
            ):
                return "end", ""
            else:
                return "error", "raw text record: unexpected tag or record order"
            return "record", ""
        if isinstance(grammar, _Tagged):
            if tag == 0x8003 and grammar.page_prefix and self.count <= 2:
                return "record", ""
            # Only observed in the raw profile, with a zero payload.
            # No glyph semantics are assigned to the control.
            if tag == 0x80CE and grammar.page_prefix and self.bytes[2:4] == b"\0\0":
                return "record", ""
            if tag == 0x800A:
                if images_left:
                    return "image", ""
                return "error", "decoded image records: more image records than source descriptors"
            if tag == 0x8004:
                return "end", ""
            if tag <= 0x7FFF or tag in (0x8001, 0x801C, 0x801D, 0x80FF, 0x8070, 0x8071):
                return "record", ""
            return "error", "decoded text record: unknown control tag"
        raise AssertionError("the fixed layout is positional")

    def _consume_fixed(
        self,
        offset: int,
        data: bytes | bytearray,
        coordinates: list[_RawTextCoordinate],
        loc: Location,
        glyph_end: int,
        tail_start: int,
    ) -> None:
        """Check the fixed glyph markers byte by byte and retain each image record's
        marker and coordinate across chunk boundaries (records.rs:243-320)."""
        for index, byte in enumerate(data):
            at = offset + index
            if self._image_regions is not None:
                self._image_regions.check_byte(at, glyph_end, byte, loc)
                if at >= glyph_end + 28:
                    continue  # Validated region metadata and terminator, no image placement.
            if 8 <= at < glyph_end:
                within = (at - 8) % 16
                if within in (0, 1):
                    expected: int | None = (0x70, 0x80)[within]
                elif within in (4, 5):
                    expected = (0x71, 0x80)[within - 4]
                elif within in (8, 9):
                    expected = (0x01, 0x80)[within - 8]
                else:
                    expected = None
                if expected is not None and expected != byte:
                    raise loc.malformed("decoded text marker: differs from observed record marker")
            elif at >= tail_start - 4:
                relative = at - (tail_start - 4)
                within = relative % 28
                if within < 4:
                    self.bytes[within] = byte
                elif within < 12:
                    coordinate = coordinates[relative // 28]
                    words = ("x", "y", "width", "height")
                    field = words[(within - 4) // 2]
                    value = getattr(coordinate, field) | (byte << ((within % 2) * 8))
                    setattr(coordinate, field, value)
                    if within == 11 and self._decode_markers:
                        _decode_image_markers(self.bytes[0:4], coordinate)

    def finish(self, coordinates: list[_RawTextCoordinate], loc: Location) -> int:
        """The record count once the text is complete (records.rs:323-343)."""
        if isinstance(self.grammar, _Fixed):
            return self.count
        if isinstance(self.grammar, _Ordered) and not self.ended:
            raise loc.at(self.end).malformed(
                "raw text records: missing image records or end marker"
            )
        if isinstance(self.grammar, _Tagged) and not self.ended:
            raise loc.malformed("decoded text records: missing complete terminator")
        del coordinates[self.images :]
        return self.count


# --- Private port of hnc8/native.rs:1-147 and 184-483 (record framing only) ---


@dataclass(frozen=True)
class _Control:
    """A position, style or observed four-byte control, with its original tag."""

    tag: int
    value: int


@dataclass(frozen=True)
class _ExtendedControl:
    """An observed eight-byte control; its two payload words are uninterpreted."""

    tag: int
    value: int
    words: tuple[int, int]


@dataclass(frozen=True)
class _Glyph:
    """A glyph code with the current run context; not Unicode."""

    x: int
    y: int
    style: int
    code: int


@dataclass(frozen=True)
class _Drawing:
    """Two coordinate pairs with a checked, variant-specific record boundary."""

    tag: int
    style: int
    points: tuple[tuple[int, int], tuple[int, int]]


@dataclass(frozen=True)
class _Image:
    """Thirteen words after the image marker."""

    words: tuple[int, ...]


@dataclass(frozen=True)
class _ImageReference:
    """The observed `810a/d300` image form; `reference` locates the raw name bytes."""

    coordinate: _RawTextCoordinate
    reference: Span


@dataclass(frozen=True)
class _EncodedString:
    """The observed `80cc/01xx` encoded-string record; its role is uninterpreted."""

    value: int
    payload: Span


@dataclass(frozen=True)
class _End:
    """The final record and its uninterpreted payload, if present."""

    value: int | None


_NativeRecord = (
    _Control
    | _ExtendedControl
    | _Glyph
    | _Drawing
    | _Image
    | _ImageReference
    | _EncodedString
    | _End
)


class _NativeRecordVisitor(Protocol):
    """Receives one record at a time in source order (native.rs:150-152)."""

    def visit(self, offset: int, record: _NativeRecord) -> None: ...


class _Discard:
    """A visitor that keeps nothing (structure.rs:67-73)."""

    def visit(self, offset: int, record: _NativeRecord) -> None:
        return None


def _hn_b_admits(tag: int, value: int) -> bool:
    """The independently controlled HN-B native tag/value pairs (native.rs:213-233)."""
    if tag in (0x8001, 0x8002, 0x8004):
        return True
    if tag == 0x801D and value in (0, 3, 4):
        return True
    if tag == 0x801C and value == 4:
        return True
    if tag == 0x8067 and value in (5, 6, 7, 9, 18):
        return True
    if tag == 0x8069 and value == 0x1084:
        return True
    if tag == 0x80CE and value in (0, 1):
        return True
    if tag in (0x8070, 0x8071) and value in (0x001C, 0x0024, 0x002B):
        return True
    if 0x8072 <= tag <= 0x8074:
        return True
    if tag == 0x8024 and value in (0x2800, 0x2815, 0x281D):
        return True
    if tag == 0xC053:
        return True
    if tag == 0xFFFF and value == 5:
        return True
    if tag == 0x8006 and value in (0xA381, 0xA383, 0xA385):
        return True
    if tag == 0xC052 and value == 0xA385:
        return True
    return tag == 0x800A and value == 0xD300


def _is_drawing(tag: int, value: int, variant: Variant) -> bool:
    """The drawing tag/value pairs (native.rs:331-337)."""
    if tag == 0x8006 and value in (0xA381, 0xA383, 0xA385, 0xA387, 0xA38B, 0xA38D):
        return True
    if tag == 0x8010 and value in (1, 2, 46, 117):
        return True
    if tag == 0x8090:
        return True
    return variant is Variant.C8 and (
        (tag == 0x8007 and value in (0xA380, 0xA382)) or (tag == 0x8008 and value == 0xA380)
    )


def _native_bytes(
    reader: Hnc8Reader,
    offset: int,
    end: int,
    data: bytearray,
    start: int,
    count: int,
    at: Location,
) -> None:
    """Read `count` bytes of the current record into `data[start:]` (native.rs:485-517)."""
    # Every requested offset is within the already checked page interval.
    if count > end - offset:
        raise at.at(offset).truncated("native record", count, end - offset)
    data[start : start + count] = read_fixed(
        reader.source,
        reader.limits,
        reader.cancellation,
        offset,
        count,
        at.at(offset),
        "native record",
    )


def _visit_native_records(reader: Hnc8Reader, visitor: _NativeRecordVisitor) -> int:
    """Visit admitted C8 or HN-B raw native records without allocating (native.rs:184-483).

    Call `next_page` first.  This does not consume image descriptors, decode
    characters or enable conversion.  Unknown framing stops at its source byte.
    """
    header = reader.header
    cancellation: Cancellation = reader.cancellation
    current = reader.current_page
    loc = Location(
        header.variant,
        header.page_index.offset if current is None else current.page.text.offset,
        None if current is None else current.page.page_number,
        None,
    )
    if current is None:
        raise loc.malformed("no current page")
    page = current.page
    variant = header.variant
    is_hn_b = variant is Variant.HN_B
    if variant not in (Variant.C8, Variant.HN_B):
        raise loc.unsupported("native record variant")
    if cancellation.is_cancelled():
        raise loc.cancelled()
    # Metadata came from this cursor, so its span and counts are checked.
    # Unlike compressed text, a native page can be just one end record.
    if page.text.offset < header.page_index.checked_end():
        raise loc.malformed("native text span: overlaps protected container index")
    end = page.text.checked_end()
    position = page.text.offset
    count = 0
    images = 0
    y: int | None = None
    style: int | None = None
    explicit_axes: list[int | None] = [None, None]
    while position < end:
        at = loc.at(position)
        data = bytearray(28)
        bare_end = is_hn_b and end - position == 2
        length = 2 if bare_end else 4
        _native_bytes(reader, position, end, data, 0, length, at)
        tag = _word(data, 0)
        if bare_end and tag != 0x8004:
            raise at.truncated("native record", 4, 2)
        value = _word(data, 2)
        if is_hn_b and tag >= 0x8000 and not _hn_b_admits(tag, value):
            raise at.unsupported("HN-B native record tag/value")
        record: _NativeRecord
        if tag == 0x8001:
            y = value
            record = _Control(tag, value)
        elif tag == 0x8002:
            style = value
            explicit_axes = [None, None]
            record = _Control(tag, value)
        elif tag == 0x801D and value in (0, 3, 4, 28, 31):
            record = _Control(tag, value)
        elif tag == 0x8067 and (value in (0, 4, 5, 6, 7, 8, 9, 11) or (is_hn_b and value == 18)):
            record = _Control(tag, value)
        elif tag in (0x8070, 0x8071) and value in (1, 4, 22, 34, 36, 38, 40):
            record = _Control(tag, value)
        elif tag == 0x801C and 2 <= value <= 4:
            record = _Control(tag, value)
        elif tag == 0x80CE and value <= 1:
            record = _Control(tag, value)
        elif tag == 0x8024 and value in (0x2800, 0x2815, 0x281C, 0x281D):
            record = _Control(tag, value)
        elif tag in (0x8069, 0x8070, 0x8071, 0x8072, 0x8073, 0xC053, 0xFFFF) and is_hn_b:
            # Values were checked by the HN-B profile guard above.
            record = _Control(tag, value)
        elif tag == 0x8021 and value in (0x2000, 0x2009):
            record = _Control(tag, value)
        elif tag == 0x80D3 and value <= 2:
            record = _Control(tag, value)
        elif tag in (0x80D0, 0x80D2, 0x80D5, 0x9002) and value == 0:
            record = _Control(tag, value)
        elif tag == 0x80D1 and value == 1:
            record = _Control(tag, value)
        elif tag in (0x81FF, 0x80CC, 0xC052) and (
            (tag == 0x81FF and 1 <= value <= 3)
            or (tag, value) == (0x80CC, 0x0204)
            or (is_hn_b and (tag, value) == (0xC052, 0xA385))
        ):
            length = 8
            _native_bytes(reader, position + 4, end, data, 4, 4, at)
            record = _ExtendedControl(tag, value, (_word(data, 4), _word(data, 6)))
        elif tag == 0x80CC and 0x0102 <= value <= 0x01FF:
            length = (value & 0xFF) * 2
            consumed = 4
            while consumed < length:
                piece = min(length - consumed, 28)
                _native_bytes(reader, position + consumed, end, data, 0, piece, at)
                for index in range(0, piece - 1, 2):
                    pair = _word(data, index)
                    terminal_nul = pair == 0xE000 and consumed + index + 2 == length
                    if not 0xE020 <= pair <= 0xE07E and not terminal_nul:
                        raise at.at(position + consumed + index).unsupported(
                            "native encoded-string word"
                        )
                consumed += piece
            record = _EncodedString(value, Span(position + 4, length - 4))
        elif tag in (0x8072, 0x8073, 0x8074, 0xC053, 0xC054):
            record = _Control(tag, value)
        elif tag == 0xFFFF and value == 5:
            record = _Control(tag, value)
        elif _is_drawing(tag, value, variant):
            length = 12
            _native_bytes(reader, position + 4, end, data, 4, 8, at)
            record = _Drawing(
                tag,
                value,
                ((_word(data, 4), _word(data, 6)), (_word(data, 8), _word(data, 10))),
            )
        elif tag == 0x800A and value == 0xD300:
            length = 28
            _native_bytes(reader, position + 4, end, data, 4, 24, at)
            if images == page.image_count:
                raise at.malformed("native image records: exceed declared image count")
            images += 1
            record = _Image(tuple(_word(data, 2 + 2 * index) for index in range(13)))
        elif tag == 0x810A and value == 0xD300:
            _native_bytes(reader, position + 4, end, data, 4, 12, at)
            if _word(data, 12) != 0:
                raise at.at(position + 12).unsupported("native image-reference flags")
            coordinate = _RawTextCoordinate(
                _word(data, 4), _word(data, 6), _word(data, 8), _word(data, 10)
            )
            name_bytes = _word(data, 14)
            # Names are length-delimited and word-aligned.  A name already
            # aligned to four bytes need not have a NUL; independently
            # controlled older forms add four zero bytes.
            length = -(-(16 + name_bytes) // 4) * 4
            consumed = 16
            while consumed < length:
                piece = min(length - consumed, 28)
                _native_bytes(reader, position + consumed, end, data, 0, piece, at)
                for index in range(piece):
                    if consumed + index >= 16 + name_bytes and data[index] != 0:
                        raise at.at(position + consumed + index).malformed(
                            "native image reference: nonzero terminator or padding"
                        )
                consumed += piece
            if name_bytes % 4 == 0 and end - position >= length + 4:
                _native_bytes(reader, position + length, end, data, 0, 4, at)
                if data[0:4] == b"\0\0\0\0":
                    length += 4
            if images == page.image_count:
                raise at.malformed("native image records: exceed declared image count")
            images += 1
            record = _ImageReference(coordinate, Span(position + 16, name_bytes))
        elif tag == 0x8004:
            if not is_hn_b and position + length != end:
                raise at.malformed("native page end: trailing bytes in indexed text span")
            if images != page.image_count:
                raise at.malformed("native image records: differ from declared image count")
            record = _End(None if bare_end else value)
        elif tag < 0x8000:
            # Verified axis pairs establish the initial run without
            # inventing a default size when either axis is missing.
            run_style = style if style is not None else _implicit_style(variant, explicit_axes)
            if is_hn_b and run_style is None:
                raise at.unsupported("HN-B implicit native glyph style")
            if y is None or run_style is None:
                raise at.malformed("native glyph: missing run position or style")
            record = _Glyph(tag, y, run_style, value)
        else:
            raise at.unsupported("native record tag/value")
        if tag in (0x8070, 0x8071):
            explicit_axes[tag - 0x8070] = value
        try:
            visitor.visit(position, record)
        except Caj2pdfError as error:
            raise at.locate(error) from None
        if cancellation.is_cancelled():
            raise at.cancelled()
        count += 1
        position += length
        if isinstance(record, _End):
            return count
    raise loc.at(end).malformed("native page end: missing end record")


def _implicit_style(variant: Variant, explicit_axes: list[int | None]) -> int | None:
    """The style an initial glyph run may take from verified axis pairs (native.rs:441-449)."""
    if variant is Variant.HN_B and explicit_axes[0] in (28, 43) and explicit_axes[1] in (28, 43):
        return 0
    if variant is Variant.C8:
        width, height = explicit_axes
        if width in (22, 34, 38, 40) and height is not None and width == height:
            return 0
    return None


__all__ = [
    "TRAILER_DEFECTS",
    "TRAILER_MARKER",
    "TRAILER_MARKER_NAME",
    "TRAILER_WINDOW",
    "ApplicationInfoTail",
    "TextFraming",
    "TextStructure",
    "Trailer",
    "application_info_tail",
    "application_info_trailer",
    "inspect_text",
    "page_row_bytes",
]
