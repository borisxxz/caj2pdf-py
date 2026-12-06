"""The `inspect` operation, its page report and its text and JSON forms.

Ported from the tests of caj2pdf-rust `crates/caj2pdf-core/src/operations/inspect.rs:404-506`
(the outline allocation, the listing and counting of one outline, the page
errors that end a page report, the families without page records) and from the
report tests of `crates/caj2pdf-cli/src/tests.rs` (JSON escapes and nesting,
null for unknown fields, the indented text outline, bounded outline warnings,
application info, structure lines, the page report, KDH signatures and pages
without records), all MIT licence.  The synthetic HN-A, HN-B and C8 containers
are built here from the layouts of those tests.  Tests of the families this
build cannot read state what it reports instead of the reference's counts.
"""

from __future__ import annotations

import errno
import io
import json
import random
import zlib
from collections.abc import Callable

import pytest

from caj2pdf_py.core.bookmarks import Bookmark, Collected, title_capacity
from caj2pdf_py.core.detect import InputFormat
from caj2pdf_py.core.error import (
    Caj2pdfError,
    ErrorKind,
    Hnc8Context,
    IoFailureError,
    LimitExceededError,
    MalformedError,
    OperationCancelledError,
    TruncatedError,
    cancelled,
)
from caj2pdf_py.core.hnc8 import (
    Header,
    Hnc8Reader,
    ImageRecord,
    OutlineReport,
    PageRecord,
    Span,
    TextFraming,
    TextStructure,
    Variant,
)
from caj2pdf_py.core.hnc8.appinfo import (
    ApplicationInfo,
    ApplicationInfoDefect,
    ApplicationInfoReport,
    ApplicationInfoStatus,
)
from caj2pdf_py.core.inspect import (
    CONVERTIBLE_FORMATS,
    KDH_HEADER_SIGNATURE,
    DocumentInfo,
    Hnc8Structure,
    InspectOptions,
    KdhStructure,
    Pages,
    PageVisitor,
    conversion_supported,
    inspect,
    inspect_pages,
    page_error,
    printable,
    signature_text,
    unsupported_reason,
    write_application_info_warning,
    write_json,
    write_text,
    write_warnings,
)
from caj2pdf_py.core.iosrc import (
    NEVER_CANCEL,
    ByteSink,
    BytesSource,
    CancelAfter,
    FileSource,
)
from caj2pdf_py.core.limits import Limits

# --- Synthetic containers (operations/inspect.rs:384-401, cli/tests/cli.rs:925-1015) ---


CAA_DESCRIPTOR = b"[TARGET]\nA1=1\nA2=ABC+/=\nB1=0\nB2=\nC1=0\nC2=\nD1=2\nD2=X\nDOCTYPE=NH\n"
"""A CAA target descriptor in the observed profile (operations/caa.rs:7-51)."""


def hn_a(count: int, levels: Callable[[int], int]) -> bytes:
    """An HN-A container with one page and `count` outline records titled "Root"."""
    data = bytearray(0x15C + count * 308 + 20)
    data[:8] = bytes([72, 78, 0, 0, 0x90, 1, 0, 0])
    data[0x90] = 1
    data[0x158] = count
    for number in range(count):
        at = 0x15C + number * 308
        data[at : at + 4] = b"Root"
        data[at + 280] = levels(number)
        data[at + 304] = 1
    return bytes(data)


def put_u32(data: bytearray, offset: int, value: int) -> None:
    data[offset : offset + 4] = value.to_bytes(4, "little")


def image_hn_with_bookmarks(count: int) -> bytes:
    """A one-page HN-A document with native image records and `count` bookmarks
    (cli.rs:929-963): the outline records at 0x15c, one 20-byte page row, a
    32-byte text span holding an image record and an end record, a 12-byte
    type-0 descriptor and a 49-byte payload."""
    index = 0x15C + count * 308
    text = index + 20
    descriptor = text + 32
    payload = descriptor + 12
    data = bytearray(payload + 49)
    data[:8] = bytes([72, 78, 0, 0, 0x90, 1, 0, 0])
    put_u32(data, 0x90, 1)
    data[0xA8:0xAA] = (100).to_bytes(2, "little")
    data[0xAA:0xAC] = (200).to_bytes(2, "little")
    put_u32(data, 0x158, count)
    for number in range(count):
        at = 0x15C + number * 308
        data[at : at + 4] = b"Root" if number == 0 else b"Leaf"
        data[at + 280] = ord("1")
        put_u32(data, at + 304, number + 1)
    put_u32(data, index, text)
    put_u32(data, index + 4, 32)
    data[index + 8] = 1
    data[text : text + 2] = (0x800A).to_bytes(2, "little")
    data[text + 8 : text + 10] = (80).to_bytes(2, "little")
    data[text + 10 : text + 12] = (40).to_bytes(2, "little")
    data[text + 28 : text + 30] = (0x8004).to_bytes(2, "little")
    put_u32(data, descriptor + 4, payload)
    put_u32(data, descriptor + 8, 49)
    put_u32(data, payload, 40)
    put_u32(data, payload + 4, 3)
    put_u32(data, payload + 8, 2)
    data[payload + 12] = 1
    data[payload + 14] = 1
    put_u32(data, payload + 32, 2)
    data[payload + 40 : payload + 43] = b"\xff\xff\xff"
    data[payload + 48] = 0x39
    return bytes(data)


def stored_zlib(data: bytes) -> bytes:
    """One stored (uncompressed) zlib block holding `data` (cli.rs:966-982)."""
    a, b = 1, 0
    for byte in data:
        a = (a + byte) % 65521
        b = (b + a) % 65521
    length = len(data)
    stream = bytearray([0x78, 0x01, 0x01])
    stream += length.to_bytes(2, "little")
    stream += (length ^ 0xFFFF).to_bytes(2, "little")
    stream += data
    stream += ((b << 16) | a).to_bytes(4, "big")
    return bytes(stream)


def image_c8(tail: bytes = b"") -> bytes:
    """A one-page C8 document whose text is a `COMPRESSTEXT` header and one zlib
    frame, followed by the image page of `image_hn` and then `tail` (cli.rs:984-1005)."""
    hn = image_hn_with_bookmarks(0)
    hn_text, hn_descriptor = 0x15C + 20, 0x15C + 20 + 32
    text = bytearray(b"COMPRESSTEXT")
    text += (32).to_bytes(4, "little")
    text += stored_zlib(hn[hn_text : hn_text + 32])
    data = bytearray(0x50 + 20)
    data[:4] = b"\xc8\0\0\0"
    put_u32(data, 0x08, 1)
    data[0x20:0x24] = hn[0xA8:0xAC]
    put_u32(data, 0x50, 0x50 + 20)
    put_u32(data, 0x54, len(text))
    data[0x58] = 1
    data += text
    descriptor = len(data)
    data += hn[hn_descriptor:]
    put_u32(data, descriptor + 4, descriptor + 12)
    return bytes(data) + tail


def application_info(start: int, xml: bytes, decoded: int) -> bytes:
    """Frame `xml` as a C8 application-info package starting at `start`: declared
    lengths, one zlib stream, then the trailer (cli.rs:1007-1016)."""
    stream = stored_zlib(xml)
    tail = bytearray(decoded.to_bytes(4, "little"))
    tail += len(stream).to_bytes(4, "little")
    tail += stream
    tail += f"APPINFOSIGN {start}".encode()
    return bytes(tail)


def hn_b(pages: int, rows: list[bytes] | None = None) -> bytes:
    """An HN-B container with 20-byte rows and `pages` zeroed page rows."""
    data = bytearray(0xD8 + pages * 20)
    data[:8] = b"HN\0\0\xc8\0\0\0"
    put_u32(data, 0x88, 0xC8)
    put_u32(data, 0x90, pages)
    for number, row in enumerate(rows or []):
        data[0xD8 + number * 20 : 0xD8 + (number + 1) * 20] = row
    return bytes(data)


def listing() -> InspectOptions:
    return InspectOptions(bookmarks=True)


def render(json: bool, info: DocumentInfo, list_bookmarks: bool, pages: bool = False) -> str:
    out = io.BytesIO()
    if json:
        write_json(out, info, list_bookmarks, pages)
    else:
        write_text(out, info, list_bookmarks, pages)
    return out.getvalue().decode("utf-8")


def bookmark(depth: int, title: str, page_index: int):
    from caj2pdf_py.core.bookmarks import Bookmark

    return Bookmark(depth, title, page_index)


def caj_inspection() -> DocumentInfo:
    """A listed outline of six entries in three levels, as the reference's report tests."""
    info = DocumentInfo(InputFormat.CAJ, page_count=3, has_outline=True)
    info.bookmarks = [
        bookmark(0, "One", 0),
        bookmark(1, "One.A", 1),
        bookmark(2, "One.A.i", 1),
        bookmark(0, 'Two "q"\x1b', 2),
        bookmark(1, "Two.A", 2),
        bookmark(1, "Two.B", 2),
    ]
    return info


def hnc8_structure(application_info) -> DocumentInfo:
    info = DocumentInfo(InputFormat.C8, variant=Variant.C8, page_count=2)
    info.structure = Hnc8Structure(
        Header(Variant.C8, 23112, None, (5901, 8354), 2, Span(80, 40)),
        20,
        application_info,
    )
    return info


def c8_package(doi: str | None, url: str | None) -> DocumentInfo:
    info = DocumentInfo(InputFormat.C8, variant=Variant.C8, page_count=1)
    info.application_info = ApplicationInfoReport(
        ApplicationInfo(doi, url, 2), ApplicationInfoStatus.READ
    )
    return info


# --- operations/inspect.rs:404-506 ---


@pytest.mark.parametrize(
    ("max_bookmarks", "max_allocation_bytes", "expected"),
    [
        (
            0,
            4096,
            "HN/C8 HN-A bookmarks limit exceeded at byte 344: maximum 0, attempted 1",
        ),
        (1, 1, "allocation bytes limit exceeded: maximum 1, attempted 32"),
        (1, 32, "HN/C8 HN-A allocation bytes limit exceeded at byte 348: maximum 32, attempted 36"),
    ],
)
def test_outline_collection_accounts_for_records_and_retained_titles(
    max_bookmarks: int, max_allocation_bytes: int, expected: str
) -> None:
    """Each listed entry costs 32 bytes and its title's UTF-8 length ("Root" is 4)."""
    limits = Limits(
        max_bookmarks=max_bookmarks,
        max_allocation_bytes=max_allocation_bytes,
        io_chunk_bytes=1,
    )
    with pytest.raises(LimitExceededError) as caught:
        inspect(BytesSource(hn_a(1, lambda _: ord("1"))), limits, options=listing())
    assert expected in str(caught.value)
    assert title_capacity("Root") == 4 and Collected(1, Limits()).bytes == 32


def test_hn_a_outlines_are_listed_or_counted_with_the_same_validation() -> None:
    # One valid root, then entries whose page 0 is outside the document.
    data = hn_a(3, lambda number: ord("1") if number == 0 else ord("0"))
    listed = inspect(BytesSource(data), Limits(), options=listing())
    counted = inspect(BytesSource(data), Limits())
    assert listed.bookmarks is not None and len(listed.bookmarks) == 1
    assert counted.bookmarks is None
    for info in (listed, counted):
        assert info.variant is Variant.HN_A
        assert (info.page_count, info.bookmark_count) == (1, 1)
        assert info.has_outline is True
        assert info.outline.defects == 2
        assert [defect.offset for defect in info.outline.recorded_defects()] == [
            0x15C + 308 + 280,
            0x15C + 2 * 308 + 280,
        ]
        assert info.input_bytes_read > 0
        assert info.application_info.status is ApplicationInfoStatus.ABSENT


def test_only_repeating_page_failures_end_the_page_report() -> None:
    page = Hnc8Context(variant=None, page=2)
    for error in (cancelled(), IoFailureError(OSError("disk failed"))):
        located = error.with_offset(7).within(page)
        with pytest.raises(Caj2pdfError) as caught:
            page_error(located)
        assert caught.value is located
    error = MalformedError(7, "page has unread image records").within(page)
    assert page_error(error) is error
    assert str(error) == "malformed HN/C8 at byte 7, page 2: page has unread image records"


class Refuse:
    """A page visitor whose every method is a test failure (inspect.rs:472-498)."""

    def begin(self) -> None:
        raise AssertionError("begin")

    def page(self, number: int, row: PageRecord | None) -> None:
        raise AssertionError("page")

    def image(self, image: ImageRecord) -> None:
        raise AssertionError("image")

    def end_page(self, text, text_error, error) -> None:
        raise AssertionError("end_page")

    def finish(self) -> None:
        raise AssertionError("finish")


def test_families_without_page_records_skip_the_page_report() -> None:
    info = DocumentInfo.unknown(InputFormat.TEB)
    assert inspect_pages(BytesSource(b"TEB"), info, Limits(), NEVER_CANCEL, Refuse()) is False
    assert inspect_pages(BytesSource(b"TEB"), info, Limits(), NEVER_CANCEL, Refuse()) is False


# --- This build: families without readers, explicit formats, cancellation ---


@pytest.mark.parametrize(
    ("data", "format", "reason"),
    [
        (b"CAJ\0" + bytes(64), InputFormat.CAJ, "not-implemented"),
        (b"TEB" + bytes(64), InputFormat.TEB, "not-implemented"),
        (CAA_DESCRIPTOR, InputFormat.CAA, "target-descriptor"),
    ],
)
def test_families_without_readers_report_unknown_counts(
    data: bytes, format: InputFormat, reason: str
) -> None:
    """CAJ, TEB and CAA have no metadata reader yet: the family is reported and
    every count stays unknown, never guessed."""
    info = inspect(BytesSource(data), Limits(), options=InspectOptions(structure=True))
    assert info.format is format
    assert info.variant is None and info.page_count is None
    assert info.has_outline is None and info.bookmark_count is None
    assert info.bookmarks is None
    expected_structure = (
        KdhStructure(data[:32], True)
        if format is InputFormat.KDH and data.startswith(b"KDH")
        else None
    )
    assert info.structure == expected_structure
    assert conversion_supported(format) is False
    assert unsupported_reason(format) == reason
    json = render(True, info, True)
    assert '"page_count":null,"has_outline":null,"bookmark_count":null' in json
    assert '"conversion_supported":false,' in json
    assert f'"outline_warnings":null,"unsupported_reason":"{reason}"' in json
    text = render(False, info, True)
    assert text.startswith(f"Format: {format.name}\nConversion: not supported")
    assert "Pages: unknown\nOutline: unknown\n" in text
    assert "listing is not available" in text
    assert info.input_bytes_read > 0


def test_this_build_converts_pdf_kdh_hn_and_c8_and_says_so() -> None:
    """Stage 5 converts PDF, KDH (`supported`) and HN/C8 (`experimental`).
    Every other family stays unsupported; CAA keeps `target-descriptor`."""
    expected_set = frozenset({InputFormat.PDF, InputFormat.KDH, InputFormat.HN, InputFormat.C8})
    assert CONVERTIBLE_FORMATS == expected_set
    for format in InputFormat:
        convertible = format in expected_set
        info = DocumentInfo.unknown(format)
        measured = DocumentInfo(format, Variant.HN_B if format is InputFormat.HN else None, 1)
        if convertible:
            label = "experimental" if format in (InputFormat.HN, InputFormat.C8) else "supported"
            assert conversion_supported(format) is True, format
            assert unsupported_reason(format) is None, format
            assert render(True, info, False) == (
                '{"schema_version":1,"format":"'
                + format.name
                + '","variant":null,"conversion_supported":true,'
                '"page_count":null,"has_outline":null,"bookmark_count":null,'
                '"outline_warnings":null}\n'
            ), format
            assert render(False, info, False) == (
                f"Format: {format.name}\nConversion: {label}\n"
                "Pages: unknown\nOutline: unknown\n"
            ), format
            assert '"conversion_supported":true,' in render(True, measured, False), format
            assert f"\nConversion: {label}" in render(False, measured, False), format
            continue
        reason = "target-descriptor" if format is InputFormat.CAA else "not-implemented"
        assert conversion_supported(format) is False, format
        assert unsupported_reason(format) == reason, format
        assert render(True, info, False) == (
            '{"schema_version":1,"format":"'
            + format.name
            + '","variant":null,"conversion_supported":false,'
            '"page_count":null,"has_outline":null,"bookmark_count":null,'
            '"outline_warnings":null,"unsupported_reason":"'
            + reason
            + '"}\n'
        ), format
        line = "Conversion: not supported"
        if format is InputFormat.CAA:
            line += " (target descriptor; obtain the referenced document)"
        assert render(False, info, False) == (
            f"Format: {format.name}\n{line}\nPages: unknown\nOutline: unknown\n"
        ), format
        # The conversion facts do not depend on what else the report knows.
        assert '"conversion_supported":false,' in render(True, measured, False), format
        assert "\nConversion: not supported" in render(False, measured, False), format


def test_kdh_structure_reports_the_leading_signature() -> None:
    from caj2pdf_py.core.kdh import PDF_START, xor_bytes

    buf = bytearray(b"%PDF-1.4\n")
    offs = []
    for num, body in (
        (1, b"<< /Type /Catalog /Pages 2 0 R >>"),
        (2, b"<< /Type /Pages /Count 1 /Kids [3 0 R] /MediaBox [0 0 100 100] >>"),
        (3, b"<< /Type /Page /Parent 2 0 R >>"),
    ):
        offs.append(len(buf))
        buf.extend(f"{num} 0 obj\n".encode("ascii") + body + b"\nendobj\n")
    xref_at = len(buf)
    buf.extend(b"xref\n0 4\n0000000000 65535 f \n")
    for off in offs:
        buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.extend(f"trailer\n<< /Size 4 /Root 1 0 R >>\nstartxref\n{xref_at}\n%%EOF\n".encode("ascii"))
    valid_kdh = bytearray(PDF_START)
    valid_kdh[: len(KDH_HEADER_SIGNATURE)] = KDH_HEADER_SIGNATURE
    valid_kdh[0x28:0x2C] = b"\x00\x00\x02\x00"
    valid_kdh.extend(xor_bytes(0, bytes(buf)))

    supported = inspect(
        BytesSource(bytes(valid_kdh)),
        Limits(),
        options=InspectOptions(structure=True),
    )
    assert supported.structure == KdhStructure(KDH_HEADER_SIGNATURE, True)
    assert supported.page_count == 1
    assert supported.has_outline is False
    other = b"KDH 2.00 Copyright(C) 2001 OTHER" + b"\xff" * 4
    unsupported = inspect(BytesSource(other), Limits(), options=InspectOptions(structure=True))
    assert unsupported.structure == KdhStructure(other[:32], False)
    assert unsupported.page_count is None
    # Detection reads the five signature bytes; the structure reads 32 more.
    assert unsupported.input_bytes_read == 37
    # Without structure=True, KdhPdfSource.open validates the wrapper and raises TruncatedError.
    with pytest.raises(TruncatedError):
        inspect(BytesSource(other), Limits())


@pytest.mark.parametrize("format", [InputFormat.NH, InputFormat.TEB])
def test_an_explicit_format_skips_detection(format: InputFormat) -> None:
    progress = []

    class Reported:
        def format(self, format):
            progress.append(format)

        def input_read(self, done, total):
            raise AssertionError("no read is reported")

        def is_cancelled(self):
            return False

    info = inspect(BytesSource(b"whatever"), Limits(), Reported(), InspectOptions(format=format))
    assert info.format is format and info.page_count is None
    assert info.input_bytes_read == 0
    assert progress == [format]


def test_empty_and_unrecognized_inputs_are_refused() -> None:
    for data in (b"", b"\x00\x01\x02"):
        with pytest.raises(Caj2pdfError) as caught:
            inspect(BytesSource(data), Limits())
        assert caught.value.kind is ErrorKind.UNSUPPORTED_FORMAT
        assert str(caught.value) == "unsupported input format"


def test_cancellation_and_invalid_limits_are_located_by_the_container() -> None:
    with pytest.raises(OperationCancelledError):
        inspect(BytesSource(hn_a(1, lambda _: 1)), Limits(), CancelAfter(0))
    with pytest.raises(Caj2pdfError) as caught:
        inspect(BytesSource(hn_a(1, lambda _: 1)), Limits(io_chunk_bytes=0))
    # Detection validates the limits before any reader opens the container.
    assert str(caught.value) == "invalid input: I/O chunk size must be nonzero"
    with pytest.raises(TruncatedError) as truncated:
        inspect(BytesSource(b"HN"), Limits())
    assert str(truncated.value) == (
        "truncated HN/C8 at byte 0: signature: expected 4 bytes, available 2"
    )


def test_c8_application_info_packages_are_read_or_ignored() -> None:
    start = len(image_c8())
    xml = (
        b"<Package><Note-Package><NoteItems><Item/><Item/></NoteItems></Note-Package>"
        b"<FileProperty-Package><DOI> INVENTED:1 </DOI><DURL>http://example.invalid/x</DURL>"
        b"</FileProperty-Package></Package>"
    )
    read = inspect(BytesSource(image_c8(application_info(start, xml, len(xml)))), Limits())
    assert read.application_info == ApplicationInfoReport(
        ApplicationInfo("INVENTED:1", "http://example.invalid/x", 2),
        ApplicationInfoStatus.READ,
    )
    assert read.structure is None
    with_structure = inspect(
        BytesSource(image_c8(application_info(start, xml, len(xml)))),
        Limits(),
        options=InspectOptions(structure=True),
    )
    tail = with_structure.structure.application_info
    assert tail is not None and tail.offset == start
    assert tail.length == len(application_info(start, xml, len(xml)))
    broken = inspect(BytesSource(image_c8(application_info(start, xml, len(xml) + 1))), Limits())
    report = broken.application_info
    assert report.info is None and report.status is ApplicationInfoStatus.IGNORED
    assert report.defect is not None
    assert str(report.defect) == (
        f"ignored C8 application-info package at byte {start + 8 + len(xml) + 11}: "
        "application-info zlib stream: stream ends before the declared lengths"
    )
    plain = inspect(BytesSource(image_c8()), Limits())
    assert plain.application_info == ApplicationInfoReport()
    # No trailer, so nothing to read: the same C8 layout without the package.
    digits = image_c8(b"7" * 40)
    assert inspect(BytesSource(digits), Limits()).application_info.status is (
        ApplicationInfoStatus.ABSENT
    )


@pytest.mark.parametrize("variant_data", [hn_a(1, lambda _: 1), hn_b(1)], ids=["HN-A", "HN-B"])
def test_a_well_formed_application_info_tail_is_not_read_for_another_variant(
    variant_data: bytes,
) -> None:
    """A package is never read for a variant other than C8, even when the input
    ends with a well-formed tail (appinfo/tests.rs:110-122,
    `absent_trailers_and_other_variants_have_no_package`).  The HN-A and HN-B
    containers here carry the very tail the C8 case above reads."""
    xml = b"<Package><FileProperty-Package><DOI>INVENTED:2</DOI></FileProperty-Package></Package>"
    start = len(variant_data)
    data = variant_data + application_info(start, xml, len(xml))
    assert data.endswith(f"APPINFOSIGN {start}".encode())
    # The same framing is a readable package when it follows a C8 container.
    c8 = image_c8() + application_info(len(image_c8()), xml, len(xml))
    assert inspect(BytesSource(c8), Limits()).application_info == ApplicationInfoReport(
        ApplicationInfo("INVENTED:2", None, 0), ApplicationInfoStatus.READ
    )
    for options in (InspectOptions(), InspectOptions(structure=True)):
        info = inspect(BytesSource(data), Limits(), options=options)
        assert info.application_info == ApplicationInfoReport(), options
        assert info.application_info.status is ApplicationInfoStatus.ABSENT
    # The structure still locates the trailer for any variant; only the
    # package is not read.
    with_structure = inspect(BytesSource(data), Limits(), options=InspectOptions(structure=True))
    tail = with_structure.structure.application_info
    assert tail is not None and tail.offset == start
    assert tail.length == len(data) - start


def test_a_large_application_info_package_is_inflated_in_steps() -> None:
    # Poorly compressible XML of 318 KB in a 149 KB zlib stream: more than one
    # input chunk and output step, each bounded by the I/O chunk size.
    rng = random.Random(7)
    items = b"".join(
        b'<Item id="%s"/>' % (f"{rng.getrandbits(160):040x}").encode() for _ in range(6000)
    )
    xml = (
        b"<Package><Note-Package><NoteItems>"
        + items
        + b"</NoteItems></Note-Package><FileProperty-Package><DOI>D</DOI>"
        b"</FileProperty-Package></Package>"
    )
    stream = zlib.compress(xml, 9)
    assert len(stream) > 64 * 1024 * 2
    start = len(image_c8())
    header = len(xml).to_bytes(4, "little") + len(stream).to_bytes(4, "little")
    data = image_c8(header + stream + f"APPINFOSIGN {start}".encode())
    info = inspect(BytesSource(data), Limits(), options=InspectOptions(structure=True))
    assert info.application_info.info == ApplicationInfo("D", None, 6000)
    assert info.structure is not None and info.structure.application_info is not None
    assert info.structure.application_info.offset == start
    # A package whose declared lengths exceed the ceiling is ignored, not fatal.
    huge = image_c8(
        (2 * 1024 * 1024).to_bytes(4, "little")
        + len(stream).to_bytes(4, "little")
        + stream
        + f"APPINFOSIGN {start}".encode()
    )
    report = inspect(BytesSource(huge), Limits()).application_info
    assert report.status is ApplicationInfoStatus.IGNORED
    assert report.defect is not None
    assert str(report.defect) == (
        f"ignored C8 application-info package at byte {start}: "
        "application-info decoded bytes: limit"
    )


def test_application_info_defects_name_the_field_before_the_reason() -> None:
    defect = ApplicationInfoDefect.from_error(
        TruncatedError(7, 4, 2, reason="application-info trailer").within(Hnc8Context())
    )
    assert (defect.offset, defect.field, defect.reason) == (
        7,
        "application-info trailer",
        "truncated",
    )
    malformed = ApplicationInfoDefect.from_error(
        MalformedError(9, "application-info lengths: declared empty package")
    )
    assert (malformed.field, malformed.reason) == (
        "application-info lengths",
        "declared empty package",
    )
    assert ApplicationInfoDefect.from_error(MalformedError(9, "bare")).reason == "malformed"


# --- cli/tests.rs: report writers ---


def test_json_strings_escape_quotes_backslashes_and_controls() -> None:
    info = caj_inspection()
    for title, expected in [
        ("", '""'),
        ("plain", '"plain"'),
        (
            'a"b\\c\nd\re\tf\x01g\x1fh\x7f',
            '"a\\"b\\\\c\\nd\\re\\tf\\u0001g\\u001fh\x7f"',
        ),
        ("\b\f/", '"\\u0008\\u000c/"'),
        ("中文\U00020000", '"中文\U00020000"'),
    ]:
        info.bookmarks = [bookmark(0, title, 0)]
        json = render(True, info, True)
        start = json.index('"title":') + 8
        assert json[start : json.index(',"page":')] == expected, title


def test_json_report_nests_bookmarks_by_depth() -> None:
    info = caj_inspection()
    head = (
        '{"schema_version":1,"format":"CAJ","variant":null,"conversion_supported":false,'
        '"page_count":3,"has_outline":true,"bookmark_count":6'
    )
    assert render(True, info, False) == (
        head + ',"outline_warnings":0,"unsupported_reason":"not-implemented"}\n'
    )
    tree = (
        '[{"title":"One","page":1,"children":[{"title":"One.A","page":2,"children":['
        '{"title":"One.A.i","page":2,"children":[]}]}]},'
        '{"title":"Two \\"q\\"\\u001b","page":3,"children":['
        '{"title":"Two.A","page":3,"children":[]},{"title":"Two.B","page":3,"children":[]}]}]'
    )
    assert render(True, info, True) == head + (
        f',"bookmarks":{tree},"outline_warnings":0,"unsupported_reason":"not-implemented"}}\n'
    )


def test_json_tree_clamps_a_skipped_parent_and_handles_empty_outlines() -> None:
    info = caj_inspection()
    info.bookmarks = [bookmark(2, "Deep", 0)]
    assert render(True, info, True).endswith(
        '[{"title":"Deep","page":1,"children":[]}],"outline_warnings":0,'
        '"unsupported_reason":"not-implemented"}\n'
    )
    info.bookmarks = []
    info.has_outline = False
    assert render(True, info, True).endswith(
        '"bookmark_count":0,"bookmarks":[],"outline_warnings":0,'
        '"unsupported_reason":"not-implemented"}\n'
    )


def test_json_report_uses_null_for_unknown_fields() -> None:
    info = DocumentInfo(InputFormat.C8, variant=Variant.C8, page_count=1)
    assert render(True, info, True) == (
        '{"schema_version":1,"format":"C8","variant":"C8","conversion_supported":true,'
        '"page_count":1,"has_outline":null,"bookmark_count":null,"bookmarks":null,'
        '"outline_warnings":null}\n'
    )


def test_text_report_lists_an_indented_outline() -> None:
    info = caj_inspection()
    head = "Format: CAJ\nConversion: not supported\nPages: 3\nOutline: yes\nBookmarks: 6\n"
    assert render(False, info, False) == head
    assert render(False, info, True) == (
        head
        + "  - One (page 1)\n    - One.A (page 2)\n      - One.A.i (page 2)\n"
        + '  - Two "q"\\u{1b} (page 3)\n    - Two.A (page 3)\n    - Two.B (page 3)\n'
    )


def test_text_report_describes_unknown_fields() -> None:
    info = DocumentInfo.unknown(InputFormat.TEB)
    unknown = "Format: TEB\nConversion: not supported\nPages: unknown\nOutline: unknown\n"
    assert render(False, info, False) == unknown
    assert (
        render(False, info, True) == unknown + "Bookmarks: listing is not available for TEB input\n"
    )
    info.format = InputFormat.NH
    assert render(False, info, False).startswith("Format: NH\nConversion: not supported\n")
    assert '"unsupported_reason":"not-implemented"}' in render(True, info, False)
    info.format = InputFormat.HN
    info.variant = Variant.HN_A
    info.has_outline = False
    text = render(False, info, False)
    # HN is convertible in this build (image pages): the line says "experimental".
    assert text.startswith("Format: HN\nVariant: HN-A\nConversion: experimental\n")
    assert "Outline: no\n" in text
    assert '"conversion_supported":true,' in render(True, info, False)
    info.format = InputFormat.CAA
    assert "Conversion: not supported (target descriptor; obtain the referenced document)\n" in (
        render(False, info, False)
    )
    assert printable("\x1b\x7f\x9f\u2028") == "\\u{1b}\\u{7f}\\u{9f}\u2028"


def test_outline_warnings_list_bounded_locations_then_a_summary() -> None:
    # One valid HN-A root followed by 18 entries whose page 0 is outside the page.
    count = 19
    data = hn_a(count, lambda number: ord("1") if number == 0 else ord("0"))
    info = inspect(BytesSource(data), Limits(), options=listing())
    assert info.bookmarks is not None and len(info.bookmarks) == 1
    assert info.application_info == ApplicationInfoReport()
    out = io.BytesIO()
    write_warnings(out, info)
    lines = out.getvalue().decode().splitlines()
    assert len(lines) == 17
    for number, line in enumerate(lines[:16], start=1):
        assert line == (
            f"caj2pdf: warning: skipped HN-A bookmark at byte {0x15C + number * 308 + 280}: "
            "destination is outside source pages"
        )
    assert lines[16] == "caj2pdf: warning: 2 more HN-A bookmark defects were not listed"
    report = caj_inspection()
    report.outline = info.outline
    assert render(True, report, False).endswith(
        ',"outline_warnings":18,"unsupported_reason":"not-implemented"}\n'
    )
    assert render(False, report, False).endswith("Bookmarks: 6\nOutline warnings: 18\n")
    text = "\n".join(lines) + "\n"
    for remaining in range(len(text)):
        with pytest.raises(OSError):
            write_warnings(FailAfter(remaining), info)
    unverified = DocumentInfo(InputFormat.HN)
    unverified.outline.unverified = True
    out = io.BytesIO()
    write_warnings(out, unverified)
    assert out.getvalue() == (
        b"caj2pdf: warning: C8/HN-B bookmarks are not verified; wrote no outline "
        b"(--no-bookmarks silences this)\n"
    )
    write_warnings(io.BytesIO(), DocumentInfo(InputFormat.HN))


def test_application_info_is_reported_only_when_read() -> None:
    info = c8_package("ID\x1b", 'http://example.invalid/"q"')
    assert render(True, info, False).endswith(
        ',"outline_warnings":null,'
        '"application_info":{"doi":"ID\\u001b",'
        '"url":"http://example.invalid/\\"q\\"","note_count":2}}\n'
    )
    assert render(False, info, False).endswith(
        'Outline: unknown\nDOI: ID\\u{1b}\nURL: http://example.invalid/"q"\nNotes: 2\n'
    )
    empty = c8_package(None, None)
    assert render(True, empty, False).endswith(
        '"outline_warnings":null,"application_info":{"doi":null,"url":null,'
        '"note_count":2}}\n'
    )
    assert render(False, empty, False).endswith("Outline: unknown\nNotes: 2\n")
    # The parsed values precede the --pages structure, which only locates the tail.
    both = hnc8_structure(None)
    both.application_info = ApplicationInfoReport(
        ApplicationInfo("I", None, 2), ApplicationInfoStatus.READ
    )
    json = render(True, both, False, True)
    text = render(False, both, False, True)
    assert (
        '"outline_warnings":null,'
        '"application_info":{"doi":"I","url":null,'
        '"note_count":2},"structure":{"page_index_offset":80,' in json
    )
    assert '"application_info":null}' in json
    assert text.endswith(
        "DOI: I\nNotes: 2\nPage index: 80+40 (20-byte rows)\nNative mode: 23112\n"
        "Native origin: unknown\nPage size: 5901 8354\nApplication info: none\n"
    )
    defect = ApplicationInfoDefect(7, "application-info XML", "malformed start tag")
    ignored = ApplicationInfoReport(None, ApplicationInfoStatus.IGNORED, defect)
    out = io.BytesIO()
    write_application_info_warning(out, ignored)
    write_application_info_warning(out, ApplicationInfoReport())
    write_application_info_warning(
        out, ApplicationInfoReport(ApplicationInfo(), ApplicationInfoStatus.READ)
    )
    assert out.getvalue() == (
        b"caj2pdf: warning: ignored C8 application-info package at byte 7: "
        b"application-info XML: malformed start tag\n"
    )
    with pytest.raises(OSError):
        write_application_info_warning(FailAfter(0), ignored)


def test_report_writers_propagate_every_sink_failure() -> None:
    hn = DocumentInfo(InputFormat.HN, variant=Variant.HN_B)
    for info in (caj_inspection(), hn, c8_package("I", "U"), c8_package(None, None)):
        for as_json in (False, True):
            full = len(render(as_json, info, True).encode())
            for remaining in range(full):
                with pytest.raises(OSError):
                    if as_json:
                        write_json(FailAfter(remaining), info, True, False)
                    else:
                        write_text(FailAfter(remaining), info, True, False)


def test_page_reports_stream_spans_counts_and_errors() -> None:
    tail = type("Tail", (), {"offset": 99, "length": None})()
    info = hnc8_structure(tail)
    assert rendered_pages(False, info) == (
        "Format: C8\nVariant: C8\nConversion: experimental\nPages: 2\nOutline: unknown\n"
        "Page index: 80+40 (20-byte rows)\nNative mode: 23112\nNative origin: unknown\n"
        "Page size: 5901 8354\nApplication info: declared at 99, outside the input\n"
        "Page 1: text 120+9, images [type 3 at 141+7, type 2 at 160+7], "
        "framing compresstext (5 records, 64 decoded bytes)\n"
        "Page 2: text 167+9, images [type 0 at 188+7], error: bad descriptor\n"
    )
    assert rendered_pages(True, info) == (
        '{"schema_version":1,"format":"C8","variant":"C8","conversion_supported":true,'
        '"page_count":2,"has_outline":null,"bookmark_count":null,"outline_warnings":null,'
        '"structure":{"page_index_offset":80,"page_index_length":40,"page_row_bytes":20,'
        '"native_mode":23112,"native_origin":null,"page_size":[5901,8354],'
        '"application_info":{"offset":99,"length":null}},"pages":['
        '{"page":1,"text_offset":120,"text_length":9,"image_count":2,"images":['
        '{"type":3,"offset":141,"length":7},{"type":2,"offset":160,"length":7}],'
        '"text_framing":"compresstext","text_records":5,"text_decoded_length":64,'
        '"text_error":null,"error":null},'
        '{"page":2,"text_offset":167,"text_length":9,"image_count":2,'
        '"images":[{"type":0,"offset":188,"length":7}],"text_framing":null,'
        '"text_records":null,"text_decoded_length":null,"text_error":null,'
        '"error":"bad descriptor"}]}\n'
    )
    # Without --pages the structure is neither printed nor listed.
    assert "Page index" not in render(False, info, False)
    assert "structure" not in render(True, info, False)
    for as_json in (False, True):
        full = len(rendered_pages(as_json, info).encode())
        for remaining in range(full):
            with pytest.raises(OSError):
                render_pages(FailAfter(remaining), as_json, info)


def test_kdh_signatures_escape_bytes_outside_printable_ascii() -> None:
    info = DocumentInfo(InputFormat.KDH)
    signature = b'KDH "9\\\x00\xff~'
    info.structure = KdhStructure(signature, False)
    shown = signature_text(signature)
    assert shown == "KDH \\x229\\x5c\\x00\\xff~"
    assert render(False, info, False, True).endswith(f'KDH signature: "{shown}" (unsupported)\n')
    # A JSON string escapes the backslash of every \xNN escape.
    assert render(True, info, False, True).endswith(
        '"structure":{"kdh_signature":'
        + json.dumps(shown, ensure_ascii=False)
        + ',"kdh_signature_supported":false}'
    )
    assert signature_text(b'ab"\\\x7f') == "ab\\x22\\x5c\\x7f"
    with_length = hnc8_structure(type("Tail", (), {"offset": 40, "length": 1449})())
    assert "Application info: 1449 bytes at 40\n" in render(False, with_length, False, True)
    assert "Application info: none\n" in render(False, hnc8_structure(None), False, True)


def test_page_reports_without_records_say_so() -> None:
    for as_json, expected in (
        (False, b"Page structure: not available for PDF input\n"),
        (True, b',"pages":null}\n'),
    ):
        out = io.BytesIO()
        Pages(out, as_json).unavailable(InputFormat.PDF)
        assert out.getvalue() == expected


def render_pages(out: ByteSink, json: bool, info: DocumentInfo) -> None:
    """The document report, then two pages: one compressed page with two images
    and one whose second descriptor failed (cli/tests.rs:1084-1116)."""
    if json:
        write_json(out, info, False, True)
    else:
        write_text(out, info, False, True)
    pages = Pages(out, json)
    pages.begin()
    pages.page(1, PageRecord(1, 80, Span(120, 9), 2, bytes(10)))
    pages.image(ImageRecord(1, 1, 129, 3, Span(141, 7)))
    pages.image(ImageRecord(1, 2, 148, 2, Span(160, 7)))
    pages.end_page(TextStructure(TextFraming.COMPRESS_TEXT, 5, 64), None, None)
    pages.page(2, PageRecord(2, 100, Span(167, 9), 2, bytes(10)))
    pages.image(ImageRecord(2, 1, 176, 0, Span(188, 7)))
    pages.end_page(None, None, "bad descriptor")
    pages.finish()


def rendered_pages(json: bool, info: DocumentInfo) -> str:
    out = io.BytesIO()
    render_pages(out, json, info)
    return out.getvalue().decode("utf-8")


class FailAfter:
    """A report sink that keeps what it accepts and fails once `remaining` bytes were
    written (cli/tests.rs:386-420)."""

    def __init__(self, remaining: int) -> None:
        self.remaining = remaining
        self.bytes = bytearray()

    def write(self, data: bytes, /) -> int | None:
        if self.remaining == 0:
            raise OSError("sink failed")
        accepted = min(len(data), self.remaining)
        self.remaining -= accepted
        self.bytes += data[:accepted]
        return accepted


# --- The per-page report over a real container ---


class Recorder(PageVisitor):
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def begin(self) -> None:
        self.calls.append(("begin",))

    def page(self, number: int, row: PageRecord | None) -> None:
        self.calls.append(("page", number, row))

    def image(self, image: ImageRecord) -> None:
        self.calls.append(("image", image.record_type, image.payload.offset))

    def end_page(self, text, text_error, error) -> None:
        self.calls.append(("end_page", text, text_error, error))

    def finish(self) -> None:
        self.calls.append(("finish",))


def test_inspect_pages_reports_each_page_with_a_fresh_reader() -> None:
    data = image_hn_with_bookmarks(1)
    info = inspect(BytesSource(data), Limits())
    recorder = Recorder()
    assert inspect_pages(BytesSource(data), info, Limits(), NEVER_CANCEL, recorder) is True
    pages = [call for call in recorder.calls if call[0] == "page"]
    assert [call[1] for call in pages] == [1]
    images = [call for call in recorder.calls if call[0] == "image"]
    assert images == [("image", 0, 0x15C + 308 + 20 + 32 + 12)]
    end = [call for call in recorder.calls if call[0] == "end_page"]
    # HN-A text is read by the raw record reader, never as native records.
    assert len(end) == 1 and end[0][1].framing is TextFraming.RAW and end[0][1].records == 2
    assert recorder.calls[0] == ("begin",) and recorder.calls[-1] == ("finish",)
    out = io.BytesIO()
    pages_writer = Pages(out, json=False)
    assert inspect_pages(BytesSource(data), info, Limits(), NEVER_CANCEL, _PageReport(pages_writer))
    assert out.getvalue().decode().startswith(f"Page 1: text {0x15C + 308 + 20}+32, images [")


def test_inspect_pages_reports_a_bad_page_and_goes_on() -> None:
    # Page 2's row declares a text span outside the file; page 3 is fine again.
    good = bytes(20)
    bad = bytearray(20)
    bad[0:4] = (5000).to_bytes(4, "little")
    bad[4:8] = (10).to_bytes(4, "little")
    data = hn_b(3, [good, bytes(bad), good])
    info = inspect(BytesSource(data), Limits())
    recorder = Recorder()
    assert inspect_pages(BytesSource(data), info, Limits(), NEVER_CANCEL, recorder) is True
    pages = [call for call in recorder.calls if call[0] == "page"]
    assert [(call[1], call[2] is None) for call in pages] == [(1, False), (2, True), (3, False)]
    ends = [call for call in recorder.calls if call[0] == "end_page"]
    assert ends[1][3] is not None and str(ends[1][3]).startswith(
        "truncated HN/C8 HN-B at byte 236, page 2: text span: expected 10 bytes, available 0"
    )
    assert ends[1][1] is None and ends[1][2] is None
    assert ends[2][1] is not None
    out = io.BytesIO()
    writer = _PageReport(Pages(out, json=False))
    inspect_pages(BytesSource(data), info, Limits(), NEVER_CANCEL, writer)
    assert out.getvalue().decode().splitlines()[1] == (f"Page 2: error: {ends[1][3]}")


def test_inspect_pages_ends_on_a_repeating_failure() -> None:
    data = image_hn_with_bookmarks(0)
    info = inspect(BytesSource(data), Limits())
    with pytest.raises(OperationCancelledError):
        inspect_pages(BytesSource(data), info, Limits(), CancelAfter(0), Recorder())


class _PageReport:
    """The page report visitor of the command line, for the text form."""

    def __init__(self, pages: Pages) -> None:
        self.pages = pages

    def begin(self) -> None:
        self.pages.begin()

    def page(self, number: int, row: PageRecord | None) -> None:
        self.pages.page(number, row)

    def image(self, image: ImageRecord) -> None:
        self.pages.image(image)

    def end_page(self, text, text_error, error) -> None:
        self.pages.end_page(
            text,
            None if text_error is None else str(text_error),
            None if error is None else str(error),
        )

    def finish(self) -> None:
        self.pages.finish()


def test_hn_b_and_c8_have_no_verified_outline() -> None:
    for data, variant in ((hn_b(1), Variant.HN_B), (image_c8(), Variant.C8)):
        info = inspect(BytesSource(data), Limits(), options=listing())
        assert info.variant is variant
        assert info.bookmarks is None and info.bookmark_count is None
        assert info.has_outline is None and info.outline == OutlineReport()
    compact = bytearray(hn_b(1))
    put_u32(compact, 0x88, 0)
    info = inspect(BytesSource(bytes(compact)), Limits(), options=InspectOptions(structure=True))
    assert info.structure is not None and info.structure.page_row_bytes == 12
    assert info.structure.application_info is None
    reader = Hnc8Reader.open(BytesSource(bytes(compact)), Limits())
    assert reader.page_row_bytes == 12


def test_file_sources_are_inspected_like_byte_sources(tmp_path) -> None:
    path = tmp_path / "doc.hn"
    path.write_bytes(image_hn_with_bookmarks(2))
    with FileSource(path) as source:
        info = inspect(source, Limits(), options=listing())
    assert info.bookmarks is not None and [b.title for b in info.bookmarks] == ["Root", "Leaf"]
    assert NEVER_CANCEL.is_cancelled() is False


def test_a_short_kdh_input_reports_its_shorter_signature() -> None:
    """inspect.rs:137-146: at most size bytes of the signature are read, so a shorter
    input is diagnosed, not refused as truncated."""
    for size in (0, 1, 31):
        data = KDH_HEADER_SIGNATURE[:size]
        info = inspect(
            BytesSource(data),
            Limits(),
            options=InspectOptions(format=InputFormat.KDH, structure=True),
        )
        assert info.structure == KdhStructure(data, False)


def test_page_records_need_both_a_variant_and_a_page_count() -> None:
    """inspect.rs:296-298: inspect_pages reports nothing unless the summary carries
    both the variant and the page count."""
    recorder = Recorder()
    for variant, count in ((Variant.C8, None), (None, 3)):
        info = DocumentInfo(InputFormat.HN, variant=variant, page_count=count)
        assert inspect_pages(BytesSource(b""), info, Limits(), NEVER_CANCEL, recorder) is False
    assert recorder.calls == []


def test_a_page_row_read_failure_ends_the_page_report() -> None:
    """inspect.rs:302-311 with 336-341: an I/O failure while reading a page row would
    repeat on every page, so it ends the report instead of being reported for one page."""

    class FailingRow:
        """The document, whose reads from the page index on fail like a drive."""

        def __init__(self, data: bytes, fail_from: int) -> None:
            self._data = data
            self._fail_from = fail_from

        def size(self) -> int:
            return len(self._data)

        def read_at(self, offset: int, length: int) -> bytes:
            if offset >= self._fail_from:
                raise OSError(errno.EIO, "row unreadable")
            return self._data[offset : offset + length]

    data = image_hn_with_bookmarks(0)
    info = inspect(BytesSource(data), Limits())
    recorder = Recorder()
    with pytest.raises(IoFailureError) as failed:
        inspect_pages(FailingRow(data, 0x15C), info, Limits(), NEVER_CANCEL, recorder)
    assert failed.value.kind is ErrorKind.IO
    # The report began, but no page was reported: the failure ended it.
    assert recorder.calls == [("begin",)]


def test_outline_collection_accounts_titles_by_their_utf8_bytes() -> None:
    """inspect.rs:239-243 with gb18030.rs:19: the Rust decoder reserves the byte length
    of the title, so a retained title costs at least its UTF-8 form, not its characters."""
    title = "知网" * 40
    assert (len(title), title_capacity(title)) == (80, 240)
    collected = Collected(1, Limits(max_allocation_bytes=32 + 240))
    collected.visit(Bookmark(0, title, 0))
    with pytest.raises(LimitExceededError) as refused:
        Collected(1, Limits(max_allocation_bytes=32 + 239)).visit(Bookmark(0, title, 0))
    assert (refused.value.resource, refused.value.limit, refused.value.attempted) == (
        "allocation bytes",
        32 + 239,
        32 + 240,
    )
