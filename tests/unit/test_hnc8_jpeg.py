"""Type-2 JPEG metadata reader: marker traversal, profile checks and located errors.

Ported from caj2pdf-rust `crates/caj2pdf-core/tests/hnc8_type2_jpeg.rs` (MIT
licence).  Every test states its input bytes and the expected fields, error
kind, reason, offset, page and image.  The `Source` double reproduces the
Rust one: a cap on bytes per read, a position from which it returns nothing,
an over-reporting mode, and counters for reads and the largest request.
`Flag` is the Rust cancellation flag: cancelled from query number
`cancel_at_query` onwards, counting from one.  `field_of`, `kind_name` and
`page_image` are the helpers of `src/test_support/errors.rs`.

The last two groups come from the review of stage 1.  The first pins, from
jpeg.rs, behaviours the Rust tests leave unpinned: the located truncation
of a segment that overruns its payload, the request size a failed fill
reports, the NUL of the JFIF identifier, the two-byte DRI, two components,
the MCU block limit of ten, Huffman selectors, a standalone SOI, the
arithmetic markers' reason, the entry truncation, the allocation bound and
the saturating marker count.  The second proves the `bytes.find` entropy
scan equal to the byte-wise loop of jpeg.rs: on random data through
`entropy_end` and through the whole traversal, and on the catalogued JPEG
payloads (read from the local sample files, as bytes only).
"""

from __future__ import annotations

import importlib.util
import pathlib
import random
import sys
from dataclasses import replace
from types import ModuleType

import pytest

from caj2pdf_py.core.error import (
    U32_MAX,
    Caj2pdfError,
    ErrorKind,
    Hnc8Context,
    LimitExceededError,
    TruncatedError,
)
from caj2pdf_py.core.hnc8 import (
    Hnc8Reader,
    ImageRecord,
    JpegInfo,
    Location,
    Span,
    Variant,
    read_type2_jpeg_info,
)
from caj2pdf_py.core.hnc8.jpeg import BUFFER_BYTES, JpegColor, _Cursor, _Parser
from caj2pdf_py.core.limits import Limits

U64_MAX = 2**64 - 1
FIND_ENTROPY_END = _Parser.entropy_end
"""The production entropy scan, kept for the differential tests below."""


class Source:
    """The Rust test `Source`: a byte vector with optional short reads and faults."""

    def __init__(self, data: bytes) -> None:
        self.bytes = bytearray(data)
        self.declared_size = len(self.bytes)
        self.max_read = U64_MAX
        self.zero_at: int | None = None
        self.overreport = False
        self.max_request = 0
        self.reads = 0

    def size(self) -> int:
        return self.declared_size

    def read_at(self, offset: int, length: int) -> bytes:
        self.reads += 1
        self.max_request = max(self.max_request, length)
        if self.overreport:
            return bytes(length + 1)
        if self.zero_at is not None and offset >= self.zero_at:
            return b""
        count = min(max(len(self.bytes) - offset, 0), length, self.max_read)
        if self.zero_at is not None:
            count = min(count, max(self.zero_at - offset, 0))
        return bytes(self.bytes[offset : offset + count])


class Flag:
    """Cancelled from query number `cancel_at_query` onwards, counting queries from one."""

    def __init__(self, cancel_at_query: int) -> None:
        self.queries = 0
        self.cancel_at_query = cancel_at_query

    def is_cancelled(self) -> bool:
        self.queries += 1
        return self.queries >= self.cancel_at_query


NEVER = Flag(U64_MAX)


def segment(marker: int, body: bytes) -> bytes:
    """`FF marker`, a big-endian length of `len(body) + 2`, then `body`."""
    return bytes([0xFF, marker]) + (len(body) + 2).to_bytes(2, "big") + body


def base_jpeg(components: int) -> bytes:
    """A synthetic JFIF baseline JPEG of `components` components, 9 by 7 pixels."""
    data = bytearray(b"\xff\xd8")
    data += segment(0xE0, b"JFIF\0\x01\x01\x00\x00\x01\x00\x01\x00\x00")
    data += segment(0xFE, b"original synthetic JPEG profile")
    data += segment(0xDB, bytes([0]) + bytes([1]) * 64)
    frame = bytearray([8, 0, 7, 0, 9, components])
    for component_id in range(1, components + 1):
        frame += bytes([component_id, 0x21 if component_id == 1 else 0x11, 0])
    data += segment(0xC0, bytes(frame))
    huffman = bytearray()
    for selector in (0x00, 0x10):
        huffman.append(selector)
        huffman.append(1)
        huffman += bytes(15)
        huffman.append(0)
    data += segment(0xC4, bytes(huffman))
    scan = bytearray([components])
    for component_id in range(1, components + 1):
        scan += bytes([component_id, 0])
    scan += bytes([0, 63, 0])
    data += segment(0xDA, bytes(scan))
    data += b"\x51\xff\x00\x2b\xff\xd9"
    return bytes(data)


def marker_offset(data: bytes | bytearray, marker: int) -> int:
    """The offset of the first `FF marker` pair."""
    for index in range(len(data) - 1):
        if data[index] == 0xFF and data[index + 1] == marker:
            return index
    raise AssertionError(f"marker {marker:#x} not found")


def record_for(payload: bytes) -> tuple[Source, ImageRecord]:
    """A source of 32 zero bytes then `payload`, and its type-2 descriptor."""
    source = Source(bytes(32) + payload)
    record = ImageRecord(1, 1, 0, 2, Span(32, len(payload)))
    return source, record


def parse_with(source: Source, record: ImageRecord, limits: Limits, cancel: Flag) -> object:
    return read_type2_jpeg_info(source, record, limits, cancel)


def parse(payload: bytes) -> object:
    source, record = record_for(payload)
    return parse_with(source, record, Limits(), NEVER)


def format_source(variant: Variant, first: bytes, last: bytes) -> Source:
    """A 640-byte container of one page with two type-2 images `first` and `last`."""
    index, count_offset = {
        Variant.C8: (0x50, 8),
        Variant.HN_A: (0x15C, 0x90),
        Variant.HN_B: (0xD8, 0x90),
    }[variant]
    data = bytearray(640)
    if variant is Variant.C8:
        data[0:4] = b"\xc8\0\0\0"
    elif variant is Variant.HN_A:
        data[0:8] = b"HN\0\0\x90\x01\0\0"
    else:
        data[0:8] = b"HN\0\0\xc8\0\0\0"
        data[0x88:0x8C] = (0xC8).to_bytes(4, "little")
    data[count_offset : count_offset + 4] = (1).to_bytes(4, "little", signed=True)
    data[index : index + 4] = (620).to_bytes(4, "little", signed=True)
    data[index + 4 : index + 8] = (0).to_bytes(4, "little", signed=True)
    data[index + 8 : index + 10] = (2).to_bytes(2, "little", signed=True)
    data[620:624] = (2).to_bytes(4, "little", signed=True)
    data[624:628] = (640).to_bytes(4, "little", signed=True)
    data[628:632] = len(first).to_bytes(4, "little", signed=True)
    data += first
    second_descriptor = len(data)
    data += (2).to_bytes(4, "little", signed=True)
    data += (second_descriptor + 12).to_bytes(4, "little", signed=True)
    data += len(last).to_bytes(4, "little", signed=True)
    data += last
    return Source(bytes(data))


def field_of(error: Caj2pdfError) -> str:
    """The field an error names: a limit's resource, or the reason up to its first \": "`."""
    if isinstance(error, LimitExceededError):
        return error.resource
    return error.reason.split(": ", 1)[0]


def kind_name(error: Caj2pdfError) -> str:
    return error.kind.value


def page_image(error: Caj2pdfError) -> tuple[int | None, int | None]:
    context = error.context
    if isinstance(context, Hnc8Context):
        return context.page, context.image
    return None, None


def app_boundary(jpeg: bytes) -> int:
    return marker_offset(jpeg, 0xE0) + 7


@pytest.mark.parametrize("variant", [Variant.HN_A, Variant.HN_B, Variant.C8])
def test_checked_first_and_last_images_in_each_container_profile_are_bounded(
    variant: Variant,
) -> None:
    """Two images read with one byte per source read and 7-byte I/O chunks.

    Input: `format_source(variant, base_jpeg(1), base_jpeg(3))` with
    `max_read = 1` and `Limits(io_chunk_bytes=7)`; the images are read in
    descriptor order after `next_page`.  Expected: the first is 9x7, one
    component, Gray, JFIF, one scan and keeps its payload span; the second
    has three components and is Ycbcr; no third image exists; no request
    exceeds 7 bytes and the one-byte reads outnumber the payload bytes.
    """
    gray = base_jpeg(1)
    color = base_jpeg(3)
    source = format_source(variant, gray, color)
    source.max_read = 1
    limits = Limits(io_chunk_bytes=7)
    reader = Hnc8Reader.open(source, limits, NEVER)
    assert reader.header.variant is variant
    page = reader.next_page()
    assert page is not None and page.image_count == 2
    first = reader.next_image()
    assert first is not None
    first_info = read_type2_jpeg_info(reader.source, first, limits, NEVER)
    assert (first_info.width, first_info.height) == (9, 7)
    assert (first_info.components, first_info.color) == (1, JpegColor.GRAY)
    assert first_info.app0_jfif
    assert first_info.scans == 1
    assert first_info.payload == first.payload
    last = reader.next_image()
    assert last is not None
    last_info = read_type2_jpeg_info(reader.source, last, limits, NEVER)
    assert (last_info.components, last_info.color) == (3, JpegColor.YCBCR)
    assert reader.next_image() is None
    assert source.max_request <= 7
    assert source.reads > len(gray) + len(color)


def test_restart_markers_are_recognized_and_app14_is_unsupported() -> None:
    """Input: `base_jpeg(3)` with a DRI of 1 before SOS and `FF D0 44 FF D1` before EOI;
    then also an APP14 segment at offset 20.  Expected: Ycbcr, restart interval 1,
    JFIF; then UnsupportedFormat `JPEG APP14 marker`.
    """
    data = bytearray(base_jpeg(3))
    sos = marker_offset(data, 0xDA)
    data[sos:sos] = segment(0xDD, b"\0\x01")
    eoi = marker_offset(data, 0xD9)
    data[eoi:eoi] = b"\xff\xd0\x44\xff\xd1"
    info = parse(bytes(data))
    assert isinstance(info, object)
    assert info.color is JpegColor.YCBCR
    assert info.restart_interval == 1
    assert info.app0_jfif
    data[20:20] = segment(0xEE, b"test")
    with pytest.raises(Caj2pdfError) as raised:
        parse(bytes(data))
    assert raised.value.kind.value == "unsupported"
    assert raised.value.reason == "JPEG APP14 marker"


def test_malformed_and_unsupported_markers_have_absolute_offsets() -> None:
    """Fourteen damaged copies of `base_jpeg(3)`, placed at source offset 32.

    Each case is (damaged bytes, expected offset relative to the payload,
    expected kind): SOI byte replaced by EOI (0, malformed); a non-marker
    second byte (2, malformed); a stuffed byte after SOI (2, malformed);
    SOF0 length 1 (sof+2, malformed); SOF0 marker replaced by C2, C9, DC and
    01 (sof, unsupported); a standalone RST before SOF0 (sof, malformed);
    EOI before SOS (sos, malformed); `FF DA 00 02` before SOS (sos+4,
    truncated); SOS before EOI (eoi, unsupported); one trailing zero byte
    (length, malformed); the last byte removed (new length, truncated).
    """
    original = base_jpeg(3)
    cases: list[tuple[bytes, int, str]] = []

    bad = bytearray(original)
    bad[1] = 0xD9
    cases.append((bytes(bad), 0, "malformed"))
    bad = bytearray(original)
    bad[2] = 0x11
    cases.append((bytes(bad), 2, "malformed"))
    bad = bytearray(original)
    bad[3] = 0
    cases.append((bytes(bad), 2, "malformed"))
    bad = bytearray(original)
    at = marker_offset(bad, 0xC0)
    bad[at + 2 : at + 4] = (1).to_bytes(2, "big")
    cases.append((bytes(bad), at + 2, "malformed"))
    for replacement in (0xC2, 0xC9, 0xDC, 0x01):
        bad = bytearray(original)
        at = marker_offset(bad, 0xC0)
        bad[at + 1] = replacement
        cases.append((bytes(bad), at, "unsupported"))
    bad = bytearray(original)
    at = marker_offset(bad, 0xC0)
    bad[at:at] = b"\xff\xd0"
    cases.append((bytes(bad), at, "malformed"))
    bad = bytearray(original)
    at = marker_offset(bad, 0xDA)
    bad[at:at] = b"\xff\xd9"
    cases.append((bytes(bad), at, "malformed"))
    bad = bytearray(original)
    at = marker_offset(bad, 0xDA)
    bad[at:at] = b"\xff\xda\x00\x02"
    cases.append((bytes(bad), at + 4, "truncated"))
    bad = bytearray(original)
    at = marker_offset(bad, 0xD9)
    bad[at:at] = b"\xff\xda"
    cases.append((bytes(bad), at, "unsupported"))
    bad = bytearray(original)
    bad.append(0)
    cases.append((bytes(bad), len(original), "malformed"))
    bad = bytearray(original)
    bad.pop()
    cases.append((bytes(bad), len(bad), "truncated"))

    assert len(cases) == 14
    for index, (payload, offset, expected) in enumerate(cases):
        with pytest.raises(Caj2pdfError) as raised:
            parse(payload)
        error = raised.value
        assert error.offset == offset + 32, f"case {index}: {error}"
        assert kind_name(error) == expected, f"case {index}: {error}"
        assert page_image(error) == (1, 1)


def test_frame_and_scan_fields_reject_unsupported_or_conflicting_profiles() -> None:
    """Fourteen field changes in the SOF0 and SOS of `base_jpeg(3)` (offsets relative
    to the SOF0 or SOS marker).

    SOF0 byte 4 = 12 (precision, unsupported at sof+4), byte 6 = 0 (DNL
    height, unsupported at sof+5), byte 8 = 0 (zero width, malformed at
    sof+7), byte 9 = 4 (component field count, malformed at sof+9), byte
    13 = 1 (duplicate component ID, malformed at sof+13), byte 11 = 0
    (sampling factor, malformed at sof+11), byte 12 = 4 (quantization
    selector, unsupported at sof+12); SOF0 byte 11 = 0x44 (too many MCU
    blocks, malformed at sof); SOS byte 4 = 2 (scan field count, malformed at
    sos+4); SOS length 10 with two components (unsupported at sos+4); SOS
    byte 5 = 2 (component order, malformed at sos+5); SOS byte 6 = 0x40
    (Huffman selector, unsupported at sos+6); SOS byte 11 = 1 (scan
    parameters, unsupported at sos+11); SOF0 byte 12 = 1 with the scan
    selecting an undefined table (malformed at sos+5).
    """
    original = base_jpeg(3)
    sof = marker_offset(original, 0xC0)
    sos = marker_offset(original, 0xDA)
    cases: list[tuple[bytes, int, str]] = []
    for index, replacement, kind in [
        (4, 12, "unsupported"),
        (6, 0, "unsupported"),
        (8, 0, "malformed"),
        (9, 4, "malformed"),
        (13, 1, "malformed"),
        (11, 0, "malformed"),
        (12, 4, "unsupported"),
    ]:
        bad = bytearray(original)
        bad[sof + index] = replacement
        at = sof + index - 1 if index in (6, 8) else sof + index
        cases.append((bytes(bad), at, kind))
    bad = bytearray(original)
    bad[sof + 11] = 0x44
    cases.append((bytes(bad), sof, "malformed"))
    bad = bytearray(original)
    bad[sos + 4] = 2
    cases.append((bytes(bad), sos + 4, "malformed"))
    bad = bytearray(original)
    bad[sos + 2 : sos + 4] = (10).to_bytes(2, "big")
    bad[sos + 4] = 2
    del bad[sos + 9 : sos + 11]
    cases.append((bytes(bad), sos + 4, "unsupported"))
    bad = bytearray(original)
    bad[sos + 5] = 2
    cases.append((bytes(bad), sos + 5, "malformed"))
    bad = bytearray(original)
    bad[sos + 6] = 0x40
    cases.append((bytes(bad), sos + 6, "unsupported"))
    bad = bytearray(original)
    bad[sos + 11] = 1
    cases.append((bytes(bad), sos + 11, "unsupported"))
    bad = bytearray(original)
    bad[sof + 12] = 1
    cases.append((bytes(bad), sos + 5, "malformed"))

    assert len(cases) == 14
    for index, (payload, offset, kind) in enumerate(cases):
        with pytest.raises(Caj2pdfError) as raised:
            parse(payload)
        error = raised.value
        assert kind_name(error) == kind, f"case {index}: {error}"
        assert error.offset == offset + 32, f"case {index}: {error}"


def test_color_ambiguity_and_duplicate_application_markers_are_explicit() -> None:
    """Input: `base_jpeg(3)` with (1) its 18-byte APP0 removed, (2) a second JFIF
    APP0 inserted at offset 2, (3) the APP0 replaced by a COM at 2 and a
    JFIF APP0 at 11, (4) an APP14 inserted at 20.  Expected: (1)
    UnsupportedFormat `JPEG color transform`; (2) Malformed naming
    `JFIF APP0`; (3) UnsupportedFormat `JFIF APP0 placement`; (4)
    UnsupportedFormat `JPEG APP14 marker`.
    """
    original = base_jpeg(3)
    app0 = marker_offset(original, 0xE0)
    jfif = segment(0xE0, b"JFIF\0\x01\x01\0\0\x01\0\x01\0\0")

    unknown = bytearray(original)
    del unknown[app0 : app0 + 18]
    with pytest.raises(Caj2pdfError) as raised:
        parse(bytes(unknown))
    assert raised.value.kind.value == "unsupported"
    assert raised.value.reason == "JPEG color transform"

    duplicate = bytearray(original)
    duplicate[2:2] = jfif
    with pytest.raises(Caj2pdfError) as raised:
        parse(bytes(duplicate))
    assert raised.value.kind.value == "malformed"
    assert field_of(raised.value) == "JFIF APP0"

    misplaced = bytearray(unknown)
    misplaced[2:2] = segment(0xFE, b"first")
    misplaced[11:11] = jfif
    with pytest.raises(Caj2pdfError) as raised:
        parse(bytes(misplaced))
    assert raised.value.kind.value == "unsupported"
    assert raised.value.reason == "JFIF APP0 placement"

    app14 = bytearray(original)
    app14[20:20] = segment(0xEE, b"test")
    with pytest.raises(Caj2pdfError) as raised:
        parse(bytes(app14))
    assert raised.value.kind.value == "unsupported"
    assert raised.value.reason == "JPEG APP14 marker"


def test_checked_span_identity_limits_cancellation_and_disrupted_reads() -> None:
    """The descriptor and limit checks before the traversal, on `base_jpeg(1)`.

    Expected: page 0 or image 0 names `image identity`; type 0 is
    UnsupportedFormat `image type`; a descriptor offset of 2^64-1 names
    `image descriptor`; payload offset 11, length 0 and length 2^64-1 name
    `image payload`; length + 1 is Truncated; `max_input_bytes` one below
    the source size is LimitExceeded `source bytes`; a one-byte allocation
    limit is LimitExceeded `JPEG payload bytes` with limit 1; a flag
    cancelled at the first query is Cancelled; a source returning nothing
    from offset 36 is Truncated at 36; an over-reporting source is
    Malformed; a flag cancelled at the third query is Cancelled.
    """
    jpeg = base_jpeg(1)
    source, record = record_for(jpeg)

    def failure(
        bad: ImageRecord, limits: Limits | None = None, cancel: Flag = NEVER
    ) -> Caj2pdfError:
        with pytest.raises(Caj2pdfError) as raised:
            parse_with(source, bad, Limits() if limits is None else limits, cancel)
        return raised.value

    assert field_of(failure(replace(record, page_number=0))) == "image identity"
    assert field_of(failure(replace(record, image_number=0))) == "image identity"
    error = failure(replace(record, record_type=0))
    assert error.kind.value == "unsupported" and error.reason == "image type"
    assert field_of(failure(replace(record, descriptor_offset=U64_MAX))) == "image descriptor"
    assert field_of(failure(replace(record, payload=Span(11, len(jpeg))))) == "image payload"
    assert field_of(failure(replace(record, payload=Span(32, 0)))) == "image payload"
    assert field_of(failure(replace(record, payload=Span(32, U64_MAX)))) == "image payload"
    assert failure(replace(record, payload=Span(32, len(jpeg) + 1))).kind.value == "truncated"

    error = failure(record, Limits(max_input_bytes=source.size() - 1))
    assert isinstance(error, LimitExceededError) and error.resource == "source bytes"
    error = failure(record, Limits(io_chunk_bytes=1, max_allocation_bytes=1))
    assert isinstance(error, LimitExceededError)
    assert (error.resource, error.limit) == ("JPEG payload bytes", 1)
    assert failure(record, Limits(), Flag(0)).kind.value == "cancelled"

    source.zero_at = 36
    error = failure(record)
    assert error.offset == 36 and error.kind.value == "truncated"
    source.zero_at = None
    source.overreport = True
    assert failure(record).kind.value == "malformed"
    source.overreport = False
    assert failure(record, Limits(), Flag(3)).kind.value == "cancelled"


def test_descriptor_and_payload_checks_are_located_at_the_record_fields() -> None:
    """A record whose descriptor or payload lies beyond any source is located at its own
    field, as in the reference (jpeg.rs:640-666): a location keeps the offset of the
    field it names, past the end of any source.

    A descriptor at 2^64-1 is refused as "image descriptor: offset overflows u64" at
    that offset; a payload whose end overflows u64 as "image payload: end overflows u64"
    at the payload's offset.  Both are Malformed errors whose context names the page
    and image of the record.
    """
    jpeg = base_jpeg(1)
    source, record = record_for(jpeg)
    for bad, offset, reason in [
        (
            replace(record, descriptor_offset=U64_MAX),
            U64_MAX,
            "image descriptor: offset overflows u64",
        ),
        (
            replace(record, payload=Span(U64_MAX - 10, 20)),
            U64_MAX - 10,
            "image payload: end overflows u64",
        ),
    ]:
        with pytest.raises(Caj2pdfError) as raised:
            parse_with(source, bad, Limits(), NEVER)
        error = raised.value
        assert (error.offset, error.reason, error.kind) == (offset, reason, ErrorKind.MALFORMED)
        assert error.offset > source.size()
        assert error.context == Hnc8Context(page=1, image=1)


def test_application_fields_and_repeated_legal_markers_are_checked() -> None:
    """JFIF fields, fill bytes and repeated DRI markers on `base_jpeg(3)`.

    Accepted: version 1.02 (byte app+10 = 2); a 1x1 thumbnail (bytes
    app+16/+17 = 1, APP0 length 19 and three thumbnail bytes); a fill byte
    at offset 2; DRI 0 then DRI 1 before SOS, leaving restart interval 1;
    a one-component image without JFIF but with APP0, APP13 and APP1
    segments, Gray.  Rejected: byte app+9 = 2 and app+11 = 3 (`JFIF
    version or density unit`), bytes app+13/+14 = 0 (`JFIF density`),
    a thumbnail declared without its bytes (`JFIF thumbnail`), APP0
    length 7 (`JFIF APP0 fields`).
    """
    original = base_jpeg(3)
    app = marker_offset(original, 0xE0)

    version_102 = bytearray(original)
    version_102[app + 10] = 2
    assert parse(bytes(version_102)).color is JpegColor.YCBCR

    thumb = bytearray(original)
    thumb[app + 16] = 1
    thumb[app + 17] = 1
    thumb[app + 2 : app + 4] = (19).to_bytes(2, "big")
    thumb[app + 18 : app + 18] = b"\x01\x02\x03"
    assert parse(bytes(thumb)).color is JpegColor.YCBCR

    fill = bytearray(original)
    fill[2:2] = b"\xff"
    assert parse(bytes(fill)).color is JpegColor.YCBCR

    repeated = bytearray(original)
    sos = marker_offset(repeated, 0xDA)
    repeated[sos:sos] = segment(0xDD, b"\0\0")
    sos = marker_offset(repeated, 0xDA)
    repeated[sos:sos] = segment(0xDD, b"\0\x01")
    assert parse(bytes(repeated)).restart_interval == 1

    no_jfif_gray = bytearray(base_jpeg(1))
    del no_jfif_gray[app : app + 18]
    no_jfif_gray[2:2] = segment(0xE0, b"OTHER")
    no_jfif_gray[2:2] = segment(0xED, b"OTHER")
    no_jfif_gray[2:2] = segment(0xE1, b"tiny")
    assert parse(bytes(no_jfif_gray)).color is JpegColor.GRAY

    invalid_cases: list[tuple[bytes, str]] = []
    bad = bytearray(original)
    bad[app + 9] = 2
    invalid_cases.append((bytes(bad), "JFIF version or density unit"))
    bad = bytearray(original)
    bad[app + 11] = 3
    invalid_cases.append((bytes(bad), "JFIF version or density unit"))
    bad = bytearray(original)
    bad[app + 13] = 0
    bad[app + 14] = 0
    invalid_cases.append((bytes(bad), "JFIF density"))
    bad = bytearray(original)
    bad[app + 16] = 1
    bad[app + 17] = 1
    invalid_cases.append((bytes(bad), "JFIF thumbnail"))
    bad = bytearray(original)
    bad[app + 2 : app + 4] = (7).to_bytes(2, "big")
    invalid_cases.append((bytes(bad), "JFIF APP0 fields"))
    for index, (payload, field) in enumerate(invalid_cases):
        with pytest.raises(Caj2pdfError) as raised:
            parse(payload)
        assert field_of(raised.value) == field, f"case {index}: {raised.value}"


def test_table_segments_frame_order_and_entropy_failures_are_located() -> None:
    """Twenty-two damaged copies of `base_jpeg(3)` and one truncated one.

    Expected fields, in order: DQT length 2 (`JPEG DQT`); DQT selector
    0x10 (`JPEG DQT selector`); DQT length 3 (`JPEG DQT values`); DHT
    length 2 (`JPEG DHT`); DHT selector 0x20 (`JPEG DHT selector`); DHT
    length 3 (`JPEG DHT counts`); DHT counts 255 and 2 (`JPEG DHT`); a
    DHT with counts but no symbols before SOS (`JPEG DHT symbols`); DRI
    of one byte (`JPEG DRI`); SOS before SOF0 (`JPEG SOS`); a second
    SOF0 before SOS (`JPEG frame`); four components (`JPEG components`),
    also before a DNL marker (`JPEG components`); DNL before EOI
    (`JPEG DNL marker`); SOI before EOI (`JPEG entropy marker`); RST
    without DRI (`JPEG restart`); RST1 after DRI 1 (`JPEG restart`);
    RST0 after DRI 0 (`JPEG restart`); `FF FF 42` and `FF FF 00` before
    EOI (`JPEG entropy marker`); APP1 and COM before EOI (`JPEG multiple
    scans`).  A payload cut seven bytes into APP0 is Truncated.
    """
    original = base_jpeg(3)
    sof = marker_offset(original, 0xC0)
    dqt = marker_offset(original, 0xDB)
    dht = marker_offset(original, 0xC4)
    sos = marker_offset(original, 0xDA)
    eoi = marker_offset(original, 0xD9)
    cases: list[tuple[bytes, str]] = []

    bad = bytearray(original)
    bad[dqt + 2 : dqt + 4] = (2).to_bytes(2, "big")
    cases.append((bytes(bad), "JPEG DQT"))
    bad = bytearray(original)
    bad[dqt + 4] = 0x10
    cases.append((bytes(bad), "JPEG DQT selector"))
    bad = bytearray(original)
    bad[dqt + 2 : dqt + 4] = (3).to_bytes(2, "big")
    cases.append((bytes(bad), "JPEG DQT values"))
    bad = bytearray(original)
    bad[dht + 2 : dht + 4] = (2).to_bytes(2, "big")
    cases.append((bytes(bad), "JPEG DHT"))
    bad = bytearray(original)
    bad[dht + 4] = 0x20
    cases.append((bytes(bad), "JPEG DHT selector"))
    bad = bytearray(original)
    bad[dht + 2 : dht + 4] = (3).to_bytes(2, "big")
    cases.append((bytes(bad), "JPEG DHT counts"))
    bad = bytearray(original)
    bad[dht + 5] = 255
    bad[dht + 6] = 2
    cases.append((bytes(bad), "JPEG DHT"))
    bad = bytearray(original)
    bad[sos:sos] = segment(0xC4, bytes([0, 1] + [0] * 15))
    cases.append((bytes(bad), "JPEG DHT symbols"))
    bad = bytearray(original)
    bad[sos:sos] = segment(0xDD, b"\0")
    cases.append((bytes(bad), "JPEG DRI"))
    bad = bytearray(original)
    bad[sof:sof] = segment(0xDA, bytes([1, 1, 0, 0, 63, 0]))
    cases.append((bytes(bad), "JPEG SOS"))
    bad = bytearray(original)
    frame = bytes(bad[sof : sof + 19])
    bad[sos:sos] = frame
    cases.append((bytes(bad), "JPEG frame"))
    bad = bytearray(base_jpeg(4))
    cases.append((bytes(bad), "JPEG components"))
    bad[eoi:eoi] = b"\xff\xdc"
    cases.append((bytes(bad), "JPEG components"))
    bad = bytearray(original)
    bad[eoi:eoi] = b"\xff\xdc"
    cases.append((bytes(bad), "JPEG DNL marker"))
    bad = bytearray(original)
    bad[eoi:eoi] = b"\xff\xd8"
    cases.append((bytes(bad), "JPEG entropy marker"))
    bad = bytearray(original)
    bad[eoi:eoi] = b"\xff\xd0"
    cases.append((bytes(bad), "JPEG restart"))
    bad = bytearray(original)
    bad[sos:sos] = segment(0xDD, b"\0\x01")
    insertion = marker_offset(bad, 0xD9)
    bad[insertion:insertion] = b"\xff\xd1"
    cases.append((bytes(bad), "JPEG restart"))
    bad = bytearray(original)
    bad[sos:sos] = segment(0xDD, b"\0\0")
    insertion = marker_offset(bad, 0xD9)
    bad[insertion:insertion] = b"\xff\xd0"
    cases.append((bytes(bad), "JPEG restart"))
    bad = bytearray(original)
    bad[eoi:eoi] = b"\xff\xff\x42"
    cases.append((bytes(bad), "JPEG entropy marker"))
    bad = bytearray(original)
    bad[eoi:eoi] = b"\xff\xff\x00"
    cases.append((bytes(bad), "JPEG entropy marker"))
    bad = bytearray(original)
    bad[eoi:eoi] = b"\xff\xe1"
    cases.append((bytes(bad), "JPEG multiple scans"))
    bad = bytearray(original)
    bad[eoi:eoi] = b"\xff\xfe"
    cases.append((bytes(bad), "JPEG multiple scans"))

    assert len(cases) == 22
    for index, (payload, field) in enumerate(cases):
        with pytest.raises(Caj2pdfError) as raised:
            parse(payload)
        assert field_of(raised.value) == field, f"case {index}: {raised.value}"

    truncated_segment = original[: app_boundary(original)]
    with pytest.raises(Caj2pdfError) as raised:
        parse(truncated_segment)
    assert raised.value.kind.value == "truncated"


# --- Behaviours of jpeg.rs that the ported tests leave unpinned (stage-1 review) ---


def parse_error(payload: bytes, limits: Limits | None = None) -> Caj2pdfError:
    """The error of parsing `payload` placed at source offset 32."""
    source, record = record_for(payload)
    with pytest.raises(Caj2pdfError) as raised:
        read_type2_jpeg_info(source, record, Limits() if limits is None else limits, NEVER)
    return raised.value


def test_segment_end_locates_a_segment_that_overruns_its_payload() -> None:
    """`base_jpeg(3)` cut nine bytes in, three bytes into the APP0 body (jpeg.rs:123-139).

    The APP0 segment declares 16 bytes, 14 of content, and three remain.  Expected:
    Truncated `JPEG APP segment` at the byte after the length field (6), expecting
    the 14 content bytes with 3 available; not at the length field, and not the
    one-byte truncation a later read would report.
    """
    original = base_jpeg(3)
    app = marker_offset(original, 0xE0)
    error = parse_error(original[: app + 7])
    assert isinstance(error, TruncatedError)
    assert (error.offset, error.expected, error.available, error.reason) == (
        app + 4 + 32,
        14,
        3,
        "JPEG APP segment",
    )


def test_a_failed_fill_reports_the_request_size_and_the_bytes_received() -> None:
    """A source that returns nothing from offset 36 of `base_jpeg(1)` (jpeg.rs:52-76).

    The first fill requests the whole payload at 32 and receives four bytes.  Expected:
    Truncated `JPEG marker` at 36 (the request's offset plus the bytes received),
    expecting the request size, not one byte, with 4 available.
    """
    jpeg = base_jpeg(1)
    source, record = record_for(jpeg)
    source.zero_at = 36
    request = min(len(jpeg), BUFFER_BYTES, Limits().io_chunk_bytes)
    with pytest.raises(TruncatedError) as raised:
        read_type2_jpeg_info(source, record, Limits(), NEVER)
    error = raised.value
    assert (error.offset, error.expected, error.available, error.reason) == (
        36,
        request,
        4,
        "JPEG marker",
    )


def test_jfif_identifier_includes_its_nul_terminator() -> None:
    """`base_jpeg(3)` with the NUL after `JFIF` in APP0 replaced by a space (jpeg.rs:188).

    `JFIF` alone is not the identifier.  Expected: UnsupportedFormat `JPEG color
    transform` at the SOF0 marker, as for an image without JFIF; unmodified, the
    image is Ycbcr.
    """
    original = base_jpeg(3)
    app = marker_offset(original, 0xE0)
    assert original[app + 4 : app + 9] == b"JFIF\0"
    bad = bytearray(original)
    bad[app + 8] = 0x20
    error = parse_error(bytes(bad))
    assert (error.kind.value, error.reason, error.offset) == (
        "unsupported",
        "JPEG color transform",
        marker_offset(original, 0xC0) + 32,
    )
    assert parse(bytes(original)).color is JpegColor.YCBCR


@pytest.mark.parametrize("body", [b"", b"\0\1\2"], ids=["zero-bytes", "three-bytes"])
def test_dri_content_must_be_exactly_two_bytes(body: bytes) -> None:
    """A DRI of zero or three content bytes before the SOS of `base_jpeg(3)` (jpeg.rs:293-305).

    Expected: Malformed `JPEG DRI: expected two-byte restart interval` at the DRI marker.
    """
    data = bytearray(base_jpeg(3))
    sos = marker_offset(data, 0xDA)
    data[sos:sos] = segment(0xDD, body)
    error = parse_error(bytes(data))
    assert (error.kind.value, error.reason, error.offset) == (
        "malformed",
        "JPEG DRI: expected two-byte restart interval",
        sos + 32,
    )


def test_two_components_are_unsupported_like_four() -> None:
    """`base_jpeg(2)`: only one or three components are a profile (jpeg.rs:357-360).

    Expected: UnsupportedFormat `JPEG components` at the component count of SOF0.
    """
    two = base_jpeg(2)
    error = parse_error(two)
    assert (error.kind.value, error.reason, error.offset) == (
        "unsupported",
        "JPEG components",
        marker_offset(two, 0xC0) + 9 + 32,
    )


@pytest.mark.parametrize(
    ("third", "accepted"), [(0x12, True), (0x13, False)], ids=["ten-blocks", "eleven-blocks"]
)
def test_mcu_block_limit_admits_ten_and_refuses_eleven(third: int, accepted: bool) -> None:
    """Three components sampling 2x2, 2x2 and 1x2 (ten blocks) or 1x3 (eleven) (jpeg.rs:389-392).

    Expected: ten blocks parse as Ycbcr; eleven are Malformed `JPEG sampling: too many
    MCU blocks` at the SOF0 marker.
    """
    data = bytearray(base_jpeg(3))
    sof = marker_offset(data, 0xC0)
    assert [data[sof + 11], data[sof + 14], data[sof + 17]] == [0x21, 0x11, 0x11]
    data[sof + 11] = 0x22
    data[sof + 14] = 0x22
    data[sof + 17] = third
    if accepted:
        assert parse(bytes(data)).color is JpegColor.YCBCR
        return
    error = parse_error(bytes(data))
    assert (error.kind.value, error.reason, error.offset) == (
        "malformed",
        "JPEG sampling: too many MCU blocks",
        sof + 32,
    )


@pytest.mark.parametrize("selectors", [0x20, 0x02], ids=["dc-two", "ac-two"])
def test_huffman_selectors_above_one_are_unsupported(selectors: int) -> None:
    """The first SOS component selects Huffman table 2 for DC or for AC (jpeg.rs:435-437).

    Expected: UnsupportedFormat `JPEG Huffman selectors` at the selectors byte.
    """
    data = bytearray(base_jpeg(3))
    sos = marker_offset(data, 0xDA)
    data[sos + 6] = selectors
    error = parse_error(bytes(data))
    assert (error.kind.value, error.reason, error.offset) == (
        "unsupported",
        "JPEG Huffman selectors",
        sos + 6 + 32,
    )


def test_a_standalone_soi_between_markers_is_a_marker_order_error() -> None:
    """`FF D8` inserted before the SOF0 of `base_jpeg(3)` (jpeg.rs:569-573).

    D8 closes the range of standalone markers.  Expected: Malformed `JPEG marker
    order: standalone marker outside scan` at the inserted SOI, not the fallback
    `JPEG marker`.
    """
    data = bytearray(base_jpeg(3))
    sof = marker_offset(data, 0xC0)
    data[sof:sof] = b"\xff\xd8"
    error = parse_error(bytes(data))
    assert (error.kind.value, error.reason, error.offset) == (
        "malformed",
        "JPEG marker order: standalone marker outside scan",
        sof + 32,
    )


@pytest.mark.parametrize(
    "marker",
    [0xCC, 0xDE, 0xDF, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF],
)
def test_frame_and_arithmetic_markers_share_one_reason(marker: int) -> None:
    """The SOF0 marker of `base_jpeg(3)` replaced by each frame or arithmetic marker
    (jpeg.rs:575-579).

    Expected: UnsupportedFormat `JPEG frame or arithmetic marker` at the marker, also
    for those the ported tests only check for the kind.
    """
    data = bytearray(base_jpeg(3))
    data[marker_offset(data, 0xC0) + 1] = marker
    error = parse_error(bytes(data))
    assert (error.kind.value, error.reason) == ("unsupported", "JPEG frame or arithmetic marker")


def test_entry_truncation_reports_the_bytes_after_the_payload_offset() -> None:
    """A payload one byte longer than the source (jpeg.rs:655-661).

    Expected: Truncated `image payload` at the payload offset, expecting the declared
    length with the source size minus the payload offset available.
    """
    jpeg = base_jpeg(1)
    source, record = record_for(jpeg)
    record = replace(record, payload=Span(32, len(jpeg) + 1))
    with pytest.raises(TruncatedError) as raised:
        read_type2_jpeg_info(source, record, Limits(), NEVER)
    error = raised.value
    assert (error.offset, error.expected, error.available, error.reason) == (
        32,
        len(jpeg) + 1,
        len(jpeg),
        "image payload",
    )


def test_payload_allocation_limit_is_strict_and_located_at_the_length_field() -> None:
    """`max_allocation_bytes` equal to and one below the payload length (jpeg.rs:663-668).

    Expected: equal parses; one below is LimitExceeded `JPEG payload bytes` with that
    limit and the length attempted, located at the descriptor's length field (+8).
    """
    jpeg = base_jpeg(1)
    source, record = record_for(jpeg)
    assert read_type2_jpeg_info(source, record, Limits(max_allocation_bytes=len(jpeg)), NEVER)
    with pytest.raises(LimitExceededError) as raised:
        read_type2_jpeg_info(source, record, Limits(max_allocation_bytes=len(jpeg) - 1), NEVER)
    error = raised.value
    assert (error.resource, error.limit, error.attempted, error.offset) == (
        "JPEG payload bytes",
        len(jpeg) - 1,
        len(jpeg),
        8,
    )


def test_marker_count_saturates_at_u32_max() -> None:
    """A parser whose marker count is already at, or just below, u32::MAX (jpeg.rs:161-167,
    501).

    Expected: `next_marker` and the entropy scan add with saturation: the count reaches
    and stays at 2^32 - 1.
    """
    location = Location(None, 32, 1, 1)
    cursor = _Cursor(Source(bytes(32) + b"\xff\xd8\xff\xd9"), Limits(), NEVER, location, 36, 32)
    parser = _Parser(cursor)
    parser.markers = U32_MAX - 1
    assert parser.next_marker() == (32, 0xD8) and parser.markers == U32_MAX
    assert parser.next_marker() == (34, 0xD9) and parser.markers == U32_MAX
    cursor = _Cursor(Source(bytes(32) + b"\xff\xd0\xff\xd9"), Limits(), NEVER, location, 36, 32)
    parser = _Parser(cursor)
    parser.markers = U32_MAX
    parser.restart_interval = 1
    assert parser.entropy_end() == (34, 0xD9) and parser.markers == U32_MAX


# --- The `bytes.find` entropy scan against the byte-wise loop of jpeg.rs ---


def bytewise_entropy_end(parser: _Parser) -> tuple[int, int]:
    """The byte-wise `entropy_end` of jpeg.rs:469-513, as this port read the entropy data
    before the `bytes.find` scan: one `byte()` call per entropy byte."""

    cursor = parser.cursor
    expected_restart = 0
    while True:
        at = cursor.position
        if cursor.byte("JPEG entropy data") != 0xFF:
            continue
        fill = False
        while True:
            code = cursor.byte("JPEG entropy marker")
            if code != 0xFF:
                break
            fill = True
        if code == 0:
            if fill:
                raise cursor.at(at).malformed("JPEG entropy marker: fill byte before stuffed zero")
            continue
        parser.markers = min(parser.markers + 1, U32_MAX)
        if 0xD0 <= code <= 0xD7:
            if not parser.restart_interval:
                raise cursor.at(at).malformed("JPEG restart: restart without active DRI")
            if code != 0xD0 + expected_restart:
                raise cursor.at(at).malformed("JPEG restart: restart sequence mismatch")
            expected_restart = (expected_restart + 1) & 7
            continue
        return at, code


class LoggingSource(Source):
    """`Source`, keeping the offset and length of every request."""

    def __init__(self, data: bytes) -> None:
        super().__init__(data)
        self.requests: list[tuple[int, int]] = []

    def read_at(self, offset: int, length: int) -> bytes:
        self.requests.append((offset, length))
        return super().read_at(offset, length)


def describe(outcome: object) -> tuple[object, ...]:
    """What two runs must agree on: the result, or the kind, offset, reason, counts,
    resources and context of an error."""
    if isinstance(outcome, JpegInfo):
        return ("info", outcome)
    assert isinstance(outcome, Caj2pdfError)
    return (
        "error",
        type(outcome).__name__,
        outcome.kind,
        outcome.offset,
        outcome.reason,
        getattr(outcome, "expected", None),
        getattr(outcome, "available", None),
        getattr(outcome, "resource", None),
        getattr(outcome, "limit", None),
        getattr(outcome, "attempted", None),
        repr(outcome.context),
    )


def scan_entropy(
    data: bytes, start: int, end: int, chunk: int, max_read: int, bytewise: bool
) -> tuple[object, int, list[tuple[int, int]]]:
    """Run one entropy scan over `data[start:end]`: its outcome, the marker count and
    the requests, for the production scan or for the byte-wise loop."""
    source = LoggingSource(data)
    source.max_read = max_read
    cursor = _Cursor(
        source, Limits(io_chunk_bytes=chunk), NEVER, Location(None, 0, 1, 1), end, start
    )
    parser = _Parser(cursor)
    try:
        found = bytewise_entropy_end(parser) if bytewise else parser.entropy_end()
        outcome: object = ("marker", found, cursor.position)
    except Caj2pdfError as error:
        outcome = describe(error)
    return outcome, parser.markers, source.requests


def parse_both_ways(payload: bytes, limits: Limits, max_read: int, monkeypatch) -> None:
    """Parse `payload` at source offset 32 with both scans; the outcomes and the request
    sequences must agree."""
    runs = []
    for bytewise in (False, True):
        source = LoggingSource(bytes(32) + payload)
        source.max_read = max_read
        record = ImageRecord(1, 1, 0, 2, Span(32, len(payload)))
        scan = bytewise_entropy_end if bytewise else FIND_ENTROPY_END
        monkeypatch.setattr(_Parser, "entropy_end", scan)
        try:
            outcome: object = read_type2_jpeg_info(source, record, limits, NEVER)
        except Caj2pdfError as error:
            outcome = error
        runs.append((describe(outcome), source.requests))
    assert runs[0] == runs[1]


def random_entropy_bytes(rng: random.Random, length: int) -> bytes:
    """Random bytes biased to marker-like data: lone 0xFF, stuffed zeros, fill runs,
    restart and end markers, and stretches of arbitrary bytes."""
    data = bytearray()
    while len(data) < length:
        kind = rng.randrange(7)
        if kind == 0:
            data += b"\xff"
        elif kind == 1:
            data += b"\xff\x00"
        elif kind == 2:
            data += bytes([0xFF, rng.randrange(0xD0, 0xDA)])
        elif kind == 3:
            data += b"\xff" * rng.randrange(1, 6) + bytes([rng.choice([0, 0x42, 0xD9])])
        elif kind == 4:
            data += b"\xff\xd0" * rng.randrange(1, 10)
        else:
            data += rng.randbytes(rng.randrange(1, 64))
    return bytes(data[:length])


def test_entropy_scan_equals_the_bytewise_loop_on_random_data() -> None:
    """1,500 random marker-like byte strings, scanned from a random start to a random end
    with chunk sizes 1 to 65536 and reads capped at 1, 3, 7 or unlimited bytes.

    Expected: the production scan and the byte-wise loop agree on the outcome (the
    marker offset and code, or the error's kind, offset, reason, expected and available
    bytes), on the marker count and on every request (offset, length).
    """
    rng = random.Random(0x5EED)
    for case in range(1500):
        data = random_entropy_bytes(rng, rng.randrange(0, 3000))
        start = rng.randrange(len(data) + 1)
        end = rng.randrange(start, len(data) + 1)
        chunk = rng.choice([1, 2, 3, 5, 7, 64, 4096, 65536])
        max_read = rng.choice([U64_MAX, 1, 3, 7])
        fast = scan_entropy(data, start, end, chunk, max_read, False)
        slow = scan_entropy(data, start, end, chunk, max_read, True)
        assert fast == slow, (case, start, end, chunk, max_read)


def sos_end(jpeg: bytes) -> int:
    """The offset just past the SOS segment of `jpeg`."""
    sos = marker_offset(jpeg, 0xDA)
    return sos + 2 + int.from_bytes(jpeg[sos + 2 : sos + 4], "big")


def test_whole_traversal_with_random_entropy_data_equals_the_bytewise_loop(monkeypatch) -> None:
    """600 traversals: the markers of `base_jpeg(3)`, with or without a DRI of 1, followed
    by random entropy data, read in chunks of 1 to 65536 bytes with reads capped at 1 or 5
    bytes or unlimited.

    Expected: both scans agree on the `JpegInfo` or on the located error, and on every
    request.
    """
    plain = base_jpeg(3)
    with_dri = bytearray(plain)
    sos = marker_offset(with_dri, 0xDA)
    with_dri[sos:sos] = segment(0xDD, b"\0\x01")
    heads = [plain[: sos_end(plain)], bytes(with_dri)[: sos_end(bytes(with_dri))]]
    rng = random.Random(0xD9D0)
    for _ in range(600):
        payload = rng.choice(heads) + random_entropy_bytes(rng, rng.randrange(0, 2500))
        limits = Limits(io_chunk_bytes=rng.choice([1, 3, 7, 4096, 65536]))
        parse_both_ways(payload, limits, rng.choice([U64_MAX, 1, 5]), monkeypatch)


ACCEPTANCE = pathlib.Path(__file__).resolve().parents[1] / "acceptance"


def acceptance_module(name: str) -> ModuleType:
    """`tests/acceptance/<name>.py`, loaded by path: this file must not depend on the
    acceptance directory being on `sys.path`.  `oracle` is registered first, so that
    `conformance` can import it by name."""
    known = sys.modules.get(name)
    if known is not None and getattr(known, "__file__", None) == str(ACCEPTANCE / f"{name}.py"):
        return known
    spec = importlib.util.spec_from_file_location(name, ACCEPTANCE / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def catalogue() -> list[list[bytes]]:
    """The JPEG payloads of every catalogued sample (27 samples, 1,085 images), grouped by
    sample and read from the local sample files as bytes only; skipped when the reference
    clone or the samples are unavailable."""
    oracle = acceptance_module("oracle")
    conformance = acceptance_module("conformance")
    inventory = conformance.load_inventory()
    if inventory is None:
        pytest.skip("the caj2pdf-rust clone is unavailable (rust_repo in local_paths.json)")
    paths = oracle.locate_samples([{"source_sha256": sample.sha256} for sample in inventory])
    if any(sample.sha256 not in paths for sample in inventory):
        pytest.skip("catalogued samples are unavailable (samples_dir in local_paths.json)")
    groups: list[list[bytes]] = []
    for sample in inventory:
        payloads: list[bytes] = []
        with paths[sample.sha256].open("rb") as handle:
            for row in sample.images:
                handle.seek(row.payload_offset)
                payloads.append(handle.read(row.payload_length))
        groups.append(payloads)
    return groups


def test_entropy_scan_equals_the_bytewise_loop_on_the_largest_catalogued_payloads(
    catalogue: list[list[bytes]], monkeypatch
) -> None:
    """The largest JPEG payload of every catalogued sample that has type-2 images.

    Expected: both scans parse each one to the same `JpegInfo` with the same requests.
    """
    assert len(catalogue) == 27
    largest = [max(group, key=len) for group in catalogue if group]
    assert len(largest) >= 20
    for payload in largest:
        parse_both_ways(payload, Limits(), U64_MAX, monkeypatch)


@pytest.mark.full
def test_entropy_scan_equals_the_bytewise_loop_on_every_catalogued_payload(
    catalogue: list[list[bytes]], monkeypatch
) -> None:
    """All 1,085 catalogued JPEG payloads with default limits.

    Expected: both scans agree on every payload.  The byte-wise loop reads about 8 MB/s,
    so this check of the whole catalogue is marked `full` and left out of the quick run.
    """
    payloads = [payload for group in catalogue for payload in group]
    assert len(payloads) == 1085
    for payload in payloads:
        parse_both_ways(payload, Limits(), U64_MAX, monkeypatch)


def test_a_jfif_version_above_1_2_is_unsupported() -> None:
    """jpeg.rs:213-217: the major version must be 1 and the minor version at most 2."""
    data = bytearray(base_jpeg(3))
    fields = marker_offset(data, 0xE0) + 9
    data[fields + 1] = 3
    with pytest.raises(Caj2pdfError) as rejected:
        parse(bytes(data))
    error = rejected.value
    # record_for places the payload at source offset 32.
    assert (error.kind, error.offset, error.reason) == (
        ErrorKind.UNSUPPORTED_FORMAT,
        32 + fields,
        "JFIF version or density unit",
    )
