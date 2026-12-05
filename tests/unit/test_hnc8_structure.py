"""HN/C8 text structure inspection and the application-info tail.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/hnc8/structure/tests.rs`
(MIT licence).  Every test states its container bytes and the expected
framing, record counts and decoded lengths, or the expected error.

Fixtures: `container` builds a container of the given variant whose pages
are `(text bytes, image count)`; every image is an invented type-2
descriptor (type 2, payload just past the descriptor, length 4, `JPEG`)
that is never decoded here.  `legacy_text` is the 24-byte paired-8003 and
COMPRESSTEXT header with a declared length and a zlib frame of glyph
records; `direct_text` the 16-byte direct header with one image record
and an end record; `raw_text` uncompressed HN-A records, optionally after
the paired `8003` prefix; `native_text` four native records.
`Memory` is a source that fails every read starting in [`fail_at`, `fail_until`)
with its `fault`, and that caps each read at `max_read` bytes, as the `short`
of text/tests.rs does, so that short reads really reach the readers.
"""

from __future__ import annotations

import zlib

import pytest

from caj2pdf_py.core.error import (
    Caj2pdfError,
    ErrorKind,
    Hnc8Context,
    LimitExceededError,
    TruncatedError,
    invalid,
)
from caj2pdf_py.core.hnc8 import (
    ApplicationInfoTail,
    Hnc8Reader,
    TextFraming,
    TextStructure,
    Variant,
    application_info_tail,
    inspect_text,
    page_row_bytes,
)
from caj2pdf_py.core.iosrc import NEVER_CANCEL, CancelAfter
from caj2pdf_py.core.limits import Limits


class Memory:
    """The Rust test `Memory` (structure/tests.rs:12-31) with the `short` cap and the
    `Fault` modes of text/tests.rs: the bytes, every read starting in
    [`fail_at`, `fail_until`) failing with `fault`, and at most `max_read` bytes
    per read.  `short_reads` counts the reads cut short by that cap.  Under `zero`,
    a request that starts before `fail_at` returns the bytes up to it, as the
    `zero_at` source of hnc8_type2_jpeg.rs does."""

    def __init__(
        self,
        data: bytes,
        fail_at: int = 2**64 - 1,
        fault: str = "error",
        fail_until: int = 2**64 - 1,
    ) -> None:
        self.bytes = bytearray(data)
        self.fail_at = fail_at
        self.fault = fault
        """`error` (a failing read), `zero` (nothing returned) or `overreport`."""

        self.fail_until = fail_until
        self.max_read = 2**64 - 1
        self.short_reads = 0

    def size(self) -> int:
        return len(self.bytes)

    def read_at(self, offset: int, length: int) -> bytes:
        if self.fail_at <= offset < self.fail_until:
            if self.fault == "zero":
                return b""
            if self.fault == "overreport":
                return bytes(length + 1)
            raise invalid("synthetic read failure")
        available = max(len(self.bytes) - offset, 0)
        if self.fault == "zero" and offset < self.fail_until:
            available = min(available, max(self.fail_at - offset, 0))
        count = min(length, available, self.max_read)
        if count < min(length, available):
            self.short_reads += 1
        return bytes(self.bytes[offset : offset + count])


def put_u32(data: bytearray, at: int, value: int) -> None:
    data[at : at + 4] = int(value).to_bytes(4, "little")


def words(pairs: list[tuple[int, int]]) -> bytes:
    return b"".join(word.to_bytes(2, "little") for pair in pairs for word in pair)


def container(variant: Variant, pages: list[tuple[bytes, int]]) -> bytes:
    """A container whose pages are `(text, image count)`."""
    count_at, index = {
        Variant.C8: (0x08, 0x50),
        Variant.HN_A: (0x90, 0x15C),
        Variant.HN_B: (0x90, 0xD8),
    }[variant]
    data = bytearray(index + len(pages) * 20)
    if variant is Variant.C8:
        data[0] = 0xC8
    elif variant is Variant.HN_A:
        data[0:8] = b"HN\0\0\x90\x01\0\0"
    else:
        data[0:8] = b"HN\0\0\xc8\0\0\0"
        put_u32(data, 0x88, 0xC8)
    put_u32(data, count_at, len(pages))
    put_u32(data, count_at + 4, 2)
    for number, (text, images) in enumerate(pages):
        row = index + number * 20
        start = len(data)
        put_u32(data, row, start)
        put_u32(data, row + 4, len(text))
        data[row + 8] = images
        data += text
        for _ in range(images):
            payload = len(data) + 12
            data += (2).to_bytes(4, "little", signed=True)
            data += payload.to_bytes(4, "little", signed=True)
            data += (4).to_bytes(4, "little", signed=True)
            data += b"JPEG"
    return bytes(data)


def legacy_text(glyphs: int) -> bytes:
    """The 24-byte tagged header, `glyphs` glyph records and one image coordinate."""
    plain = bytearray([0x19] * (8 + glyphs * 16 + 4 + 28))
    for glyph in range(glyphs):
        at = 8 + glyph * 16
        for slot, tag in ((0, 0x8070), (4, 0x8071), (8, 0x8001)):
            plain[at + slot : at + slot + 2] = tag.to_bytes(2, "little")
    text = bytearray(b"\x03\x80\x07\x00\x03\x80\x09\x00COMPRESSTEXT")
    text += len(plain).to_bytes(4, "little")
    return bytes(text + zlib.compress(bytes(plain)))


def direct_text() -> bytes:
    """The 16-byte direct header with one image record and an end record (32 decoded bytes)."""
    plain = bytearray(28)
    plain[0:2] = (0x800A).to_bytes(2, "little")
    plain[4:12] = words([[10, 20], [30, 40]])
    plain += words([[0x8004, 0]])
    text = bytearray(b"COMPRESSTEXT")
    text += len(plain).to_bytes(4, "little")
    return bytes(text + zlib.compress(bytes(plain)))


def raw_text(paired: bool) -> bytes:
    """Uncompressed HN-A records for one image, optionally after the paired prefix."""
    text = bytearray(words([[0x8003, 100], [0x8003, 200]]) if paired else b"")
    text += words([[0x800A, 0], [0, 0], [80, 40], [0, 0]])
    text += bytes(12)
    text += words([[0x8004, 0]])
    return bytes(text)


def native_text() -> bytes:
    """Four native records: a y position, a style, a glyph and the end record."""
    return words([[0x8001, 60], [0x8002, 0x1084], [30, 0xA0C1], [0x8004, 40]])


Outcome = TextStructure | Caj2pdfError


def inspect(data: bytes) -> list[Outcome]:
    """Inspect every page with a fresh cursor, after reading its descriptors."""
    source = Memory(data)
    limits = Limits()
    pages = Hnc8Reader.open(source, limits, NEVER_CANCEL).header.page_count
    outcomes: list[Outcome] = []
    for number in range(1, pages + 1):
        reader = Hnc8Reader.probe_at_page(source, limits, NEVER_CANCEL, number)
        assert reader.next_page() is not None
        while reader.next_image() is not None:
            pass
        try:
            outcomes.append(inspect_text(reader))
        except Caj2pdfError as error:
            outcomes.append(error)
    return outcomes


def structure(framing: TextFraming, records: int, decoded: int | None) -> TextStructure:
    return TextStructure(framing, records, decoded)


def field_of(error: Caj2pdfError) -> str:
    return error.reason.split(": ", 1)[0]


def test_every_accepted_framing_is_named_with_counts_only() -> None:
    """(a) A C8 container of four pages: legacy text with two glyphs and one image,
    direct text with one image, native text with no image, and an empty page.
    (b) An HN-A container of raw text without and with the paired prefix, one
    image each.  (c) An HN-B container of native text.  (d) The six labels.

    Expected: (a) Legacy24 with 2 records and 72 decoded bytes, CompressText
    with 2 records and 32 decoded bytes, Native with 4 records, None with
    0 records; (b) Raw then RawPaired; (c) Native with 4 records; (d) none,
    raw, raw-paired, compresstext, legacy-24, native.
    """
    outcomes = inspect(
        container(
            Variant.C8,
            [(legacy_text(2), 1), (direct_text(), 1), (native_text(), 0), (b"", 0)],
        )
    )
    assert outcomes == [
        structure(TextFraming.LEGACY_24, 2, 8 + 32 + 4 + 28),
        structure(TextFraming.COMPRESS_TEXT, 2, 32),
        structure(TextFraming.NATIVE, 4, None),
        structure(TextFraming.NONE, 0, None),
    ]
    outcomes = inspect(container(Variant.HN_A, [(raw_text(False), 1), (raw_text(True), 1)]))
    assert all(isinstance(outcome, TextStructure) for outcome in outcomes), outcomes
    framings = [outcome.framing for outcome in outcomes if isinstance(outcome, TextStructure)]
    assert framings == [TextFraming.RAW, TextFraming.RAW_PAIRED]
    outcomes = inspect(container(Variant.HN_B, [(native_text(), 0)]))
    assert outcomes == [structure(TextFraming.NATIVE, 4, None)]
    labels = [
        TextFraming.NONE,
        TextFraming.RAW,
        TextFraming.RAW_PAIRED,
        TextFraming.COMPRESS_TEXT,
        TextFraming.LEGACY_24,
        TextFraming.NATIVE,
    ]
    assert [label.as_str() for label in labels] == [
        "none",
        "raw",
        "raw-paired",
        "compresstext",
        "legacy-24",
        "native",
    ]


def test_rejected_text_reports_the_deciding_reader_error() -> None:
    """(a) A C8 container of legacy text with one glyph whose last byte is inverted
    (an Adler-32 mismatch after an accepted header), then four bytes
    `ffff ffff` with no image.  (b) An HN-A container of eight times those
    four bytes.

    Expected: (a) the first error names `text zlib frame` (the compressed
    reader's error is not retried as native records); the second error's
    text contains `native` (C8 text without a compressed header is framed
    as native records, which reject the tag); (b) the HN-A error names
    `page text prefix`: HN-A never falls back to native records.
    """
    corrupt = bytearray(legacy_text(1))
    corrupt[-1] ^= 0xFF
    short_native = words([[0xFFFF, 0xFFFF]])
    outcomes = inspect(container(Variant.C8, [(bytes(corrupt), 1), (short_native, 0)]))
    errors = [outcome for outcome in outcomes if isinstance(outcome, Caj2pdfError)]
    assert len(errors) == 2, outcomes
    # A compressed error past the header is not retried as native records.
    assert field_of(errors[0]) == "text zlib frame"
    # A span without the compressed header is framed as native records.
    assert "native" in str(errors[1]), errors[1]
    # HN-A never falls back to native framing.
    outcome = inspect(container(Variant.HN_A, [(short_native * 8, 0)]))[-1]
    assert isinstance(outcome, Caj2pdfError), outcome
    assert field_of(outcome) == "page text prefix"


def test_inspect_text_requires_a_current_page() -> None:
    """A C8 container of one page holding `ffff ffff` with no image; the reader is
    opened, `inspect_text` is called before and after `next_page`.

    Expected: the row size is 20; the first call is a Malformed error with the
    reason `no current page` at byte 0x50; the second call still fails, in
    the native record reader that rejects the `ffff/ffff` tag.
    """
    source = Memory(container(Variant.C8, [(words([[0xFFFF, 0xFFFF]]), 0)]))
    reader = Hnc8Reader.open(source, Limits(), NEVER_CANCEL)
    assert page_row_bytes(reader) == 20
    with pytest.raises(Caj2pdfError) as raised:
        inspect_text(reader)
    assert raised.value.kind.value == "malformed"
    assert raised.value.reason == "no current page"
    assert raised.value.offset == 0x50
    assert reader.next_page() is not None
    with pytest.raises(Caj2pdfError) as raised:
        inspect_text(reader)
    assert "native" in str(raised.value)


def test_compact_hn_b_rows_are_reported() -> None:
    """An HN-B container of one empty page whose layout word at 0x88 is 0.

    Expected: 12 bytes per page-index row.
    """
    data = bytearray(container(Variant.HN_B, [(b"", 0)]))
    put_u32(data, 0x88, 0)
    reader = Hnc8Reader.open(Memory(bytes(data)), Limits(), NEVER_CANCEL)
    assert page_row_bytes(reader) == 12


def tail(trailer: bytes, fail_at: int = 2**64 - 1) -> ApplicationInfoTail | None:
    """A C8 container of one empty page (0x50 + 20 = 100 bytes) followed by `trailer`."""
    data = container(Variant.C8, [(b"", 0)]) + trailer
    reader = Hnc8Reader.open(Memory(data, fail_at), Limits(), NEVER_CANCEL)
    return application_info_tail(reader)


def test_application_info_tail_reports_presence_and_extent_only() -> None:
    """Trailers appended to a 100-byte container: `\\x01\\x02APPINFOSIGN 100`
    (17 bytes); `APPINFOSIGN 99999`; nothing; `APPINFOSIGN `;
    `APPINFOSIGN 12 `; `APPINFOSIGN x1`; `APPINFOSIGN 99999999999999999999`;
    and `APPINFOSIGN 100` behind a source that fails from 0x50.

    Expected: the first reports offset 100 and length 17 (100 + 17 - 100);
    the second offset 99999 and no length; the five defective or missing
    trailers report nothing; the failing read is an error whose reason is
    `synthetic read failure`.
    """
    size = 0x50 + 20
    trailer = b"\x01\x02APPINFOSIGN 100"
    assert tail(trailer) == ApplicationInfoTail(100, size + len(trailer) - 100)
    assert tail(trailer) is not None and tail(trailer).length == 17
    assert tail(b"APPINFOSIGN 99999") == ApplicationInfoTail(99999, None)
    for missing in [
        b"",
        b"APPINFOSIGN ",
        b"APPINFOSIGN 12 ",
        b"APPINFOSIGN x1",
        b"APPINFOSIGN 99999999999999999999",
    ]:
        assert tail(missing) is None, missing
    # Every header field precedes the page index at 0x50; the trailer does not.
    with pytest.raises(Caj2pdfError) as raised:
        tail(b"APPINFOSIGN 100", 0x50)
    assert raised.value.reason == "synthetic read failure"


def test_application_info_trailer_locates_a_marker_without_an_offset() -> None:
    """The trailer `APPINFOSIGN x1` is a trailer defect that `application_info_tail`
    reports as absent, while `application_info_trailer` itself raises it at
    the marker's offset (100, the end of the container) with the first
    trailer defect as its reason.
    """
    from caj2pdf_py.core.hnc8 import TRAILER_DEFECTS, application_info_trailer

    data = container(Variant.C8, [(b"", 0)]) + b"APPINFOSIGN x1"
    reader = Hnc8Reader.open(Memory(data), Limits(), NEVER_CANCEL)
    with pytest.raises(Caj2pdfError) as raised:
        application_info_trailer(reader)
    assert raised.value.offset == 100
    assert raised.value.reason == TRAILER_DEFECTS[0]
    assert application_info_tail(reader) is None


# --- The private page-text and native record readers behind inspect_text ---


def page_source(data: bytes, max_read: int = 2**64 - 1) -> Memory:
    """A `Memory` source whose reads return at most `max_read` bytes."""
    source = Memory(data)
    source.max_read = max_read
    return source


def text_offsets(text: bytes) -> tuple[int, int, int]:
    """The source offsets of a one-page C8 container's text, of the zlib frame inside a
    24-byte legacy header, and of the image descriptor that follows the text."""
    text_offset = 0x50 + 20
    return text_offset, text_offset + 24, text_offset + len(text)


def first_page(data: bytes, limits: Limits, source: Memory | None = None) -> Outcome:
    """Inspect the first page of `data` with a fresh cursor."""
    source = Memory(data) if source is None else source
    reader = Hnc8Reader.probe_at_page(source, limits, NEVER_CANCEL, 1)
    assert reader.next_page() is not None
    while reader.next_image() is not None:
        pass
    try:
        return inspect_text(reader)
    except Caj2pdfError as error:
        return error


def hna_region_text(regions: int) -> bytes:
    """The measured HN-A full-page JPEG frame with one placement and `regions` region
    records (text/tests.rs:172-204): a `1c80/ce80` prefix, two glyph records,
    the placement of 1500x2100, the regions and the end record."""
    plain = bytearray([0x1C, 0x80, 0, 0, 0xCE, 0x80, 0, 0])
    for _ in range(2):
        record = bytearray(16)
        for slot, tag in ((0, 0x8070), (4, 0x8071), (8, 0x8001)):
            record[slot : slot + 2] = tag.to_bytes(2, "little")
        plain += record
    for record_number in range(regions + 1):
        record = bytearray(28)
        record[0:2] = (0x800A).to_bytes(2, "little")
        coordinates = (0, 0, 1500, 2100) if record_number == 0 else (100, 200, 1800, 700)
        record[4:12] = words([[coordinates[0], coordinates[1]], [coordinates[2], coordinates[3]]])
        record[12] = regions - 1 if record_number == 0 else record_number - 1
        plain += record
    plain += bytes([4, 0x80, 0, 0])
    text = bytearray(
        b"\x03\x80" + (1500).to_bytes(2, "little") + b"\x03\x80" + (2100).to_bytes(2, "little")
    )
    text += b"COMPRESSTEXT" + len(plain).to_bytes(4, "little") + zlib.compress(bytes(plain))
    return bytes(text)


def legacy_with_declared(text: bytes, declared: int) -> bytes:
    """`legacy_text` with another declared decoded length (bytes 20..24)."""
    data = bytearray(text)
    data[20:24] = declared.to_bytes(4, "little")
    return bytes(data)


@pytest.mark.parametrize(
    "chunk", [1, 2, 3, 4, 7, 15, 16, 17, 23, 24, 25, 27, 28, 29, 31, 64, 4096, 65536]
)
@pytest.mark.parametrize("max_read", [1, 3, 2**64 - 1])
def test_chunk_boundaries_and_short_reads_do_not_change_the_framing(
    chunk: int, max_read: int
) -> None:
    """The four accepted framings, read with I/O chunks of 1 to 65536 bytes and sources
    returning at most 1, 3 or all requested bytes (text/tests.rs:299-324).

    Expected: the same structure as with default limits: legacy text of two
    glyphs is Legacy24 with 2 records and 72 decoded bytes; direct text is
    CompressText with 2 records and 32 decoded bytes; raw text is Raw with
    the image marker and the end record, and RawPaired with the two prefix
    records as well.  The cap cuts a read short exactly when it is below
    the request size, and the readers then complete the range with further reads.
    """
    limits = Limits(io_chunk_bytes=chunk)
    pages = [
        ((Variant.C8, legacy_text(2)), structure(TextFraming.LEGACY_24, 2, 72)),
        ((Variant.C8, direct_text()), structure(TextFraming.COMPRESS_TEXT, 2, 32)),
        ((Variant.HN_A, raw_text(False)), structure(TextFraming.RAW, 2, None)),
        ((Variant.HN_A, raw_text(True)), structure(TextFraming.RAW_PAIRED, 4, None)),
    ]
    for (variant, text), expected_structure in pages:
        data = container(variant, [(text, 1)])
        source = page_source(data, max_read)
        original = source.read_at
        source.largest_request = 0

        def read_at(
            offset: int, length: int, source: Memory = source, read: object = original
        ) -> bytes:
            source.largest_request = max(source.largest_request, length)
            return read(offset, length)  # type: ignore[operator]

        source.read_at = read_at  # type: ignore[method-assign]
        outcome = first_page(data, limits, source)
        assert outcome == expected_structure, (variant, chunk, max_read, outcome)
        assert source.largest_request <= chunk
        assert (source.short_reads > 0) == (max_read < chunk), (variant, chunk, max_read)


@pytest.mark.parametrize("regions", [1, 2])
@pytest.mark.parametrize("chunk", [1, 2, 3, 11, 28, 65536])
def test_hna_full_page_jpeg_regions_add_no_image_records(regions: int, chunk: int) -> None:
    """The measured HN-A frame with a placement and one or two region records, read
    with chunks of 1 to 65536 bytes and sources returning at most three bytes per
    read (text/tests.rs:216-245).

    Expected: Legacy24 with two glyph records and 100 (one region) or 128
    (two regions) decoded bytes; the reads are cut short only when the chunk
    exceeds the three-byte cap.
    """
    text = hna_region_text(regions)
    decoded = 40 + 28 * (regions + 1) + 4
    data = container(Variant.HN_A, [(text, 1)])
    source = page_source(data, 3)
    outcome = first_page(data, Limits(io_chunk_bytes=chunk), source)
    assert outcome == structure(TextFraming.LEGACY_24, 2, decoded)
    assert (source.short_reads > 0) == (chunk > 3), chunk


@pytest.mark.parametrize(
    ("fault", "kind", "field"),
    [
        ("zero", "truncated", "page text read"),
        ("overreport", "malformed", "source reported more bytes than requested"),
        ("error", "malformed", "synthetic read failure"),
    ],
)
def test_zero_overreported_and_error_reads_are_located(fault: str, kind: str, field: str) -> None:
    """A C8 page of legacy text with two glyphs whose source fails from the start of
    its text or from the start of its zlib frame (text/tests.rs:666-694).

    Expected: a source that returns nothing names `page text read` in a Truncated
    error at the failing offset, with nothing available; one that reports more bytes
    than requested, or fails, names its own reason in a Malformed error at that
    offset.  Every error is located on page 1; when the fault starts at the frame,
    the 24 header bytes before it were read first.
    """
    text = legacy_text(2)
    text_offset, frame_offset, descriptor = text_offsets(text)
    data = container(Variant.C8, [(text, 1)])
    for at in [text_offset, frame_offset]:
        source = Memory(data, fail_at=at, fault=fault, fail_until=descriptor)
        outcome = first_page(data, Limits(), source)
        assert isinstance(outcome, Caj2pdfError), (fault, at, outcome)
        assert (outcome.kind.value, field_of(outcome), outcome.offset) == (
            kind,
            field,
            at,
        ), (fault, at, outcome)
        context = outcome.context
        assert isinstance(context, Hnc8Context) and context.page == 1, outcome
        if fault == "zero":
            assert isinstance(outcome, TruncatedError) and outcome.available == 0, outcome


@pytest.mark.parametrize(
    ("limits", "expected", "available"), [(Limits(), 24, 20), (Limits(io_chunk_bytes=7), 7, 6)]
)
def test_a_read_cut_short_then_refused_is_located_after_the_bytes_received(
    limits: Limits, expected: int, available: int
) -> None:
    """A source that returns the bytes of the 24-byte header read of a legacy page up to
    twenty bytes past the text start, then nothing (text/tests.rs:666-694, the `zero`
    fault inside one request), read as one request or in 7-byte chunks.

    Expected: Truncated `page text read` at the text offset plus twenty, the bytes
    received, expecting the bytes of the failing request (24, or the 7-byte chunk) with
    20 or 6 available.
    """
    text = legacy_text(2)
    text_offset, _, descriptor = text_offsets(text)
    data = container(Variant.C8, [(text, 1)])
    source = Memory(data, fail_at=text_offset + 20, fault="zero", fail_until=descriptor)
    outcome = first_page(data, limits, source)
    assert isinstance(outcome, TruncatedError), outcome
    assert (field_of(outcome), outcome.offset, outcome.expected, outcome.available) == (
        "page text read",
        text_offset + 20,
        expected,
        available,
    )


@pytest.mark.parametrize("at", [0, 4, 8, 40, 44, 48, 68, 70, 80, 84, 96, 108, 124, 126])
def test_hna_image_records_are_checked_byte_by_byte(at: int) -> None:
    """The two-region HN-A frame with one bit flipped at each listed decoded offset:
    the prefix words, the placement marker and page size, a region marker and
    its sequence number, and the end record (text/tests.rs:247-254).

    Expected: every flip is a Malformed error.
    """
    text = hna_region_text(2)
    # Decompress, flip, recompress: the declared length stays the same.
    header, frame = text[:24], text[24:]
    plain = bytearray(zlib.decompress(frame))
    plain[at] ^= 1
    data = container(Variant.HN_A, [(header + zlib.compress(bytes(plain)), 1)])
    outcome = first_page(data, Limits())
    assert isinstance(outcome, Caj2pdfError) and outcome.kind.value == "malformed", outcome


def test_compressed_layouts_and_declared_lengths_are_strict() -> None:
    """Legacy text with the declared decoded length replaced, and frames cut or
    extended (text/tests.rs:571-666).

    Expected: 73 decoded bytes leave a glyph area that is not a multiple of
    16 (`decoded text layout: record area is not a multiple of 16`); 39 is
    too short for the image record (`too short for declared image records`);
    a frame cut before its end is `truncated stream or decoder made no
    progress`; a frame with four trailing bytes `ends differs from the
    declared compressed/decoded span`; a declared length of 56 below the
    output is `output exceeds declared length`; a zlib stream that needs a
    dictionary is `invalid stream, dictionary or checksum`.
    """
    legacy = legacy_text(2)
    cases: list[tuple[bytes, str]] = [
        (
            legacy_with_declared(legacy, 73),
            "decoded text layout: record area is not a multiple of 16",
        ),
        (
            legacy_with_declared(legacy, 39),
            "decoded text layout: too short for declared image records",
        ),
        (
            legacy_with_declared(legacy, 52),
            "decoded text layout: record area is not a multiple of 16",
        ),
        (legacy[:-4], "text zlib frame: truncated stream or decoder made no progress"),
        (
            legacy + b"\0\0\0\0",
            "text zlib frame: end differs from declared compressed/decoded span",
        ),
        (
            legacy_with_declared(legacy, 56),
            "decoded text length: output exceeds declared length",
        ),
    ]
    for text, reason in cases:
        outcome = first_page(container(Variant.C8, [(text, 1)]), Limits())
        assert isinstance(outcome, Caj2pdfError), (reason, outcome)
        assert outcome.reason == reason, (reason, outcome)
    dictionary = b"\x78\xbb\0\0" + legacy[24:]
    outcome = first_page(container(Variant.C8, [(legacy[:24] + dictionary, 1)]), Limits())
    assert isinstance(outcome, Caj2pdfError), outcome
    assert outcome.reason == "text zlib frame: invalid stream, dictionary or checksum"


def test_text_limits_refuse_work_before_unbounded_allocation() -> None:
    """Limits below the text reader's reservations (text/tests.rs:508-570).

    Expected: an allocation limit below the 128 KiB decoder reservation is
    LimitExceeded `text decoder allocation reservation` for compressed
    text; an output limit below the decoded length is `text decoded output
    bytes`; an allocation limit below the three image coordinates of a raw
    page is `text allocation bytes`; an output limit below the raw span is
    `raw text bytes`.
    """
    legacy = container(Variant.C8, [(legacy_text(2), 1)])
    raw = container(Variant.HN_A, [(raw_text(False), 3)])
    compressed_cases = [
        (
            Limits(max_allocation_bytes=131071, io_chunk_bytes=1024),
            "text decoder allocation reservation",
        ),
        (Limits(max_output_bytes=71), "text decoded output bytes"),
    ]
    for limits, resource in compressed_cases:
        outcome = first_page(legacy, limits)
        assert isinstance(outcome, LimitExceededError) and outcome.resource == resource, outcome
    for limits, resource in [
        (Limits(max_allocation_bytes=16, io_chunk_bytes=8), "text allocation bytes"),
        (Limits(max_output_bytes=31), "raw text bytes"),
    ]:
        outcome = first_page(raw, limits)
        assert isinstance(outcome, LimitExceededError) and outcome.resource == resource, outcome


def test_every_cancellation_checkpoint_returns_no_partial_structure() -> None:
    """Cancellation tripping at each of the first 80 queries of a legacy, a direct and
    a raw page (text/tests.rs:706-729).

    Expected: the outcome is either the complete structure or a Cancelled
    error (located in the container while opening, or in page 1 inside the
    text reader); no other error and no partial count.
    """
    pages = [
        container(Variant.C8, [(legacy_text(2), 1)]),
        container(Variant.C8, [(direct_text(), 1)]),
        container(Variant.HN_A, [(raw_text(True), 1)]),
    ]
    for data in pages:
        for allowed in range(80):
            source = Memory(data)
            try:
                reader = Hnc8Reader.probe_at_page(source, Limits(), CancelAfter(allowed), 1)
                reader.next_page()
                while reader.next_image() is not None:
                    pass
                outcome: Outcome = inspect_text(reader)
            except Caj2pdfError as error:
                outcome = error
            if isinstance(outcome, Caj2pdfError):
                assert outcome.kind.value == "cancelled", outcome
                context = outcome.context
                assert isinstance(context, Hnc8Context) and context.page in (None, 1), outcome


NATIVE_CASES: list[tuple[str, bytes, int, int]] = [
    # (name, text, image count, expected records)
    (
        "image",
        words([[0x800A, 0xD300], [1, 2], [3, 4], [5, 6], [7, 8], [9, 10], [11, 12]])
        + words([[0x8004, 0]]),
        1,
        2,
    ),
    ("drawing", words([[0x8010, 1], [1, 2], [3, 4]]) + words([[0x8004, 0]]), 0, 2),
    ("extended control", words([[0x81FF, 1], [0, 0]]) + words([[0x8004, 0]]), 0, 2),
    ("encoded string", words([[0x80CC, 0x0104], [0xE020, 0xE030]]) + words([[0x8004, 0]]), 0, 2),
    (
        "image reference",
        words([[0x810A, 0xD300], [1, 2], [3, 4], [0, 2], [0x4E4E, 0]]) + words([[0x8004, 0]]),
        1,
        2,
    ),
    ("glyph run", words([[0x8001, 60], [0x8002, 0x1084], [30, 0xA0C1], [0x8004, 40]]), 0, 4),
]


@pytest.mark.parametrize(
    ("name", "text", "images", "records"), NATIVE_CASES, ids=[case[0] for case in NATIVE_CASES]
)
def test_native_record_kinds_are_counted(name: str, text: bytes, images: int, records: int) -> None:
    """Each native record kind on a C8 page: a 28-byte image record (one descriptor),
    a 12-byte drawing, an 8-byte extended control, an 8-byte encoded string, an
    image reference with a two-byte name, and a glyph run.

    Expected: every record including the end record is counted, so the counts
    are 2, 2, 2, 2, 2 and 4.
    """
    outcome = first_page(container(Variant.C8, [(text, images)]), Limits())
    assert outcome == structure(TextFraming.NATIVE, records, None), name


def test_hn_b_admits_a_bare_end_and_an_implicit_glyph_style() -> None:
    """HN-B pages holding only the two-byte `8004` tag, and a glyph run whose style
    comes from the verified `8070/8071` axis pair 28/28.

    Expected: Native with one record, and Native with five records.
    """
    bare = first_page(container(Variant.HN_B, [(words([[0x8004]]), 0)]), Limits())
    assert bare == structure(TextFraming.NATIVE, 1, None)
    run = words([[0x8070, 28], [0x8071, 28], [0x8001, 5], [30, 0xA0C1], [0x8004, 0]])
    assert first_page(container(Variant.HN_B, [(run, 0)]), Limits()) == structure(
        TextFraming.NATIVE, 5, None
    )


@pytest.mark.parametrize(
    ("variant", "text", "images", "reason"),
    [
        (Variant.C8, words([[0x8001, 60]]), 0, "native page end: missing end record"),
        (
            Variant.C8,
            words([[0x8001, 60], [0x8004, 40], [0, 0]]),
            0,
            "native page end: trailing bytes in indexed text span",
        ),
        (
            Variant.C8,
            words([[0x8004, 0]]),
            1,
            "native image records: differ from declared image count",
        ),
        (
            Variant.C8,
            words([[0x800A, 0xD300], [1, 2], [3, 4], [5, 6], [7, 8], [9, 10], [11, 12]])
            + words([[0x8004, 0]]),
            0,
            "native image records: exceed declared image count",
        ),
        (Variant.HN_B, words([[0x801D, 1], [0x8004, 0]]), 0, "HN-B native record tag/value"),
        (
            Variant.HN_B,
            words([[0x8001, 60], [30, 1], [0x8004, 0]]),
            0,
            "HN-B implicit native glyph style",
        ),
        (
            Variant.C8,
            words([[30, 1], [0x8004, 0]]),
            0,
            "native glyph: missing run position or style",
        ),
        (
            Variant.C8,
            words([[0x80CC, 0x0104], [0x0041, 0xE030]]) + words([[0x8004, 0]]),
            0,
            "native encoded-string word",
        ),
    ],
)
def test_native_record_errors_are_located(
    variant: Variant, text: bytes, images: int, reason: str
) -> None:
    """Native pages whose framing is refused: a missing end record, bytes after the end
    record on C8, image counts that differ from the page row, an HN-B tag/value
    pair outside the measured set, an HN-B glyph without a style, a C8 glyph
    without a position, and an encoded string with a word outside `e020..e07e`.

    Expected: an error naming each reason.
    """
    outcome = first_page(container(variant, [(text, images)]), Limits())
    assert isinstance(outcome, Caj2pdfError) and outcome.reason == reason, outcome


def test_an_hn_a_page_holding_only_an_end_record_is_raw_text() -> None:
    """text.rs:160-166 with records.rs:226: an HN-A span of at least 24 bytes that starts
    with the end tag 8004 takes the raw ordered reader, which counts the end record
    and stops; it is not a compressed header."""
    data = container(Variant.HN_A, [(words([[0x8004, 0]]) + bytes(20), 0)])
    assert inspect(data) == [structure(TextFraming.RAW, 1, None)]


def test_the_decoded_output_limit_admits_a_decoded_length_equal_to_the_limit() -> None:
    """text.rs:360-365: decoded_bytes > max_output_bytes refuses only a longer text."""
    text = legacy_text(1)
    decoded = int.from_bytes(text[20:24], "little")
    data = container(Variant.HN_A, [(text, 1)])
    assert inspect(data) == [structure(TextFraming.LEGACY_24, 1, decoded)]
    for limit in (decoded, decoded - 1):
        reader = Hnc8Reader.open(Memory(data), Limits(max_output_bytes=limit), NEVER_CANCEL)
        assert reader.next_page() is not None
        while reader.next_image() is not None:
            pass
        if limit == decoded:
            assert inspect_text(reader) == structure(TextFraming.LEGACY_24, 1, decoded)
    with pytest.raises(LimitExceededError) as oversized:
        inspect_text(reader)
    assert (oversized.value.resource, oversized.value.attempted) == (
        "text decoded output bytes",
        decoded,
    )


def test_a_single_trailing_byte_is_not_a_bare_end_record() -> None:
    """native.rs:217: end - position == 2 admits a two-byte bare end only; one
    trailing byte is a four-byte record cut short after one byte."""
    data = container(Variant.HN_B, [(native_text()[:12] + b"\x04", 0)])
    outcomes = inspect(data)
    assert len(outcomes) == 1 and isinstance(outcomes[0], TruncatedError)
    error = outcomes[0]
    assert (error.offset, error.expected, error.available, error.reason) == (
        0xD8 + 20 + 12,
        4,
        1,
        "native record",
    )


def test_an_image_reference_with_nonzero_flags_is_unsupported() -> None:
    """native.rs:368-372: the flags word at +12 of an 810a d300 record must be zero."""
    reference = words([[0x810A, 0xD300], [10, 20], [30, 40], [7, 0]]) + bytes(4)
    text = words([[0x8001, 60], [0x8002, 0x1084]]) + reference + words([[0x8004, 0]])
    outcomes = inspect(container(Variant.C8, [(text, 1)]))
    assert len(outcomes) == 1 and isinstance(outcomes[0], Caj2pdfError)
    error = outcomes[0]
    assert (error.kind, error.offset, error.reason) == (
        ErrorKind.UNSUPPORTED_FORMAT,
        0x50 + 20 + 8 + 12,
        "native image-reference flags",
    )


def test_an_implicit_hn_b_glyph_style_needs_both_verified_axes() -> None:
    """native.rs:441-449: both explicit axes must be 28 or 43 before an initial run
    may take style 0; one axis leaves the style unsupported."""
    text = words([[0x8070, 28], [30, 0xA0C1], [0x8004, 0]])
    outcomes = inspect(container(Variant.HN_B, [(text, 0)]))
    assert len(outcomes) == 1 and isinstance(outcomes[0], Caj2pdfError)
    assert (outcomes[0].kind, outcomes[0].reason) == (
        ErrorKind.UNSUPPORTED_FORMAT,
        "HN-B implicit native glyph style",
    )


def test_a_tagged_801c_control_record_is_a_record() -> None:
    """records.rs:272: 801c is one of the admitted control tags of the tagged grammar."""
    plain = words([[0x801C, 4], [0x8004, 0]])
    text = bytearray(b"COMPRESSTEXT")
    text += len(plain).to_bytes(4, "little")
    text += zlib.compress(plain)
    assert inspect(container(Variant.C8, [(bytes(text), 0)])) == [
        structure(TextFraming.COMPRESS_TEXT, 2, 8)
    ]


def test_an_encoded_string_word_below_e020_is_unsupported() -> None:
    """native.rs:311-314: only e020..=e07e words and a final e000 are admitted."""
    text = words(
        [[0x8001, 60], [0x8002, 0x1084], [0x80CC, 0x0104], [0xE000, 0xE020], [0x8004, 0]]
    )
    outcomes = inspect(container(Variant.C8, [(text, 0)]))
    assert len(outcomes) == 1 and isinstance(outcomes[0], Caj2pdfError)
    error = outcomes[0]
    assert (error.kind, error.offset, error.reason) == (
        ErrorKind.UNSUPPORTED_FORMAT,
        0x50 + 20 + 8 + 4,
        "native encoded-string word",
    )
