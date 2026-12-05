"""HN/C8 compressed and uncompressed page-text coordinate readers.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/hnc8/text.rs`,
`crates/caj2pdf-core/src/hnc8/text/raw.rs`, and
`crates/caj2pdf-core/src/hnc8/text/records.rs` (MIT licence).
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from ..error import U32_MAX, U64_MAX, Caj2pdfError, TruncatedError
from ..iosrc import Cancellation, RangedSource, read_exact_at
from ..limits import Limits
from .container import (
    OUTLINE_RECORD_BYTES,
    PAGE_ROW_BYTES,
    Header,
    Location,
    PageRecord,
    Span,
    Variant,
)
from .inflate import TEXT_DECODER_RESERVATION_BYTES, ExactInflate, InflateFault

TEXT_HEADER_BYTES = 24
"""Bytes of the paired-8003 legacy compressed header (`text.rs:14`)."""

TEXT_CHUNK_BYTES = 64 * 1024
"""Largest source request or decoder output step of the text reader (`text.rs:15`)."""

DIRECT_HEADER_BYTES = 16
"""Bytes of the direct `COMPRESSTEXT` header (`text.rs:354-360`)."""

COORDINATE_BYTES = 8
"""`size_of::<RawTextCoordinate>()`: four u16 words."""

I32_MAX = 2**31 - 1

_INFLATE_REASONS = {
    "invalid": "text zlib frame: invalid stream, dictionary or checksum",
    "excess": "decoded text length: output exceeds declared length",
    "end_mismatch": "text zlib frame: end differs from declared compressed/decoded span",
    "stalled": "text zlib frame: truncated stream or decoder made no progress",
}


@dataclass
class RawTextCoordinate:
    """Position and display extent words of an image record (`text.rs:31-38`)."""

    x: int = 0
    y: int = 0
    width: int = 0
    height: int = 0


@dataclass(frozen=True)
class TextCoordinates:
    """Validated framing, image coordinates and buffer metrics (`text.rs:43-60`)."""

    text: Span
    page_size: tuple[int, int] | None
    zlib_frame: Span | None
    decoded_length: int
    record_count: int
    coordinates: list[RawTextCoordinate]
    max_source_request_bytes: int = 0
    max_decoder_output_chunk_bytes: int = 0
    owned_buffer_bytes: int = 0


@dataclass(frozen=True)
class FramedPageText:
    """`PageText::Framed` (`text.rs:64`)."""

    text: TextCoordinates


@dataclass(frozen=True)
class UnframedPageText:
    """`PageText::Unframed` (`text.rs:68`)."""

    error: Caj2pdfError


PageText = FramedPageText | UnframedPageText


def _word(data: bytes | bytearray, at: int) -> int:
    return int.from_bytes(data[at : at + 2], "little")


def _text_location(header: Header, page: PageRecord) -> Location:
    return Location(header.variant, page.text.offset, page.page_number, None)


def read_coordinates(
    source: RangedSource,
    header: Header,
    page: PageRecord,
    limits: Limits,
    cancellation: Cancellation,
) -> TextCoordinates:
    """Validate and return image coordinates for `page` (`text.rs:86-97`)."""
    outcome = read_page_text(source, header, page, limits, cancellation)
    if isinstance(outcome, UnframedPageText):
        raise outcome.error
    return outcome.text


def read_page_text(
    source: RangedSource,
    header: Header,
    page: PageRecord,
    limits: Limits,
    cancellation: Cancellation,
) -> PageText:
    """Validate compressed HN-A/C8 text layout or uncompressed records (`text.rs:104-182`)."""
    if header.variant is Variant.HN_B:
        raise _text_location(header, page).unsupported("text framing variant")
    loc = _text_location(header, page)
    _validate_metadata(header, page, source.size(), limits, loc)
    if page.text.length < TEXT_HEADER_BYTES:
        return UnframedPageText(
            loc.truncated("page text header", TEXT_HEADER_BYTES, page.text.length)
        )
    max_req = [0]
    prefix = bytearray(4)
    _read_chunks(source, page.text.offset, prefix, 4, limits, cancellation, loc, max_req)
    tag = _word(prefix, 0)

    prefixed_raw = False
    page_size: tuple[int, int] | None = None
    if header.variant is Variant.HN_A and tag == 0x8003:
        following = bytearray(16)
        _read_chunks(
            source, page.text.offset + 4, following, 16, limits, cancellation, loc, max_req
        )
        if following[0:2] == b"\x03\x80":
            page_size = (_word(prefix, 2), _word(following, 2))
        prefixed_raw = following[0:2] == b"\x03\x80" and _word(following, 4) in (0x800A, 0x801C)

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
        text = _read_raw(source, page, limits, cancellation, loc, records, max_req)
    else:
        outcome = _read_compressed_text(
            source, header, page, limits, cancellation, max_req
        )
        if isinstance(outcome, UnframedPageText):
            return outcome
        text = outcome.text
    return FramedPageText(replace(text, page_size=page_size))


def _checked_end(span: Span, size: int, loc: Location, field: str, overflow: str) -> int:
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
        records = header.page_index.offset - 0x15C
        index_start_valid = (
            records >= 0
            and records % OUTLINE_RECORD_BYTES == 0
            and records // OUTLINE_RECORD_BYTES <= I32_MAX
        )
    if not index_start_valid:
        raise loc.malformed("page index: start differs from observed variant layout")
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
    max_req: list[int],
) -> None:
    current = offset
    done = 0
    chunk_bytes = min(limits.io_chunk_bytes, TEXT_CHUNK_BYTES)
    while done < length:
        count = min(length - done, chunk_bytes)
        if count > max_req[0]:
            max_req[0] = count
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
        current += count


def _check_allocation(count: int, item_bytes: int, limits: Limits, loc: Location) -> None:
    bytes_ = count * item_bytes
    if bytes_ > limits.max_allocation_bytes:
        raise loc.limit("text allocation bytes", limits.max_allocation_bytes, bytes_)


def _inflate_error(loc: Location, inflate: ExactInflate, fault: InflateFault) -> Caj2pdfError:
    return loc.at(inflate.offset + fault.relative).malformed(_INFLATE_REASONS[fault.kind])


def _read_compressed_text(
    source: RangedSource,
    header: Header,
    page: PageRecord,
    limits: Limits,
    cancellation: Cancellation,
    max_req: list[int],
) -> PageText:
    loc = _text_location(header, page)
    fixed = bytearray(TEXT_HEADER_BYTES)
    _read_chunks(
        source, page.text.offset, fixed, TEXT_HEADER_BYTES, limits, cancellation, loc, max_req
    )
    if fixed[0:12] == b"COMPRESSTEXT":
        header_bytes = DIRECT_HEADER_BYTES
    elif (
        fixed[0:2] == b"\x03\x80"
        and fixed[4:6] == b"\x03\x80"
        and fixed[8:20] == b"COMPRESSTEXT"
    ):
        header_bytes = TEXT_HEADER_BYTES
    else:
        return UnframedPageText(
            loc.malformed("page text prefix: unsupported compressed text header")
        )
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
                max_req,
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
    coordinates = [RawTextCoordinate() for _ in range(page.image_count)]
    owned_bytes = input_count + output_count + page.image_count * COORDINATE_BYTES

    if header_bytes == DIRECT_HEADER_BYTES:
        records = _Records.tagged(False)
    else:
        records = (
            _Records.fixed(8 + glyph_bytes, max(0, decoded_bytes - tail_bytes), record_count)
            .decode_markers(header.variant is Variant.HN_A)
            .image_regions(image_regions)
        )
    frame_loc = loc.at(zlib_frame.offset)
    inflate = ExactInflate(zlib_frame.offset, zlib_frame.length, decoded_bytes)
    max_out_chunk = 0
    while True:
        if cancellation.is_cancelled():
            raise loc.at(inflate.position()).cancelled()
        read = inflate.next_read(input_count)
        if read is not None:
            at, length = read
            _read_chunks(
                source, at, input_buffer, length, limits, cancellation, loc, max_req
            )
        writable = inflate.writable(output_count)
        try:
            step = inflate.step(input_buffer, output_buffer, writable)
        except InflateFault as fault:
            raise _inflate_error(loc, inflate, fault) from None
        if cancellation.is_cancelled():
            raise loc.at(inflate.position()).cancelled()
        try:
            inflate.check_length(step)
            if step.produced > max_out_chunk:
                max_out_chunk = step.produced
            records.consume(
                step.before_out, output_buffer[: step.produced], coordinates, frame_loc
            )
            finished = inflate.finished(step)
        except InflateFault as fault:
            raise _inflate_error(loc, inflate, fault) from None
        if finished:
            break
    record_count = records.finish(coordinates, frame_loc)
    return FramedPageText(
        TextCoordinates(
            text=page.text,
            page_size=None,
            zlib_frame=zlib_frame,
            decoded_length=decoded_length,
            record_count=record_count,
            coordinates=coordinates,
            max_source_request_bytes=max_req[0],
            max_decoder_output_chunk_bytes=max_out_chunk,
            owned_buffer_bytes=owned_bytes,
        )
    )


def _read_raw(
    source: RangedSource,
    page: PageRecord,
    limits: Limits,
    cancellation: Cancellation,
    loc: Location,
    records: _Records,
    max_req: list[int],
) -> TextCoordinates:
    bytes_ = page.text.length
    if bytes_ > limits.max_output_bytes:
        raise loc.limit("raw text bytes", limits.max_output_bytes, bytes_)
    chunk = min(limits.io_chunk_bytes, TEXT_CHUNK_BYTES, bytes_)
    _check_allocation(chunk, 1, limits, loc)
    _check_allocation(page.image_count, COORDINATE_BYTES, limits, loc)
    buffer = bytearray(chunk)
    coordinates = [RawTextCoordinate() for _ in range(page.image_count)]
    owned_bytes = chunk + page.image_count * COORDINATE_BYTES
    offset = 0
    while offset < bytes_:
        length = min(bytes_ - offset, chunk)
        _read_chunks(
            source, page.text.offset + offset, buffer, length, limits, cancellation, loc, max_req
        )
        records.consume(page.text.offset + offset, buffer[:length], coordinates, loc)
        offset += length
    record_count = records.finish(coordinates, loc)
    return TextCoordinates(
        text=page.text,
        page_size=None,
        zlib_frame=None,
        decoded_length=bytes_,
        record_count=record_count,
        coordinates=coordinates,
        max_source_request_bytes=max_req[0],
        max_decoder_output_chunk_bytes=0,
        owned_buffer_bytes=owned_bytes,
    )


class _Stage:
    START = "start"
    X = "x"
    Y = "y"
    GLYPHS = "glyphs"
    IMAGES = "images"
    END = "end"


@dataclass(frozen=True)
class _ImageRegions:
    count: int
    page_size: tuple[int, int]
    ordinal: int

    def check_byte(self, at: int, glyph_end: int, byte: int, loc: Location) -> None:
        expected: int | None
        if at < 8:
            expected = (0x1C, 0x80, 0, 0, 0xCE, 0x80, 0, 0)[at]
        elif at < glyph_end:
            expected = None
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
                if within == 12 and byte <= 1:
                    expected = None
                else:
                    expected = placement[within]
            elif within in (0, 1):
                expected = (0x0A, 0x80)[within]
            elif 4 <= within <= 11:
                expected = None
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


def _decode_image_markers(marker: bytes | bytearray, coordinate: RawTextCoordinate) -> None:
    if (
        marker == b"\x0a\x80\x00\xd3"
        and coordinate.x & 0xC000 == 0xC000
        and coordinate.width & 0xC000 == 0xC000
    ):
        coordinate.x &= 0x3FFF
        coordinate.width &= 0x3FFF


class _Records:
    """Streaming parser for ordered, tagged and fixed page-text record layouts."""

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
        return cls(_Ordered(), U32_MAX)

    @classmethod
    def tagged(cls, page_prefix: bool) -> _Records:
        return cls(_Tagged(page_prefix), U32_MAX)

    @classmethod
    def fixed(cls, glyph_end: int, tail_start: int, record_count: int) -> _Records:
        records = cls(_Fixed(glyph_end, tail_start), record_count)
        records.count = record_count
        return records

    def decode_markers(self, decode: bool) -> _Records:
        self._decode_markers = decode
        return self

    def image_regions(self, regions: _ImageRegions | None) -> _Records:
        self._image_regions = regions
        return self

    def consume(
        self,
        offset: int,
        data: bytes | bytearray,
        coordinates: list[RawTextCoordinate],
        loc: Location,
    ) -> None:
        self.end = offset + len(data)
        if isinstance(self.grammar, _Fixed):
            self._consume_fixed(
                offset, data, coordinates, loc, self.grammar.glyph_end, self.grammar.tail_start
            )
            return
        for index, byte in enumerate(data):
            if self.ended:
                break
            if self.filled == 0:
                self.start = offset + index
            self.bytes[self.filled] = byte
            self.filled += 1
            if self.filled != self.needed:
                continue
            at = loc.at(self.start) if isinstance(self.grammar, _Ordered) else loc
            if self.needed == 28:
                coordinate = RawTextCoordinate(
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
        coordinates: list[RawTextCoordinate],
        loc: Location,
        glyph_end: int,
        tail_start: int,
    ) -> None:
        for index, byte in enumerate(data):
            at = offset + index
            if self._image_regions is not None:
                self._image_regions.check_byte(at, glyph_end, byte, loc)
                if at >= glyph_end + 28:
                    continue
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
                    field_name = words[(within - 4) // 2]
                    value = getattr(coordinate, field_name) | (byte << ((within % 2) * 8))
                    setattr(coordinate, field_name, value)
                    if within == 11 and self._decode_markers:
                        _decode_image_markers(self.bytes[0:4], coordinate)

    def finish(self, coordinates: list[RawTextCoordinate], loc: Location) -> int:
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


__all__ = [
    "COORDINATE_BYTES",
    "DIRECT_HEADER_BYTES",
    "TEXT_CHUNK_BYTES",
    "TEXT_HEADER_BYTES",
    "FramedPageText",
    "PageText",
    "RawTextCoordinate",
    "TextCoordinates",
    "UnframedPageText",
    "read_coordinates",
    "read_page_text",
]
