"""HN/C8 container reader: variant recognition, header, page rows and image records.

Ported from caj2pdf-rust `crates/caj2pdf-core/tests/hnc8_container.rs` (MIT
licence).  Every test states its input bytes and the expected records or the
expected error field, offset, page and image.  The `Source` double reproduces
the Rust one: a declared size, a cap on bytes per read, an over-reporting
mode and a mode that returns nothing, plus counters for reads and the largest
request.  `Flag` is the Rust cancellation flag: cancelled from query
`first_cancelled` onwards, counting from one.
"""

from __future__ import annotations

import pytest

from caj2pdf_py.core.error import (
    Caj2pdfError,
    CajContext,
    ErrorKind,
    Hnc8Context,
    LimitExceededError,
    TruncatedError,
    invalid,
    malformed,
    to_os_error,
)
from caj2pdf_py.core.hnc8 import (
    COMPACT_PAGE_ROW_BYTES,
    Hnc8Reader,
    Location,
    Span,
    Variant,
    checked_span,
    read_fixed,
)
from caj2pdf_py.core.iosrc import read_payload
from caj2pdf_py.core.jbig1 import decode_type0
from caj2pdf_py.core.limits import Limits


class Source:
    """The Rust test `Source`: a byte vector with optional short reads and faults."""

    def __init__(self, data: bytes) -> None:
        self.bytes = bytearray(data)
        self.declared_size = len(self.bytes)
        self.max_read: int = 2**64 - 1
        self.overreport = False
        self.zero = False
        self.reads = 0
        self.largest_request = 0

    def size(self) -> int:
        return self.declared_size

    def read_at(self, offset: int, length: int) -> bytes:
        self.reads += 1
        self.largest_request = max(self.largest_request, length)
        if self.overreport:
            return bytes(length + 1)
        if self.zero:
            return b""
        count = min(max(len(self.bytes) - offset, 0), length, self.max_read)
        return bytes(self.bytes[offset : offset + count])


class Flag:
    """Cancelled from query `first_cancelled` onwards, counting queries from one."""

    def __init__(self, first_cancelled: int) -> None:
        self.queries = 0
        self.first_cancelled = first_cancelled

    @classmethod
    def new(cls, cancelled: bool) -> Flag:
        return cls(0 if cancelled else 2**64 - 1)

    def set(self, cancelled: bool) -> None:
        self.first_cancelled = 0 if cancelled else 2**64 - 1

    def is_cancelled(self) -> bool:
        query = self.queries + 1
        self.queries = query
        return query >= self.first_cancelled


NEVER = Flag.new(False)


def put_i32(data: bytearray, offset: int, value: int) -> None:
    data[offset : offset + 4] = int(value).to_bytes(4, "little", signed=True)


def put_i16(data: bytearray, offset: int, value: int) -> None:
    data[offset : offset + 2] = int(value).to_bytes(2, "little", signed=True)


def c8(pages: int) -> bytearray:
    """1024 zero bytes with the C8 signature and `pages` at offset 8."""
    data = bytearray(1024)
    data[0:4] = b"\xc8\x00\x00\x00"
    put_i32(data, 8, pages)
    return data


def hn(variant: Variant, pages: int, outline: int) -> tuple[bytearray, int]:
    """1200 zero bytes with the HN signature and marker; returns the bytes and the index offset."""
    data = bytearray(1200)
    data[0:4] = b"HN\x00\x00"
    if variant is Variant.HN_A:
        data[4:8] = b"\x90\x01\x00\x00"
    elif variant is Variant.HN_B:
        data[4:8] = b"\xc8\x00\x00\x00"
    else:
        raise ValueError("test helper requires HN")
    if variant is Variant.HN_B:
        put_i32(data, 0x88, 0xC8)
    put_i32(data, 0x90, pages)
    if variant is Variant.HN_A:
        put_i32(data, 0x158, outline)
    index = 0x15C + 308 * outline if variant is Variant.HN_A and outline >= 0 else 0xD8
    return data, index


def page(
    data: bytearray, index: int, number: int, text: int, text_len: int, images: int
) -> None:
    """Write a 20-byte row for one-based page `number` at the index."""
    row = index + 20 * (number - 1)
    put_i32(data, row, text)
    put_i32(data, row + 4, text_len)
    put_i16(data, row + 8, images)
    # Unknown fields deliberately contain nonzero, even negative-looking bits.
    data[row + 10 : row + 20] = bytes([0xFF, 0x80, 1, 2, 3, 4, 5, 6, 7, 8])


def image(data: bytearray, descriptor: int, kind: int, offset: int, length: int) -> None:
    """Write a 12-byte descriptor."""
    put_i32(data, descriptor, kind)
    put_i32(data, descriptor + 4, offset)
    put_i32(data, descriptor + 8, length)


def compact_hnb() -> bytearray:
    """HN-B, two pages, layout word 0 (12-byte rows), truncated to 680 bytes."""
    data, _ = hn(Variant.HN_B, 2, 0)
    put_i32(data, 0x88, 0)
    del data[680:]
    for row, offset, length in [(216, 240, 292), (228, 532, 148)]:
        put_i32(data, row, offset)
        put_i32(data, row + 4, length)
        put_i32(data, row + 8, 0)
    return data


def open_c8(data: bytes | bytearray, limits: Limits | None = None) -> Hnc8Reader:
    return Hnc8Reader.open(Source(bytes(data)), Limits() if limits is None else limits, NEVER)


def error_after_page(data: bytes | bytearray) -> Caj2pdfError:
    """The error of the first `next_image` after one successful `next_page`."""
    reader = open_c8(data)
    reader.next_page()
    with pytest.raises(Caj2pdfError) as rejected:
        reader.next_image()
    return rejected.value


def page_error(data: bytes | bytearray) -> Caj2pdfError:
    """The error of the first `next_page`."""
    reader = open_c8(data)
    with pytest.raises(Caj2pdfError) as rejected:
        reader.next_page()
    return rejected.value


def open_error(data: bytes | bytearray, limits: Limits | None = None) -> Caj2pdfError:
    with pytest.raises(Caj2pdfError) as rejected:
        open_c8(data, limits)
    return rejected.value


def field_of(error: Caj2pdfError) -> str:
    """A limit's resource, or the reason up to its first \": \" (test_support/errors.rs)."""
    if isinstance(error, LimitExceededError):
        return error.resource
    return error.reason.split(": ")[0]


def kind_name(error: Caj2pdfError) -> str:
    return error.kind.value


def page_image(error: Caj2pdfError) -> tuple[int | None, int | None]:
    context = error.context
    if isinstance(context, Hnc8Context):
        return context.page, context.image
    return None, None


def variant_of(error: Caj2pdfError) -> Variant | None:
    context = error.context
    if isinstance(context, Hnc8Context) and context.variant is not None:
        return Variant.from_str(context.variant)
    return None


# ---------------------------------------------------------------- fixtures above


def test_c8_zero_image_page_and_four_types_follow_payload_ends_with_gaps():
    """c8(2); page 1 = (160, 3, 0 images), page 2 = (200, 4, 4 images) at 0x50/0x64;
    descriptors at 204/242/273/304 of types 0/1/2/3 with payloads 240/270/300/340
    of lengths 2/3/4/5.  Reads are capped at one byte with io_chunk_bytes 1."""
    data = c8(2)
    page(data, 0x50, 1, 160, 3, 0)
    page(data, 0x50, 2, 200, 4, 4)
    image(data, 204, 0, 240, 2)
    image(data, 242, 1, 270, 3)
    image(data, 273, 2, 300, 4)
    image(data, 304, 3, 340, 5)
    source = Source(bytes(data))
    source.max_read = 1
    reader = Hnc8Reader.open(source, Limits(io_chunk_bytes=1), NEVER)
    assert reader.header.variant is Variant.C8
    assert (reader.header.page_index.offset, reader.header.page_index.length) == (0x50, 40)
    first = reader.next_page()
    assert first is not None
    assert (
        first.page_number,
        first.row_offset,
        first.text.offset,
        first.text.length,
        first.image_count,
    ) == (1, 0x50, 160, 3, 0)
    assert first.unknown == bytes([0xFF, 0x80, 1, 2, 3, 4, 5, 6, 7, 8])
    assert reader.next_image() is None
    second = reader.next_page()
    assert second is not None
    assert (
        second.page_number,
        second.row_offset,
        second.text.offset,
        second.text.length,
        second.image_count,
    ) == (2, 0x64, 200, 4, 4)
    for number, descriptor, kind, offset, length in [
        (1, 204, 0, 240, 2),
        (2, 242, 1, 270, 3),
        (3, 273, 2, 300, 4),
        (4, 304, 3, 340, 5),
    ]:
        actual = reader.next_image()
        assert actual is not None
        assert (
            actual.page_number,
            actual.image_number,
            actual.descriptor_offset,
            actual.record_type,
            actual.payload.offset,
            actual.payload.length,
        ) == (2, number, descriptor, kind, offset, length)
        assert (actual.type0_span() is None) == (kind != 0)
    assert reader.next_image() is None
    assert reader.next_page() is None
    assert source.largest_request == 1


def test_hn_a_and_b_have_distinct_checked_index_offsets():
    """HN-A with one outline record puts the index at 0x15C + 308 = 0x290; HN-B at 0xD8."""
    for variant, outline, expected in [(Variant.HN_A, 1, 0x290), (Variant.HN_B, 0, 0xD8)]:
        data, index = hn(variant, 1, outline)
        assert index == expected
        page(data, index, 1, 900, 0, 0)
        reader = Hnc8Reader.open(Source(bytes(data)), Limits(), NEVER)
        assert reader.header.variant is variant
        assert reader.header.page_index.offset == expected
        first = reader.next_page()
        assert first is not None and first.row_offset == expected


def test_text_and_records_may_alias_across_pages_but_each_identity_is_checked():
    """Two pages name the same descriptor at 200 (payload 240); each page checks it anew."""
    data = c8(2)
    page(data, 0x50, 1, 200, 0, 1)
    page(data, 0x50, 2, 200, 0, 1)
    image(data, 200, 0, 240, 2)
    reader = open_c8(data)
    first = reader.next_page()
    record = reader.next_image()
    assert first is not None and record is not None
    assert (first.page_number, record.image_number) == (1, 1)
    second = reader.next_page()
    assert second is not None and second.page_number == 2
    later = reader.next_image()
    assert later is not None
    assert (later.page_number, later.descriptor_offset, later.payload.offset) == (2, 200, 240)


def test_disjoint_out_of_order_page_intervals_are_accepted():
    """Page 1's text ends at 400 and page 2's at 200; each chain is independent."""
    data = c8(2)
    page(data, 0x50, 1, 400, 0, 1)
    page(data, 0x50, 2, 200, 0, 1)
    image(data, 400, 0, 440, 2)
    image(data, 200, 1, 240, 2)
    reader = open_c8(data)
    first = reader.next_page()
    first_image = reader.next_image()
    assert first is not None and first_image is not None
    assert (first.page_number, first_image.payload.offset) == (1, 440)
    second = reader.next_page()
    assert second is not None and second.page_number == 2
    later = reader.next_image()
    assert later is not None
    assert (later.page_number, later.record_type, later.payload.offset) == (2, 1, 240)


def test_type0_handoff_keeps_outer_type_and_full_dib_span():
    """A type-0 descriptor at 180 names payload 256..307 (51 bytes); the span covers the
    48-byte DIB wrapper and the three coded bytes, and the decoder yields one row 80 00 00 00."""
    data = c8(1)
    page(data, 0x50, 1, 180, 0, 1)
    image(data, 180, 0, 256, 51)
    dib = memoryview(data)[256:304]
    dib[0:4] = (40).to_bytes(4, "little")
    dib[4:8] = (1).to_bytes(4, "little")
    dib[8:12] = (1).to_bytes(4, "little")
    dib[12:14] = (1).to_bytes(2, "little")
    dib[14:16] = (1).to_bytes(2, "little")
    dib[40:43] = b"\xff\xff\xff"
    data[304:307] = b"\x00\x00\x00"
    reader = open_c8(data)
    reader.next_page()
    record = reader.next_image()
    assert record is not None
    span = record.type0_span()
    assert span is not None
    assert (span.record_type, span.offset, span.length) == (0, 256, 51)
    payload = read_payload(reader.source, span.offset, span.length, Limits(), NEVER)
    result = decode_type0(payload.data, image_offset=span.offset, record_type=span.record_type)
    # Hand-derived for T.82 state 0 (Qe 0x5A1D): a zero code register is
    # an MPS zero control, then an exchanged-LPS one pixel.
    assert result.rows == [b"\x80\x00\x00\x00"]


def test_signatures_markers_and_header_counts_are_located():
    """[1,2,3,4] -> 'signature' at 0; 'HN\0\0bad!' -> 'HN marker' at 4; page counts 0 and -1
    -> 'page count' at 8; two pages with max_pages 1 -> limit 'pages' 1, attempted 2."""
    limits = Limits()
    for raw, field, offset in [
        (bytes([1, 2, 3, 4]), "signature", 0),
        (b"HN\x00\x00bad!", "HN marker", 4),
    ]:
        error = open_error(raw, limits)
        assert (field_of(error), error.offset) == (field, offset)
        assert error.kind is ErrorKind.UNSUPPORTED_FORMAT
    for count in [0, -1]:
        error = open_error(c8(count), limits)
        assert (field_of(error), error.offset) == ("page count", 8)
    error = open_error(c8(2), Limits(max_pages=1))
    assert isinstance(error, LimitExceededError)
    assert (error.resource, error.limit, error.attempted) == ("pages", 1, 2)


def test_outline_count_negative_and_checked_index_arithmetic():
    """Outline count -1 -> 'outline count' at 0x158; i32::MAX -> 'page index' for
    0x15C + i32::MAX * 308 = 661424963624 bytes, far beyond the source.

    As in the reference, that Truncated error is located at the index start,
    past the end of the source: a location keeps the offset of the field it
    names.  The expected and available counts are those of `checked_span`.
    """
    limits = Limits()
    data, _ = hn(Variant.HN_A, 1, -1)
    error = open_error(data, limits)
    assert (field_of(error), error.offset) == ("outline count", 0x158)
    put_i32(data, 0x158, 2**31 - 1)
    error = open_error(data, limits)
    assert field_of(error) == "page index"
    assert isinstance(error, TruncatedError)
    assert error.offset == 0x15C + (2**31 - 1) * 308 == 661424963624
    assert error.offset > len(data) == 1200
    assert error.expected == 20 and error.available == 0


def test_a_header_field_past_a_truncated_source_is_located_at_its_own_offset():
    """A C8 source cut at 5 bytes reports "page count" at 0x08, past the end of the input.

    `Location::at` keeps the offset of the field it names (hnc8.rs:224-271) and
    `checked_span` raises there (hnc8.rs:278-291): the Truncated error expects the
    four bytes of the count, finds none and is located on the C8 variant without a
    page or image.  The offset lies past the end of the input, which tells a
    corrupt header from an incomplete download.  A location keeps any offset, at
    construction and through `at()`.
    """
    error = open_error(c8(1)[:5], Limits())
    assert (field_of(error), error.offset, variant_of(error)) == (
        "page count",
        0x08,
        Variant.C8,
    )
    assert isinstance(error, TruncatedError)
    assert (error.kind, error.reason, error.expected, error.available) == (
        ErrorKind.TRUNCATED,
        "page count",
        4,
        0,
    )
    assert (page_image(error), error.context) == ((None, None), Hnc8Context(variant="C8"))
    assert Location(None, 5, None, None).at(0x08).offset == 0x08
    assert Location(None, 120, None, None).at(130).offset == 130
    assert Location(None, 0, None, None).at(2**64 - 1).offset == 2**64 - 1


def test_negative_and_out_of_source_page_fields_fail_even_without_images():
    """Row fields (text, length, images) -> field and offset, all located on page 1:
    (-1,0,0) -> 'text offset' 0x50; (200,-1,0) -> 'text length' 0x54; (200,0,-1) ->
    'image count' 0x58; (2000,0,0) and (1000,100,0) -> 'text span' 0x50."""
    for text, length, count, field, offset in [
        (-1, 0, 0, "text offset", 0x50),
        (200, -1, 0, "text length", 0x54),
        (200, 0, -1, "image count", 0x58),
        (2000, 0, 0, "text span", 0x50),
        (1000, 100, 0, "text span", 0x50),
    ]:
        data = c8(1)
        page(data, 0x50, 1, text, length, count)
        error = page_error(data)
        assert (field_of(error), error.offset, page_image(error)[0]) == (field, offset, 1)


def test_image_span_allocation_limit_is_located():
    """A 4-byte payload with max_allocation_bytes 3 -> limit 'image span bytes' 3/4 at
    211 (= 203 + 8), page 1 image 1."""
    data = c8(2)
    page(data, 0x50, 1, 200, 3, 1)
    page(data, 0x50, 2, 300, 0, 1)
    image(data, 203, 0, 240, 4)
    image(data, 300, 0, 340, 4)
    reader = open_c8(data, Limits(io_chunk_bytes=3, max_allocation_bytes=3))
    reader.next_page()
    with pytest.raises(LimitExceededError) as rejected:
        reader.next_image()
    error = rejected.value
    assert (page_image(error), error.offset) == ((1, 1), 211)
    assert (error.resource, error.limit, error.attempted) == ("image span bytes", 3, 4)


def test_malformed_descriptors_are_located_and_poison_normal_cursor():
    """(kind, offset, length) -> field and offset, image 1:
    (-1,240,2) and (4,240,2) -> 'image type' 200; (0,-1,2), (0,205,2) and (0,40,2) ->
    'image offset' 204; (0,240,-1) and (0,240,0) -> 'image length' 208; (0,1010,30) ->
    'image payload' 204."""
    for kind, offset, length, field, error_offset in [
        (-1, 240, 2, "image type", 200),
        (4, 240, 2, "image type", 200),
        (0, -1, 2, "image offset", 204),
        (0, 240, -1, "image length", 208),
        (0, 240, 0, "image length", 208),
        (0, 205, 2, "image offset", 204),
        (0, 1010, 30, "image payload", 204),
        (0, 40, 2, "image offset", 204),
    ]:
        data = c8(1)
        page(data, 0x50, 1, 200, 0, 1)
        image(data, 200, kind, offset, length)
        error = error_after_page(data)
        assert (field_of(error), error.offset, page_image(error)[1]) == (field, error_offset, 1)


def test_unknown_positive_type_is_refused_before_unmeasured_trailing_fields():
    """Type 4 with offset -1 and length -1: 'image type' is refused first (unsupported)."""
    data = c8(1)
    page(data, 0x50, 1, 200, 0, 1)
    image(data, 200, 4, -1, -1)
    error = error_after_page(data)
    assert (field_of(error), kind_name(error), error.offset) == ("image type", "unsupported", 200)
    assert error.kind is ErrorKind.UNSUPPORTED_FORMAT
    assert error.reason == "image type"


def test_descriptor_payload_chain_cannot_regress_on_later_image():
    """Descriptor 2 at 242 names payload 241 inside descriptor 1's payload.

    The error is 'image offset' at 246.
    """
    data = c8(1)
    page(data, 0x50, 1, 200, 0, 2)
    image(data, 200, 0, 240, 2)
    # Descriptor 2 starts at previous payload end, 242. Its payload would
    # regress into descriptor 1's payload if accepted.
    image(data, 242, 1, 241, 3)
    reader = open_c8(data)
    reader.next_page()
    first = reader.next_image()
    assert first is not None and first.descriptor_offset == 200
    with pytest.raises(Caj2pdfError) as rejected:
        reader.next_image()
    error = rejected.value
    assert (field_of(error), error.offset, page_image(error)[1]) == ("image offset", 246, 2)


def test_protected_descriptor_and_payload_ranges_are_rejected():
    """A text span of 0..90 would start the descriptor inside the page index: 'image descriptor';
    a payload at 10 inside the header: 'image offset'."""
    data = c8(1)
    page(data, 0x50, 1, 0, 90, 1)
    assert field_of(error_after_page(data)) == "image descriptor"
    data = c8(1)
    page(data, 0x50, 1, 200, 0, 1)
    image(data, 200, 0, 10, 2)
    assert field_of(error_after_page(data)) == "image offset"


def test_incomplete_page_cannot_silently_drop_images():
    """With an unread image, next_page is refused; next_image still reads it; then None."""
    data = c8(1)
    page(data, 0x50, 1, 200, 0, 1)
    image(data, 200, 0, 240, 2)
    reader = open_c8(data)
    reader.next_page()
    with pytest.raises(Caj2pdfError) as rejected:
        reader.next_page()
    assert (rejected.value.kind, rejected.value.reason) == (
        ErrorKind.MALFORMED,
        "page has unread image records",
    )
    record = reader.next_image()
    assert record is not None and record.page_number == 1
    assert reader.next_page() is None


def test_truncation_and_disrupted_reads_are_located():
    """c8(1) truncated to 0/4/0x50 -> 'signature'/'page count'/'page index'; HN-B to 6 ->
    'HN marker' 4; HN-A to 0x15A -> 'outline count' 0x158; descriptor/payload truncations
    to 200/207/241 -> 'image descriptor'/'image descriptor'/'image payload'; an over-reporting
    source -> 'source reported more bytes than requested' at 0; a zero source -> Truncated."""
    limits = Limits()
    for size, field in [(0, "signature"), (4, "page count"), (0x50, "page index")]:
        data = c8(1)[:size]
        assert field_of(open_error(data, limits)) == field
    data, _ = hn(Variant.HN_B, 1, 0)
    error = open_error(data[:6], limits)
    assert (field_of(error), error.offset) == ("HN marker", 4)
    data, _ = hn(Variant.HN_A, 1, 0)
    error = open_error(data[:0x15A], limits)
    assert (field_of(error), error.offset) == ("outline count", 0x158)
    data = c8(1)
    page(data, 0x50, 1, 200, 0, 1)
    image(data, 200, 0, 240, 2)
    for size, field in [
        (200, "image descriptor"),
        (207, "image descriptor"),
        (241, "image payload"),
    ]:
        reader = open_c8(data[:size])
        # Zero-length text may end at EOF; each case fails at a later boundary.
        reader.next_page()
        with pytest.raises(Caj2pdfError) as rejected:
            reader.next_image()
        assert field_of(rejected.value) == field
    source = Source(bytes(c8(1)))
    source.overreport = True
    with pytest.raises(Caj2pdfError) as rejected:
        Hnc8Reader.open(source, limits, NEVER)
    error = rejected.value
    assert (error.reason, error.offset, error.kind) == (
        "source reported more bytes than requested",
        0,
        ErrorKind.MALFORMED,
    )
    source = Source(bytes(c8(1)))
    source.zero = True
    with pytest.raises(Caj2pdfError) as rejected:
        Hnc8Reader.open(source, limits, NEVER)
    assert isinstance(rejected.value, TruncatedError)
    data = c8(1)
    page(data, 0x50, 1, 200, 0, 1)
    image(data, 200, 0, 240, 2)
    source = Source(bytes(data))
    reader = Hnc8Reader.open(source, limits, NEVER)
    source.overreport = True
    with pytest.raises(Caj2pdfError) as rejected:
        reader.next_page()
    error = rejected.value
    assert (error.reason, page_image(error)[0]) == ("source reported more bytes than requested", 1)


def test_configured_source_size_and_cancellation_are_checked():
    """max_input_bytes 100 -> limit 'source bytes' before any read (reads == 0); a flag set
    after next_page cancels next_image; cleared, next_image reads record type 0."""
    data = c8(1)
    page(data, 0x50, 1, 200, 0, 1)
    image(data, 200, 0, 240, 2)
    source = Source(bytes(data))
    with pytest.raises(LimitExceededError) as rejected:
        Hnc8Reader.open(source, Limits(max_input_bytes=100), NEVER)
    assert rejected.value.resource == "source bytes"
    assert source.reads == 0
    source = Source(bytes(data))
    flag = Flag.new(False)
    reader = Hnc8Reader.open(source, Limits(), flag)
    reader.next_page()
    flag.set(True)
    with pytest.raises(Caj2pdfError) as cancelled_error:
        reader.next_image()
    assert cancelled_error.value.kind is ErrorKind.CANCELLED
    flag.set(False)
    record = reader.next_image()
    assert record is not None and record.record_type == 0


def test_fixed_seed_mutations_terminate_under_fixed_record_budget():
    """128 xorshift mutations of a two-page template; every run finishes within 200 reads."""
    template = c8(2)
    page(template, 0x50, 1, 200, 0, 1)
    page(template, 0x50, 2, 300, 0, 1)
    image(template, 200, 0, 240, 2)
    image(template, 300, 1, 340, 2)
    state = 0x5EED1234
    for _ in range(128):
        data = bytearray(template)
        state ^= (state << 13) & 0xFFFFFFFF
        state &= 0xFFFFFFFF
        state ^= state >> 17
        state ^= (state << 5) & 0xFFFFFFFF
        state &= 0xFFFFFFFF
        positions = [8, 0x50, 0x54, 0x58, 0x64, 0x68, 0x6C, 200, 204, 208, 300, 304, 308]
        at = positions[state % len(positions)]
        data[at] ^= (state >> 8) & 0xFF
        source = Source(bytes(data))
        limits = Limits(max_pages=4, io_chunk_bytes=4)
        try:
            reader = Hnc8Reader.open(source, limits, NEVER)
        except Caj2pdfError:
            assert source.reads <= 200, "mutation exceeded fixed work budget"
            continue
        for _ in range(4):
            try:
                visited = reader.next_page()
            except Caj2pdfError:
                break
            if visited is None:
                break
            for _ in range(min(visited.image_count, 4)):
                try:
                    reader.next_image()
                except Caj2pdfError:
                    break
        assert source.reads <= 200, "mutation exceeded fixed work budget"


def test_public_error_contract_preserves_variant_location_field_and_cause():
    """Display names, kind words and locations: 'HN/C8 C8 at byte 8', 'HN/C8 at byte 0',
    'page 1', ': maximum 1, attempted 2', 'cancelled', 'no current page', 'page 1, image 1'."""
    assert Variant.C8.as_str() == "C8"
    assert Variant.HN_A.as_str() == "HN-A"
    assert Variant.HN_B.as_str() == "HN-B"
    limits = Limits()
    malformed = open_error(c8(0), limits)
    assert (field_of(malformed), kind_name(malformed)) == ("page count", "malformed")
    assert "HN/C8 C8 at byte 8" in str(malformed)
    assert malformed.__cause__ is None

    unsupported_error = open_error(bytes([0xFF] * 4), limits)
    assert (field_of(unsupported_error), kind_name(unsupported_error)) == (
        "signature",
        "unsupported",
    )
    assert "HN/C8 at byte 0" in str(unsupported_error)

    source = Source(bytes(c8(1)))
    source.overreport = True
    with pytest.raises(Caj2pdfError) as rejected:
        Hnc8Reader.open(source, limits, NEVER)
    source_error = rejected.value
    assert (source_error.reason, kind_name(source_error)) == (
        "source reported more bytes than requested",
        "malformed",
    )
    assert "HN/C8 at byte 0" in str(source_error)
    assert source_error.__cause__ is None

    data = c8(1)
    page(data, 0x50, 1, 1000, 100, 0)
    truncated_error = page_error(data)
    assert (field_of(truncated_error), kind_name(truncated_error)) == ("text span", "truncated")
    assert "page 1" in str(truncated_error)

    limited = open_error(c8(2), Limits(max_pages=1))
    assert (field_of(limited), kind_name(limited)) == ("pages", "limit")
    assert str(limited).endswith(": maximum 1, attempted 2")

    flag = Flag.new(True)
    with pytest.raises(Caj2pdfError) as rejected:
        Hnc8Reader.open(Source(bytes(c8(1))), limits, flag)
    cancelled_error = rejected.value
    assert kind_name(cancelled_error) == "cancelled"
    assert "cancelled" in str(cancelled_error)

    data = c8(1)
    page(data, 0x50, 1, 200, 0, 1)
    image(data, 200, 0, 240, 2)
    source = Source(bytes(data))
    reader = Hnc8Reader.open(source, limits, NEVER)
    with pytest.raises(Caj2pdfError) as rejected:
        reader.next_image()
    no_page = rejected.value
    assert (no_page.reason, kind_name(no_page)) == ("no current page", "malformed")
    assert "no current page" in str(no_page)
    reader.next_page()
    with pytest.raises(Caj2pdfError) as rejected:
        reader.next_page()
    incomplete = rejected.value
    assert (incomplete.reason, kind_name(incomplete)) == (
        "page has unread image records",
        "malformed",
    )
    assert (page_image(incomplete), incomplete.offset) == ((1, 1), 200)
    assert "page 1, image 1" in str(incomplete)
    source.overreport = True
    with pytest.raises(Caj2pdfError) as rejected:
        reader.next_image()
    source_failure = rejected.value
    assert (source_failure.reason, kind_name(source_failure)) == (
        "source reported more bytes than requested",
        "malformed",
    )
    assert page_image(source_failure)[0] is not None


def test_independent_page_probe_can_report_later_errors_without_recovery():
    """Page 1 has a negative image count; probe_at_page(2) reads page 2 and its image;
    probe_at_page(0) and probe_at_page(3) -> 'page number'."""
    data = c8(2)
    page(data, 0x50, 1, 200, 0, -1)
    page(data, 0x50, 2, 300, 0, 1)
    image(data, 300, 0, 340, 2)
    limits = Limits()
    with pytest.raises(Caj2pdfError) as rejected:
        reader = open_c8(data, limits)
        reader.next_page()
    assert page_image(rejected.value)[0] == 1
    probe = Hnc8Reader.probe_at_page(Source(bytes(data)), limits, NEVER, 2)
    first = probe.next_page()
    record = probe.next_image()
    assert first is not None and first.page_number == 2
    assert record is not None and record.page_number == 2
    assert probe.next_image() is None
    for page_number in [0, 3]:
        with pytest.raises(Caj2pdfError) as rejected:
            Hnc8Reader.probe_at_page(Source(bytes(data)), limits, NEVER, page_number)
        error = rejected.value
        assert (field_of(error), kind_name(error)) == ("page number", "malformed")


def test_invalid_shared_limits_are_reported_as_a_located_error():
    """io_chunk_bytes 0 -> Malformed 'I/O chunk size must be nonzero', variant None, offset 0,
    context Hnc8, no read."""
    source = Source(bytes(c8(1)))
    with pytest.raises(Caj2pdfError) as rejected:
        Hnc8Reader.open(source, Limits(io_chunk_bytes=0), NEVER)
    error = rejected.value
    assert (variant_of(error), error.offset) == (None, 0)
    assert (error.reason, kind_name(error)) == ("I/O chunk size must be nonzero", "malformed")
    assert isinstance(error.context, Hnc8Context)
    assert source.reads == 0


def test_cancellation_inside_a_fixed_read_and_before_a_page_row_is_located():
    """Poll 2 (inside the signature read) cancels open at variant None, offset 0, reads 0;
    a flag set after open cancels next_page at C8, 0x50, page 1 and does not poison the cursor."""
    limits = Limits()
    source = Source(bytes(c8(1)))
    cancellation = Flag(2)
    with pytest.raises(Caj2pdfError) as rejected:
        Hnc8Reader.open(source, limits, cancellation)
    error = rejected.value
    assert error.kind is ErrorKind.CANCELLED
    assert (variant_of(error), error.offset) == (None, 0)
    assert source.reads == 0

    data = c8(1)
    page(data, 0x50, 1, 200, 0, 0)
    source = Source(bytes(data))
    flag = Flag.new(False)
    reader = Hnc8Reader.open(source, limits, flag)
    flag.set(True)
    with pytest.raises(Caj2pdfError) as rejected:
        reader.next_page()
    error = rejected.value
    assert error.kind is ErrorKind.CANCELLED
    assert (variant_of(error), error.offset, page_image(error)[0]) == (Variant.C8, 0x50, 1)
    # Cancellation before the row read does not poison the cursor.
    flag.set(False)
    visited = reader.next_page()
    assert visited is not None and (visited.page_number, visited.image_count) == (1, 0)


def test_native_origin_preserves_unsigned_c8_and_hnb_words():
    """Origins [4652, 4274] and [0, 65535] at 28 (C8) or 164 (HN): kept for C8/HN-B, None for HN-A;
    c8(1) truncated to 28..31 -> 'native coordinate origin' at 28."""
    limits = Limits()
    for variant in [Variant.C8, Variant.HN_A, Variant.HN_B]:
        for origin in [(4652, 4274), (0, 65535)]:
            data = c8(1) if variant is Variant.C8 else hn(variant, 1, 0)[0]
            offset = 28 if variant is Variant.C8 else 164
            data[offset : offset + 2] = origin[0].to_bytes(2, "little")
            data[offset + 2 : offset + 4] = origin[1].to_bytes(2, "little")
            source = Source(bytes(data))
            source.max_read = 1
            reader = Hnc8Reader.open(source, limits, NEVER)
            expected = origin if variant is not Variant.HN_A else None
            assert reader.header.native_origin == expected
            assert source.largest_request <= 4
    for length in range(28, 32):
        error = open_error(c8(1)[:length], limits)
        assert (variant_of(error), error.offset) == (Variant.C8, 28)
        assert field_of(error) == "native coordinate origin"


def test_declared_page_extents_use_variant_offsets_and_bounded_reads():
    """Bytes 23 81 67 45 at 32 (C8) or 168 (HN) -> page_size (0x8123, 0x4567); truncation to
    35 (C8) or 171 (HN) -> 'page dimensions'."""
    limits = Limits()
    for variant in [Variant.C8, Variant.HN_A, Variant.HN_B]:
        data, offset = (c8(1), 32) if variant is Variant.C8 else (hn(variant, 1, 0)[0], 168)
        data[offset : offset + 4] = bytes([0x23, 0x81, 0x67, 0x45])
        source = Source(bytes(data))
        source.max_read = 1
        reader = Hnc8Reader.open(source, limits, NEVER)
        assert reader.header.page_size == (0x8123, 0x4567)
    for data, offset in [
        (c8(1), 32),
        (hn(Variant.HN_A, 1, 0)[0], 168),
        (hn(Variant.HN_B, 1, 0)[0], 168),
    ]:
        error = open_error(data[: offset + 3], limits)
        assert field_of(error) == "page dimensions"


def test_compact_hnb_uses_explicit_layout_marker_and_checked_twelve_byte_rows():
    """compact_hnb(): index length 24; rows at 216 and 228 with text (240,292) and (532,148),
    no images, unknown all zero; probe_at_page(2) reads text at 532."""
    limits = Limits()
    for short in [1, 3, 2**64 - 1]:
        source = Source(bytes(compact_hnb()))
        source.max_read = short
        reader = Hnc8Reader.open(source, limits, NEVER)
        assert reader.header.page_index.length == 24
        assert reader.page_row_bytes == COMPACT_PAGE_ROW_BYTES
        for number, offset, length in [(1, 240, 292), (2, 532, 148)]:
            visited = reader.next_page()
            assert visited is not None
            assert visited.page_number == number
            assert visited.row_offset == 216 + (number - 1) * 12
            assert (visited.text.offset, visited.text.length) == (offset, length)
            assert visited.image_count == 0
            assert visited.unknown == bytes(10)
            assert reader.next_image() is None
        assert reader.next_page() is None
    reader = Hnc8Reader.probe_at_page(Source(bytes(compact_hnb())), limits, NEVER, 2)
    visited = reader.next_page()
    assert visited is not None and visited.text.offset == 532


def test_compact_hnb_does_not_guess_unknown_fields_or_retry_other_layouts():
    """(at, value) -> error offset: (0x88,1) -> 0x88; (224,1) -> 224; (224,65536) -> 224;
    (216,239) -> 216; (220,1000) -> 216.  Layout 0xC8 over compact text bytes with a negative
    length opens (index length 40) and fails on the second row."""
    limits = Limits()
    for at, value, expected in [
        (0x88, 1, 0x88),
        (224, 1, 224),
        (224, 65536, 224),
        (216, 239, 216),
        (220, 1000, 216),
    ]:
        data = compact_hnb()
        put_i32(data, at, value)
        with pytest.raises(Caj2pdfError) as rejected:
            reader = Hnc8Reader.open(Source(bytes(data)), limits, NEVER)
            reader.next_page()
        assert rejected.value.offset == expected
    # A malformed 20-byte row must not trigger retry as a valid 12-byte index.
    data = compact_hnb()
    put_i32(data, 0x88, 0xC8)
    # Text bytes for the compact layout, but a negative length in a 20-byte row.
    put_i32(data, 240, -1)
    reader = open_c8(data, limits)
    assert reader.header.page_index.length == 40
    reader.next_page()
    with pytest.raises(Caj2pdfError):
        reader.next_page()


def test_compact_hnb_index_truncation_budgets_and_cancellation_remain_bounded():
    """Truncation to 216..239 -> 'page index' at 216; a flag set after the first page cancels
    the next next_page."""
    limits = Limits()
    for length in range(216, 240):
        error = open_error(compact_hnb()[:length], limits)
        assert error.offset == 216
    source = Source(bytes(compact_hnb()))
    cancel = Flag.new(False)
    reader = Hnc8Reader.open(source, limits, cancel)
    reader.next_page()
    cancel.set(True)
    with pytest.raises(Caj2pdfError) as rejected:
        reader.next_page()
    assert rejected.value.kind is ErrorKind.CANCELLED


def test_native_modes_preserve_raw_values_without_assuming_character_semantics():
    """Modes 0, 2 and u32::MAX at 12 (C8) or 148 (HN): kept for C8/HN-B, None for HN-A;
    c8(1) truncated to 12..15 -> 'native mode' at 12."""
    limits = Limits()
    for variant in [Variant.C8, Variant.HN_A, Variant.HN_B]:
        for mode in [0, 2, 0xFFFFFFFF]:
            data, offset = (c8(1), 12) if variant is Variant.C8 else (hn(variant, 1, 0)[0], 148)
            data[offset : offset + 4] = mode.to_bytes(4, "little")
            source = Source(bytes(data))
            source.max_read = 1
            reader = Hnc8Reader.open(source, limits, NEVER)
            assert reader.header.native_mode == (None if variant is Variant.HN_A else mode)
            assert source.largest_request <= 4
    for length in range(12, 16):
        error = open_error(c8(1)[:length], limits)
        assert (error.offset, field_of(error)) == (12, "native mode")



# --- Added by the review of stage 1: what the Rust type system or the ported tests leave open ---


def test_page_numbers_outside_u32_are_located_like_page_zero() -> None:
    """probe_at_page with -1, -2^31, -2^64, 2^32, 2^40 and 2^64 on c8(2).

    `start_page` is a u32 in Rust (hnc8.rs:384, 565), so these values never reach the
    reader there.  Expected here: each one is the located Malformed `page number` error
    at the page index (0x50), like page 0, never a page row read from the header
    bytes and never an unlocated ValueError.
    """
    for start_page in [-1, -(2**31), -(2**64), 2**32, 2**40, 2**64]:
        with pytest.raises(Caj2pdfError) as rejected:
            Hnc8Reader.probe_at_page(Source(bytes(c8(2))), Limits(), NEVER, start_page)
        error = rejected.value
        assert (field_of(error), kind_name(error), error.offset, variant_of(error)) == (
            "page number",
            "malformed",
            0x50,
            Variant.C8,
        ), start_page


def test_page_count_equal_to_the_limit_is_admitted() -> None:
    """c8(1) with max_pages 1 opens and reads its page; c8(2) with max_pages 1 is the limit.

    The comparison is a strict `>` (hnc8.rs:417-423): a document of exactly `max_pages`
    pages is admitted.
    """
    data = c8(1)
    page(data, 0x50, 1, 200, 0, 0)
    reader = open_c8(data, Limits(max_pages=1))
    visited = reader.next_page()
    assert visited is not None and visited.page_number == 1
    assert reader.next_page() is None
    error = open_error(c8(2), Limits(max_pages=1))
    assert isinstance(error, LimitExceededError)
    assert (error.resource, error.limit, error.attempted) == ("pages", 1, 2)


def test_header_reads_keep_the_rust_order() -> None:
    """HN-A cut between the page dimensions and the outline count, and HN-B cut between the
    layout word and the page count.

    HN-A reads its outline count (0x158) only after the page dimensions (0xA8..0xAC),
    which follow the page count (hnc8.rs:452-535): a cut at 0xA8..0xAB names `page
    dimensions` at 0xA8, never `outline count`; a cut at 0xAC..0x157, past the
    dimensions, names `outline count` at 0x158.  HN-B reads its layout word (0x88)
    only after the page count (0x90) and the other header fields (hnc8.rs:536-553): a
    cut at 0x88..0x8F names `page count` at 0x90, never the layout.

    A field past the end of the truncated source is located at its own offset
    (0x158, 0x90), as in the reference.  Every error is a Truncated one that
    expects the four bytes of the field; the available count is what precedes
    the field, at most the bytes of the cut.
    """
    for variant, lengths, field, offset in [
        (Variant.HN_A, [0xA8, 0xA9, 0xAA, 0xAB], "page dimensions", 0xA8),
        (Variant.HN_A, [0xAC, 0x100, 0x157], "outline count", 0x158),
        (Variant.HN_B, [0x88, 0x89, 0x8B, 0x8F], "page count", 0x90),
    ]:
        for length in lengths:
            data, _ = hn(variant, 1, 0)
            error = open_error(data[:length], Limits())
            assert (field_of(error), error.offset, variant_of(error)) == (
                field,
                offset,
                variant,
            ), length
            assert isinstance(error, TruncatedError), length
            assert (error.reason, error.expected) == (field, 4), length
            assert error.available == max(0, length - offset), length


def test_a_cancelled_cursor_past_the_last_page_ends_quietly() -> None:
    """A flag set after the only page of c8(1): the next `next_page` returns `None`.

    The exhaustion check precedes the cancellation check (hnc8.rs:611-616), so a
    cancelled cursor that has passed the last page ends with `None`, not Cancelled.
    """
    data = c8(1)
    page(data, 0x50, 1, 200, 0, 0)
    flag = Flag.new(False)
    reader = Hnc8Reader.open(Source(bytes(data)), Limits(), flag)
    assert reader.next_page() is not None
    flag.set(True)
    assert reader.next_page() is None
    # Within the pages, the same flag still cancels the next row.
    second_flag = Flag.new(False)
    second = Hnc8Reader.open(Source(bytes(c8(2))), Limits(), second_flag)
    assert second.next_page() is not None
    second_flag.set(True)
    with pytest.raises(Caj2pdfError) as rejected:
        second.next_page()
    assert rejected.value.kind is ErrorKind.CANCELLED


class CarryingSource:
    """A source of a declared size whose every read fails with a carried core error."""

    def __init__(self, size: int, error: OSError) -> None:
        self._size = size
        self._error = error

    def size(self) -> int:
        return self._size

    def read_at(self, offset: int, length: int) -> bytes:
        raise self._error


def test_locate_keeps_the_location_of_an_already_located_error() -> None:
    """hnc8.rs:256-258 with error.rs:198-209 and error.rs:345-352: a carried core error
    keeps its own offset and context; only an unlocated one takes the reader's."""
    loc = Location(Variant.C8, 10, None, None)
    carried = to_os_error(malformed(77, "injected").in_caj(3))
    with pytest.raises(Caj2pdfError) as rejected:
        read_fixed(CarryingSource(100, carried), Limits(), NEVER, 10, 4, loc, "signature")
    error = rejected.value
    assert (error.offset, error.reason, error.context) == (77, "injected", CajContext(3))
    unlocated = to_os_error(invalid("injected"))
    with pytest.raises(Caj2pdfError) as rejected:
        read_fixed(CarryingSource(100, unlocated), Limits(), NEVER, 10, 4, loc, "signature")
    error = rejected.value
    assert (error.offset, error.reason) == (10, "injected")
    assert error.context == Hnc8Context(variant="C8")


def test_a_truncated_span_reports_the_bytes_available_before_its_offset() -> None:
    """hnc8.rs:278-291: the available count is source_size.saturating_sub(offset), not
    the bytes the span is missing; the error is at the location, not at the span."""
    loc = Location(Variant.C8, 0, None, None)
    with pytest.raises(TruncatedError) as short:
        checked_span(100, 60, 50, loc, "page index")
    assert (short.value.offset, short.value.expected, short.value.available) == (0, 50, 40)
    assert short.value.reason == "page index"
    # A location keeps any offset: the span's start is named although the source ends at 100.
    with pytest.raises(TruncatedError) as beyond:
        checked_span(100, 120, 50, loc.at(120), "page index")
    assert (beyond.value.offset, beyond.value.available) == (120, 0)


def test_the_image_payload_limit_admits_a_payload_of_exactly_the_limit() -> None:
    """hnc8.rs:746-755: payload_length > max_allocation_bytes refuses only a longer
    payload; the error names the length field of the descriptor."""
    data = c8(1)
    page(data, 0x50, 1, 0x64, 3, 1)
    descriptor = 0x64 + 3
    image(data, descriptor, 2, descriptor + 12, 4)
    reader = open_c8(data, Limits(io_chunk_bytes=1, max_allocation_bytes=4))
    assert reader.next_page() is not None
    record = reader.next_image()
    assert record is not None and record.payload == Span(descriptor + 12, 4)
    reader = open_c8(data, Limits(io_chunk_bytes=1, max_allocation_bytes=3))
    assert reader.next_page() is not None
    with pytest.raises(LimitExceededError) as oversized:
        reader.next_image()
    assert (oversized.value.resource, oversized.value.attempted, oversized.value.offset) == (
        "image span bytes",
        4,
        descriptor + 8,
    )


def test_cancellation_before_a_page_row_and_before_an_image_descriptor_is_located() -> None:
    """hnc8.rs:614-616 and 700-702: once the page-count and unread-record checks pass,
    the cursor checks the signal before reading a row or a descriptor.  Page 2's row
    lies at 0x64, so a located error at 0x50 cannot come from the row read."""
    data = c8(2)
    page(data, 0x50, 1, 0x78, 3, 1)
    page(data, 0x50, 2, 0x78, 3, 0)
    image(data, 0x78 + 3, 2, 0x78 + 3 + 12, 4)
    flag = Flag.new(False)
    reader = Hnc8Reader.open(Source(data), Limits(), flag)
    assert reader.next_page() is not None
    assert reader.next_image() is not None
    assert reader.next_image() is None
    flag.set(True)
    with pytest.raises(Caj2pdfError) as rejected:
        reader.next_page()
    error = rejected.value
    assert (error.kind, error.offset, page_image(error)) == (ErrorKind.CANCELLED, 0x50, (2, None))
    flag.set(False)
    reader = Hnc8Reader.open(Source(data), Limits(), flag)
    assert reader.next_page() is not None
    flag.set(True)
    with pytest.raises(Caj2pdfError) as rejected:
        reader.next_image()
    error = rejected.value
    # The signal is checked before the descriptor offset is known: the location is
    # still the page index, as in hnc8.rs:696-702.
    assert (error.kind, error.offset, page_image(error)) == (
        ErrorKind.CANCELLED,
        0x50,
        (1, 1),
    )
