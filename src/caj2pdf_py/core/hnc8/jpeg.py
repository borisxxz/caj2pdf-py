"""Strict, bounded marker traversal for one checked HN/C8 type-1/type-2 JPEG span.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/hnc8/jpeg.rs` (MIT licence).
This is a structural profile reader, not a JPEG entropy decoder or a PDF
color-management decision: it proves only the documented marker/profile
subset of one 8-bit baseline, single-scan JPEG and returns its checked
properties.  Entropy symbols and decoded pixels are not validated.

The Rust `Cursor` reads through a 4096-byte buffer in requests of at most
`Limits.io_chunk_bytes` bytes.  The port keeps that request pattern, so
every error is located at the same source byte and a caller's read counter
sees the same requests.  The entropy data is skipped with `bytes.find` over
the buffered window instead of byte by byte; the windows, the requests and
the error locations are those of the byte-wise loop of jpeg.rs, which the
differential test of `tests/unit/test_hnc8_jpeg.py` compares.  Errors carry
an `Hnc8Context` without a variant
but with the one-based page and image numbers, exactly as the `Location`
of jpeg.rs (which reuses the `Location` of `container.py`).

Rust integer widths: offsets and lengths are u64 and the marker count a
saturating u32; Python integers are unbounded, so the two u64 overflows
jpeg.rs checks explicitly are compared against `U64_MAX` here and the
marker count is clamped.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum, auto, unique

from ..error import U32_MAX, U64_MAX, Caj2pdfError, TruncatedError
from ..iosrc import NEVER_CANCEL, Cancellation, RangedSource, read_exact_at
from ..limits import Limits
from .container import IMAGE_RECORD_BYTES, ImageRecord, Location, Span

BUFFER_BYTES = 4096
"""Source bytes one buffer fill reads at most (jpeg.rs:11)."""


@unique
class JpegColor(Enum):
    """Color interpretation established by an explicit interchange marker (jpeg.rs:15-18).

    Three-component JPEG without such a marker is rejected as unsupported.
    """

    GRAY = auto()
    YCBCR = auto()


@dataclass(frozen=True)
class JpegInfo:
    """Checked properties of one supported 8-bit baseline, single-scan JPEG (jpeg.rs:23-33).

    Entropy symbols and decoded pixels have not been validated.
    """

    payload: Span
    """The checked payload span, exactly the descriptor's."""

    width: int
    height: int
    precision: int
    components: int
    color: JpegColor
    app0_jfif: bool
    restart_interval: int | None
    """The restart interval of a DRI marker, if one preceded the scan."""

    scans: int
    """Always 1: a second scan is unsupported."""


class _Cursor:
    """The buffered source cursor of jpeg.rs:35-148."""

    def __init__(
        self,
        source: RangedSource,
        limits: Limits,
        cancellation: Cancellation,
        location: Location,
        end: int,
        position: int,
    ) -> None:
        self._source = source
        self._limits = limits
        self._cancellation = cancellation
        self._location = location
        self.end = end
        """The exclusive end of the payload."""

        self.position = position
        """The source offset of the next unread byte."""

        self._buffer = bytearray(BUFFER_BYTES)
        self._buffered = 0
        self._used = 0

    def at(self, offset: int) -> Location:
        return self._location.at(offset)

    def fill(self, field: str) -> None:
        """Read one request into the buffer (jpeg.rs:52-76).

        At the end of the payload the error is a Truncated one expecting one
        byte.  A Truncated error of the read keeps the offset it carries,
        plus the bytes already read, and names `field` instead.
        """
        if self.position == self.end:
            raise self.at(self.position).truncated(field, 1, 0)
        count = min(self.end - self.position, BUFFER_BYTES, self._limits.io_chunk_bytes)
        offset = self.position
        try:
            data = read_exact_at(self._source, offset, count, self._limits, self._cancellation)
        except Caj2pdfError as error:
            if isinstance(error, TruncatedError):
                located = self.at(min(offset + error.available, U64_MAX)).truncated(
                    field, count, error.available
                )
            else:
                located = self.at(offset).locate(error)
            raise located from None
        self._buffer[:count] = data
        self._buffered = count
        self._used = 0

    def byte(self, field: str) -> int:
        """The next byte (jpeg.rs:78-86)."""
        if self._used == self._buffered:
            self.fill(field)
        value = self._buffer[self._used]
        self._used += 1
        self.position += 1
        return value

    def skip(self, length: int, field: str) -> None:
        """Advance over `length` buffered bytes (jpeg.rs:88-102).

        Every caller derives `length` from a checked segment end or calls
        `require_remaining` first.
        """
        target = self.position + length
        while self.position < target:
            if self._used == self._buffered:
                self.fill(field)
            count = min(target - self.position, self._buffered - self._used)
            self._used += count
            self.position += count

    def marker(self, field: str) -> tuple[int, int]:
        """The offset and code of the next marker, skipping fill bytes (jpeg.rs:104-121)."""
        offset = self.position
        if self.byte(field) != 0xFF:
            raise self.at(offset).malformed("expected JPEG marker prefix")
        while True:
            code = self.byte(field)
            if code != 0xFF:
                break
        if code == 0:
            raise self.at(offset).malformed("JPEG stuffed byte outside entropy data")
        return offset, code

    def segment_end(self, field: str) -> int:
        """The exclusive end of the segment whose length follows (jpeg.rs:123-139)."""
        offset = self.position
        high = self.byte(field)
        low = self.byte(field)
        length = high << 8 | low
        if length < 2:
            raise self.at(offset).malformed("JPEG segment length is below two")
        content = length - 2
        available = self.end - self.position
        if content > available:
            raise self.at(self.position).truncated(field, content, available)
        return self.position + content

    def require_remaining(self, end: int, count: int, field: str) -> None:
        """Check `count` bytes against the segment end (jpeg.rs:141-147)."""
        available = end - self.position
        if count > available:
            raise self.at(self.position).truncated(field, count, available)

    def entropy_prefix(self, field: str) -> int:
        """Advance over entropy bytes other than 0xFF and over the first 0xFF that
        follows, and return that 0xFF's offset: the `byte != 0xff` loop of
        `entropy_end` (jpeg.rs:473-476), a buffered window at a time.

        A window without 0xFF is consumed whole before the next `fill`, so
        the requests, the cancellation checks and the error locations are
        those of reading the window byte by byte.
        """
        while True:
            found = self._buffer.find(0xFF, self._used, self._buffered)
            if found >= 0:
                at = self.position + (found - self._used)
                self._used = found + 1
                self.position = at + 1
                return at
            self.position += self._buffered - self._used
            self._used = self._buffered
            self.fill(field)


@dataclass
class _Frame:
    """The SOF0 fields a scan needs (jpeg.rs:150-159)."""

    marker_offset: int
    width: int
    height: int
    precision: int
    components: int
    ids: list[int]
    quant_tables: list[int]


class _Parser:
    """The marker traversal of jpeg.rs:161-615."""

    def __init__(self, cursor: _Cursor) -> None:
        self.cursor = cursor
        self.markers = 0
        """Markers read so far; each takes at least two payload bytes."""

        self.frame: _Frame | None = None
        self.quant_mask = 0
        self.dc_mask = 0
        self.ac_mask = 0
        self.app0_jfif = False
        self.restart_interval: int | None = None

    def next_marker(self) -> tuple[int, int]:
        offset, code = self.cursor.marker("JPEG marker")
        self.markers = min(self.markers + 1, U32_MAX)
        return offset, code

    def app(self, marker: int, marker_offset: int) -> None:
        """An application segment (jpeg.rs:180-237)."""
        cursor = self.cursor
        end = cursor.segment_end("JPEG APP segment")
        if marker == 0xEE:
            raise cursor.at(marker_offset).unsupported("JPEG APP14 marker")
        remaining = end - cursor.position
        if marker == 0xE0 and remaining >= 5:
            name = bytes(cursor.byte("JPEG APP0 identifier") for _ in range(5))
            if name == b"JFIF\0":
                if self.app0_jfif:
                    raise cursor.at(marker_offset).malformed("JFIF APP0: duplicate JFIF marker")
                if self.markers != 2:
                    raise cursor.at(marker_offset).unsupported("JFIF APP0 placement")
                cursor.require_remaining(end, 9, "JFIF APP0 fields")
                fields_offset = cursor.position
                fields = bytes(cursor.byte("JFIF APP0 fields") for _ in range(9))
                if fields[0] != 1 or fields[1] > 2 or fields[2] > 2:
                    raise cursor.at(fields_offset).unsupported("JFIF version or density unit")
                if fields[3:5] == b"\0\0" or fields[5:7] == b"\0\0":
                    raise cursor.at(fields_offset + 3).malformed("JFIF density: zero density")
                thumbnail_bytes = fields[7] * fields[8] * 3
                if end - cursor.position != thumbnail_bytes:
                    raise cursor.at(cursor.position).malformed(
                        "JFIF thumbnail: length differs from dimensions"
                    )
                self.app0_jfif = True
        cursor.skip(end - cursor.position, "JPEG APP segment")

    def dqt(self) -> None:
        """Quantization tables (jpeg.rs:239-255)."""
        cursor = self.cursor
        end = cursor.segment_end("JPEG DQT")
        if cursor.position == end:
            raise cursor.at(end).malformed("JPEG DQT: empty segment")
        while cursor.position < end:
            at = cursor.position
            selector = cursor.byte("JPEG DQT selector")
            if selector >> 4 != 0 or selector & 15 > 3:
                raise cursor.at(at).unsupported("JPEG DQT selector")
            cursor.require_remaining(end, 64, "JPEG DQT values")
            cursor.skip(64, "JPEG DQT values")
            self.quant_mask |= 1 << (selector & 15)

    def dht(self) -> None:
        """Huffman tables (jpeg.rs:257-291)."""
        cursor = self.cursor
        end = cursor.segment_end("JPEG DHT")
        if cursor.position == end:
            raise cursor.at(end).malformed("JPEG DHT: empty segment")
        while cursor.position < end:
            at = cursor.position
            selector = cursor.byte("JPEG DHT selector")
            table_class = selector >> 4
            table = selector & 15
            if table_class > 1 or table > 3:
                raise cursor.at(at).unsupported("JPEG DHT selector")
            cursor.require_remaining(end, 16, "JPEG DHT counts")
            symbols = 0
            for _ in range(16):
                symbols += cursor.byte("JPEG DHT counts")
            if symbols > 256:
                raise cursor.at(at).malformed("JPEG DHT: more than 256 symbols")
            cursor.require_remaining(end, symbols, "JPEG DHT symbols")
            cursor.skip(symbols, "JPEG DHT symbols")
            if table_class == 0:
                self.dc_mask |= 1 << table
            else:
                self.ac_mask |= 1 << table

    def dri(self, marker_offset: int) -> None:
        """The restart interval (jpeg.rs:293-305)."""
        cursor = self.cursor
        end = cursor.segment_end("JPEG DRI")
        if end - cursor.position != 2:
            raise cursor.at(marker_offset).malformed("JPEG DRI: expected two-byte restart interval")
        high = cursor.byte("JPEG DRI")
        low = cursor.byte("JPEG DRI")
        self.restart_interval = high << 8 | low

    def sof0(self, marker_offset: int) -> None:
        """The baseline frame header (jpeg.rs:307-406)."""
        cursor = self.cursor
        if self.frame is not None:
            raise cursor.at(marker_offset).malformed("JPEG frame: duplicate frame header")
        end = cursor.segment_end("JPEG SOF0")
        cursor.require_remaining(end, 6, "JPEG SOF0 fields")
        precision_offset = cursor.position
        precision = cursor.byte("JPEG precision")
        height = cursor.byte("JPEG height") << 8 | cursor.byte("JPEG height")
        width = cursor.byte("JPEG width") << 8 | cursor.byte("JPEG width")
        components_offset = cursor.position
        components = cursor.byte("JPEG components")
        if end - cursor.position != components * 3:
            raise cursor.at(components_offset).malformed(
                "JPEG SOF0: component field count differs from segment length"
            )
        if precision != 8:
            raise cursor.at(precision_offset).unsupported("JPEG precision")
        if height == 0:
            raise cursor.at(precision_offset + 1).unsupported("JPEG DNL height")
        if width == 0:
            raise cursor.at(precision_offset + 3).malformed("JPEG width: zero width")
        if components != 1 and components != 3:
            raise cursor.at(components_offset).unsupported("JPEG components")
        ids = [0, 0, 0]
        quant_tables = [0, 0, 0]
        blocks = 0
        for index in range(components):
            at = cursor.position
            component_id = cursor.byte("JPEG component ID")
            sampling = cursor.byte("JPEG sampling")
            quant = cursor.byte("JPEG quantization selector")
            if component_id in ids[:index]:
                raise cursor.at(at).malformed("JPEG component ID: duplicate component ID")
            horizontal = sampling >> 4
            vertical = sampling & 15
            if not 1 <= horizontal <= 4 or not 1 <= vertical <= 4:
                raise cursor.at(at + 1).malformed("JPEG sampling: factor outside 1..=4")
            if quant > 3:
                raise cursor.at(at + 2).unsupported("JPEG quantization selector")
            ids[index] = component_id
            quant_tables[index] = quant
            blocks += horizontal * vertical
        if components > 1 and blocks > 10:
            raise cursor.at(marker_offset).malformed("JPEG sampling: too many MCU blocks")
        self.frame = _Frame(marker_offset, width, height, precision, components, ids, quant_tables)

    def sos(self, marker_offset: int) -> None:
        """The scan header (jpeg.rs:408-467)."""
        cursor = self.cursor
        frame = self.frame
        if frame is None:
            raise cursor.at(marker_offset).malformed("JPEG SOS: scan precedes frame")
        end = cursor.segment_end("JPEG SOS")
        cursor.require_remaining(end, 1, "JPEG SOS components")
        components_offset = cursor.position
        components = cursor.byte("JPEG SOS components")
        if end - cursor.position != components * 2 + 3:
            raise cursor.at(components_offset).malformed(
                "JPEG SOS: scan field count differs from segment length"
            )
        if components != frame.components:
            raise cursor.at(components_offset).unsupported("JPEG scan components")
        for index in range(components):
            at = cursor.position
            component_id = cursor.byte("JPEG SOS component ID")
            selectors = cursor.byte("JPEG Huffman selectors")
            if component_id != frame.ids[index]:
                raise cursor.at(at).malformed(
                    "JPEG SOS component ID: component order differs from frame"
                )
            dc = selectors >> 4
            ac = selectors & 15
            if dc > 1 or ac > 1:
                raise cursor.at(at + 1).unsupported("JPEG Huffman selectors")
            if (
                self.quant_mask & (1 << frame.quant_tables[index]) == 0
                or self.dc_mask & (1 << dc) == 0
                or self.ac_mask & (1 << ac) == 0
            ):
                raise cursor.at(at).malformed("JPEG tables: scan references an undefined table")
        spectral_offset = cursor.position
        start = cursor.byte("JPEG spectral start")
        end_spectral = cursor.byte("JPEG spectral end")
        approximation = cursor.byte("JPEG approximation")
        if (start, end_spectral, approximation) != (0, 63, 0):
            raise cursor.at(spectral_offset).unsupported("JPEG scan parameters")

    def entropy_end(self) -> tuple[int, int]:
        """Scan the entropy data up to the marker that ends it (jpeg.rs:469-513).

        The entropy bytes are skipped a buffered window at a time
        (`_Cursor.entropy_prefix`); the marker's code bytes are then read one
        by one, exactly as the Rust loop does.
        """
        cursor = self.cursor
        expected_restart = 0
        while True:
            at = cursor.entropy_prefix("JPEG entropy data")
            fill = False
            while True:
                code = cursor.byte("JPEG entropy marker")
                if code != 0xFF:
                    break
                fill = True
            if code == 0:
                if fill:
                    raise cursor.at(at).malformed(
                        "JPEG entropy marker: fill byte before stuffed zero"
                    )
                continue
            self.markers = min(self.markers + 1, U32_MAX)
            if 0xD0 <= code <= 0xD7:
                if not self.restart_interval:
                    raise cursor.at(at).malformed("JPEG restart: restart without active DRI")
                if code != 0xD0 + expected_restart:
                    raise cursor.at(at).malformed("JPEG restart: restart sequence mismatch")
                expected_restart = (expected_restart + 1) & 7
                continue
            return at, code

    def run(self, payload: Span) -> JpegInfo:
        """Traverse the markers of the payload (jpeg.rs:515-614)."""
        cursor = self.cursor
        soi_offset, soi = self.next_marker()
        if soi != 0xD8:
            raise cursor.at(soi_offset).malformed("JPEG SOI: expected start-of-image marker")
        while True:
            offset, marker = self.next_marker()
            if 0xE0 <= marker <= 0xEF:
                self.app(marker, offset)
            elif marker == 0xFE:
                end = cursor.segment_end("JPEG COM")
                cursor.skip(end - cursor.position, "JPEG COM")
            elif marker == 0xDB:
                self.dqt()
            elif marker == 0xC4:
                self.dht()
            elif marker == 0xDD:
                self.dri(offset)
            elif marker == 0xC0:
                self.sof0(offset)
            elif marker == 0xDA:
                self.sos(offset)
                next_offset, next = self.entropy_end()
                if next == 0xD9:
                    if cursor.position != cursor.end:
                        raise cursor.at(cursor.position).malformed(
                            "JPEG trailing bytes: bytes follow EOI"
                        )
                    frame = self.frame
                    assert frame is not None, "SOS required frame"
                    if frame.components == 1:
                        color = JpegColor.GRAY
                    elif frame.ids[:3] == [1, 2, 3] and self.app0_jfif:
                        color = JpegColor.YCBCR
                    else:
                        raise cursor.at(frame.marker_offset).unsupported("JPEG color transform")
                    return JpegInfo(
                        payload,
                        frame.width,
                        frame.height,
                        frame.precision,
                        frame.components,
                        color,
                        self.app0_jfif,
                        self.restart_interval,
                        1,
                    )
                if next == 0xDC:
                    raise cursor.at(next_offset).unsupported("JPEG DNL marker")
                if (
                    next == 0xDA
                    or next == 0xC4
                    or next == 0xDB
                    or next == 0xDD
                    or next == 0xFE
                    or 0xE0 <= next <= 0xEF
                ):
                    raise cursor.at(next_offset).unsupported("JPEG multiple scans")
                raise cursor.at(next_offset).malformed(
                    "JPEG entropy marker: unexpected marker after scan"
                )
            elif marker == 0xD9:
                raise cursor.at(offset).malformed("JPEG EOI: end-of-image precedes scan")
            elif marker == 0xDC:
                raise cursor.at(offset).unsupported("JPEG DNL marker")
            elif (
                marker in (0xCC, 0xDE, 0xDF)
                or 0xC1 <= marker <= 0xC3
                or 0xC5 <= marker <= 0xC7
                or 0xC9 <= marker <= 0xCB
                or 0xCD <= marker <= 0xCF
            ):
                raise cursor.at(offset).unsupported("JPEG frame or arithmetic marker")
            elif 0xD0 <= marker <= 0xD8:
                raise cursor.at(offset).malformed(
                    "JPEG marker order: standalone marker outside scan"
                )
            else:
                raise cursor.at(offset).unsupported("JPEG marker")


def read_type2_jpeg_info(
    source: RangedSource,
    record: ImageRecord,
    limits: Limits,
    cancellation: Cancellation = NEVER_CANCEL,
) -> JpegInfo:
    """Traverse one checked type-1 or type-2 JPEG descriptor without copying its JPEG
    (jpeg.rs:621-705).

    A successful result proves only the documented marker/profile subset;
    entropy code validity and PDF pixel parity require later checks.  The
    payload is bounded by `Limits.max_allocation_bytes`.  The descriptor
    fields are rechecked in the Rust order: identity, type, descriptor end,
    payload position and length, the source size, then the payload bound.
    """
    size = source.size()
    location = Location(None, record.payload.offset, record.page_number, record.image_number)
    if cancellation.is_cancelled():
        raise location.cancelled()
    if limits.io_chunk_bytes == 0:
        # The Rust reference never validates `Limits` here and would request
        # zero bytes forever; `Limits::validate` refuses the configuration.
        raise location.malformed("I/O chunk size must be nonzero")
    if record.page_number == 0 or record.image_number == 0:
        raise location.at(record.descriptor_offset).malformed(
            "image identity: page and image numbers must be positive"
        )
    if record.record_type not in (1, 2):
        raise location.at(record.descriptor_offset).unsupported("image type")
    descriptor_end = record.descriptor_offset + IMAGE_RECORD_BYTES
    if descriptor_end > U64_MAX:
        raise location.at(record.descriptor_offset).malformed(
            "image descriptor: offset overflows u64"
        )
    if record.payload.offset < descriptor_end:
        raise location.at(record.descriptor_offset + 4).malformed(
            "image payload: payload overlaps descriptor"
        )
    if record.payload.length == 0:
        raise location.at(record.descriptor_offset + 8).malformed(
            "image payload: zero-length payload"
        )
    try:
        end = record.payload.checked_end()
    except OverflowError:
        raise location.at(record.payload.offset).malformed(
            "image payload: end overflows u64"
        ) from None
    if size > limits.max_input_bytes:
        raise location.limit("source bytes", limits.max_input_bytes, size)
    if end > size:
        raise location.truncated(
            "image payload", record.payload.length, max(0, size - record.payload.offset)
        )
    if record.payload.length > limits.max_allocation_bytes:
        raise location.at(record.descriptor_offset + 8).limit(
            "JPEG payload bytes", limits.max_allocation_bytes, record.payload.length
        )
    cursor = _Cursor(source, limits, cancellation, location, end, record.payload.offset)
    return _Parser(cursor).run(record.payload)


__all__ = ["BUFFER_BYTES", "JpegColor", "JpegInfo", "read_type2_jpeg_info"]
