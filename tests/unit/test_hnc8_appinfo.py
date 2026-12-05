"""The C8 application-info package: trailer, lengths, zlib stream, XML scanner and report.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/hnc8/appinfo/tests.rs` (MIT
licence): the ten tests of the package reader and its XML scanner, plus the two
application-info cases of `crates/caj2pdf-cli/tests/cli.rs` that reach the core
reader (a stored zlib package read or ignored, and an opaque trailer whose package
is defective).  Every test states its source bytes and the expected values, or
the defect's field and reason, or the error kind.

Fixtures: `c8()` is a one-page C8 header and page index followed by a short
invented page body; `deflate` is one zlib stream; `framed` appends the declared
decoded and compressed lengths, the stream and the `APPINFOSIGN <start>` trailer;
`package` frames the deflated XML after `c8()`.  `read` opens a reader over the
bytes and returns `application_info`; `defect_of` is the defect of a refused
package; `xml_error` is the reason of a package whose XML is refused.  The XML
text is invented; no document values or bytes are used.
"""

from __future__ import annotations

import zlib

import pytest

from caj2pdf_py.core.error import Caj2pdfError, ErrorKind
from caj2pdf_py.core.hnc8 import Hnc8Reader, application_info_tail
from caj2pdf_py.core.hnc8.appinfo import (
    MAX_APPLICATION_INFO_BYTES,
    MAX_APPLICATION_INFO_FIELD_BYTES,
    ApplicationInfo,
    ApplicationInfoDefect,
    ApplicationInfoReport,
    ApplicationInfoStatus,
    application_info,
    application_info_report,
)
from caj2pdf_py.core.hnc8.structure import TEXT_DECODER_RESERVATION_BYTES
from caj2pdf_py.core.iosrc import NEVER_CANCEL, BytesSource, CancelAfter, Cancellation
from caj2pdf_py.core.limits import Limits

VALID = (
    "\ufeff<?xml version='1.0' encoding='utf-8' ?> \n"
    "<!-- invented -->\n<Package>\n<Note-Package>\n"
    "<NoteItems Author=\"a > b\" ReadOnly='0'>\n"
    '<Item Type="1"><RC l="1" t="2"/><Item Type="2"/></Item>\n'
    '<Item Type="1"><RC l="1"/><Item Type="2"/></Item>\n'
    "</NoteItems>\n<NoteItems><Item/></NoteItems>\n</Note-Package >\n"
    "<FileProperty-Package>\n<DOI> X&amp;Y&#x41;&#66;&lt;&gt;&quot;&apos; </DOI>"
    "<SCODE><![CDATA[S]]></SCODE><PCODE>P</PCODE>\n"
    "<DURL><![CDATA[ http://example.invalid/a?b&c ]]></DURL>\n"
    "</FileProperty-Package>\n<Item/><DOI>ignored path</DOI>\n</Package>\n<?trailing pi?>\n"
)
"""The Rust test's valid package: a BOM, a declaration, a comment, two NoteItems
holding three Items, a DOI with every entity kind, a CDATA DURL and two elements
outside the admitted paths."""

VALID_BYTES = VALID.encode("utf-8")
VALID_INFO = ApplicationInfo("X&YAB<>\"'", "http://example.invalid/a?b&c", 3)


class Flag:
    """A cancellation signal that can be switched on and off."""

    def __init__(self, cancelled: bool) -> None:
        self.cancelled = cancelled

    def set(self, cancelled: bool) -> None:
        self.cancelled = cancelled

    def is_cancelled(self) -> bool:
        return self.cancelled


def c8() -> bytearray:
    """One-page C8 header and page index (0x50 + 20 bytes), then a short invented body."""
    data = bytearray(0x50 + 20)
    data[0] = 0xC8
    data[8] = 1
    return data + b"invented page body"


def deflate(xml: bytes) -> bytes:
    """One zlib stream of `xml`."""
    return zlib.compress(xml)


def framed(document: bytes | bytearray, decoded: int, stream: bytes) -> bytes:
    """Append `[decoded][compressed][stream]APPINFOSIGN <start>` to `document`."""
    start = len(document)
    tail = bytearray(decoded.to_bytes(4, "little"))
    tail += len(stream).to_bytes(4, "little")
    tail += stream
    tail += f"APPINFOSIGN {start}".encode()
    return bytes(document) + bytes(tail)


def package(xml: str | bytes) -> bytes:
    """`c8()` followed by the deflated `xml` as a framed package."""
    xml_bytes = xml.encode("utf-8") if isinstance(xml, str) else xml
    return framed(c8(), len(xml_bytes), deflate(xml_bytes))


def read_with(data: bytes, limits: Limits, cancellation: Cancellation) -> ApplicationInfo | None:
    reader = Hnc8Reader.open(BytesSource(data), limits, cancellation)
    return application_info(reader)


def read(data: bytes) -> ApplicationInfo | None:
    return read_with(data, Limits(), NEVER_CANCEL)


def defect_of(data: bytes, limits: Limits | None = None) -> ApplicationInfoDefect:
    """The defect of a package that is refused."""
    with pytest.raises(Caj2pdfError) as rejected:
        read_with(data, Limits() if limits is None else limits, NEVER_CANCEL)
    return ApplicationInfoDefect.from_error(rejected.value)


def xml_error(xml: str) -> str:
    """The reason of a package whose XML the scanner refuses."""
    found = defect_of(package(xml))
    assert found.field == "application-info XML", xml
    return found.reason


def field_of(error: Caj2pdfError) -> str:
    return error.reason.split(": ", 1)[0]


def doi_field(text: str) -> str:
    """A package whose only value is a DOI holding `text`."""
    return "<Package><FileProperty-Package><DOI>" + text + "</DOI></FileProperty-Package></Package>"


def test_valid_package_yields_selected_fields_only() -> None:
    """`package(VALID)`: see `VALID`.

    Expected: the DOI with its entities decoded and trimmed (`X&YAB<>"'`), the CDATA
    URL trimmed (`http://example.invalid/a?b&c`) and three notes; the Items and the DOI
    outside the admitted paths contribute nothing.  With 7-byte I/O chunks, which split
    the trailer and the stream reads, the result is the same.
    """
    info = read(package(VALID))
    assert info == VALID_INFO
    assert read_with(package(VALID), Limits(io_chunk_bytes=7), NEVER_CANCEL) == info


@pytest.mark.parametrize(
    "xml",
    [
        "<Package/>",
        '<?xml version="1.0"?><Package><FileProperty-Package><DOI/><DURL> \t</DURL>'
        "</FileProperty-Package></Package>",
    ],
    ids=["empty-package", "empty-values"],
)
def test_empty_and_missing_values_are_none(xml: str) -> None:
    """An empty `Package`, and one whose DOI is empty and whose DURL holds white space.

    Expected: no DOI, no URL and no note.
    """
    assert read(package(xml)) == ApplicationInfo()


def test_absent_trailers_and_other_variants_have_no_package() -> None:
    """Three sources without a package: `c8()` alone; `c8()` followed by forty digits;
    and an HN-A document with one page whose well-formed tail frames `VALID`.

    Expected: `None` for each.  The HN-A tail is well formed, as the same tail after
    the C8 document shows, so only the variant keeps HN-A from being read.
    """
    assert read(bytes(c8())) is None
    assert read(bytes(c8()) + b"7" * 40) is None
    hna = bytearray(0x15C + 20)
    hna[0:8] = b"HN\0\0\x90\x01\0\0"
    hna[0x90] = 1
    assert read(framed(hna, len(VALID_BYTES), deflate(VALID_BYTES))) is None
    assert read(framed(c8(), len(VALID_BYTES), deflate(VALID_BYTES))) == VALID_INFO


@pytest.mark.parametrize(
    ("suffix", "reason"),
    [
        (b"APPINFOSIGN x", "marker is not followed by a final decimal offset"),
        (b"APPINFOSIGN7", "marker is not followed by a final decimal offset"),
        (b"APPINFOSIGN 99999999999999999999", "offset overflows 64 bits"),
    ],
)
def test_malformed_trailers_are_located(suffix: bytes, reason: str) -> None:
    """`c8()` followed by a marker that is not followed by a final decimal offset, or by
    a twenty-digit one.

    Expected: a defect at the end of the document naming `application-info trailer`
    and the reason.
    """
    end = len(c8())
    found = defect_of(bytes(c8()) + suffix)
    assert (found.offset, found.field, found.reason) == (
        end,
        "application-info trailer",
        reason,
    ), suffix


def test_declared_offsets_and_lengths_are_checked_against_the_file() -> None:
    """Five packages whose framing does not match the file, and two declared lengths
    above the ceiling.

    A trailer naming offset 10 (inside the header and page index), 999 (beyond the
    file) and a start seven bytes before the marker; a package with a zero byte
    inserted before its marker, so the compressed length no longer ends there; and a
    declared decoded length of zero.  Expected: each names `application-info lengths`
    with the kind malformed, truncated, truncated, malformed and malformed.  A decoded
    length of `MAX_APPLICATION_INFO_BYTES + 1` is the limit `application-info
    decoded bytes`; a compressed length of that size is the limit `application-info
    compressed bytes` located at the package start.
    """
    lengths = "application-info lengths"
    stream = deflate(VALID_BYTES)
    short = c8()
    start = len(short)
    short += bytes(7)
    short += f"APPINFOSIGN {start}".encode()
    gap = bytearray(framed(c8(), len(VALID_BYTES), stream))
    gap.insert(len(gap) - len(f"APPINFOSIGN {len(c8())}"), 0)
    cases = [
        (bytes(c8()) + b"APPINFOSIGN 10", "malformed"),
        (bytes(c8()) + b"APPINFOSIGN 999", "truncated"),
        (bytes(short), "truncated"),
        (bytes(gap), "malformed"),
        (framed(c8(), 0, stream), "malformed"),
    ]
    for data, kind in cases:
        with pytest.raises(Caj2pdfError) as rejected:
            read(data)
        error = rejected.value
        assert (field_of(error), error.kind.value) == (lengths, kind), error
    huge = bytearray(framed(c8(), 1, stream))
    huge[len(c8()) : len(c8()) + 4] = (MAX_APPLICATION_INFO_BYTES + 1).to_bytes(4, "little")
    found = defect_of(bytes(huge))
    assert (found.field, found.reason) == ("application-info decoded bytes", "limit")
    wide = c8()
    start = len(wide)
    wide += (1).to_bytes(4, "little")
    wide += (MAX_APPLICATION_INFO_BYTES + 1).to_bytes(4, "little")
    wide += f"APPINFOSIGN {start}".encode()
    found = defect_of(bytes(wide))
    assert (found.offset, found.field) == (start, "application-info compressed bytes")


def test_stream_defects_are_rejected_without_partial_values() -> None:
    """Six packages whose zlib stream does not frame the declared lengths.

    A stream with a corrupted header; one cut by six bytes; a declared length of four
    with an empty stream; a declared decoded length one below, and one above, the
    output; and a stream with one trailing byte.  Expected: each names
    `application-info zlib stream` with the reason listed below, at or after the
    first byte of the stream.  (The offset within the stream is the zlib backend's
    and is not compared with the reference.)
    """
    field = "application-info zlib stream"
    stream = deflate(VALID_BYTES)
    corrupt = bytearray(stream)
    corrupt[2] = 0xFF
    corrupt[3] = 0xFF
    first_stream_byte = len(c8()) + 8
    for data, reason in [
        (framed(c8(), len(VALID_BYTES), bytes(corrupt)), "invalid stream or checksum"),
        (framed(c8(), len(VALID_BYTES), stream[:-6]), "truncated stream"),
        (framed(c8(), 4, b""), "truncated stream"),
        (framed(c8(), len(VALID_BYTES) - 1, stream), "output exceeds the declared length"),
        (framed(c8(), len(VALID_BYTES) + 1, stream), "stream ends before the declared lengths"),
        (framed(c8(), len(VALID_BYTES), stream + b"\0"), "stream ends before the declared lengths"),
    ]:
        found = defect_of(data)
        assert (found.field, found.reason) == (field, reason), found
        assert found.offset >= first_stream_byte, found


def test_allocation_limits_and_cancellation_are_reported() -> None:
    """An allocation limit 64 bytes above the decoder reservation; cancellation at each
    query of a complete read; and a signal switched on after the reader was opened.

    Expected: the limit refuses the package as the limit `application-info allocation
    bytes`; cancelling at any query of a complete read is a Cancelled error (more
    than two of the queries are checked inside the read); the switched-on signal
    fails `application_info` at byte 0 with Cancelled.
    """
    limits = Limits(io_chunk_bytes=4096, max_allocation_bytes=TEXT_DECODER_RESERVATION_BYTES + 64)
    found = defect_of(package(VALID), limits)
    assert (found.field, found.reason) == ("application-info allocation bytes", "limit")
    counter = CancelAfter.never()
    assert read_with(package(VALID), Limits(), counter) == VALID_INFO
    cancelled = 0
    for allowed in range(counter.queries):
        with pytest.raises(Caj2pdfError) as rejected:
            read_with(package(VALID), Limits(), CancelAfter(allowed))
        assert rejected.value.kind is ErrorKind.CANCELLED, allowed
        cancelled += 1
    assert cancelled > 2, cancelled
    flag = Flag(False)
    reader = Hnc8Reader.open(BytesSource(package(VALID)), Limits(), flag)
    flag.set(True)
    with pytest.raises(Caj2pdfError) as rejected:
        application_info(reader)
    assert (rejected.value.offset, rejected.value.kind) == (0, ErrorKind.CANCELLED)


@pytest.mark.parametrize(
    ("xml", "reason"),
    [
        ("x<Package/>", "text outside the root element"),
        ("<Package/>x", "text outside the root element"),
        ("<?xml version='1.0'", "unterminated processing instruction"),
        ("<?xml encoding='GBK'?><Package/>", "declared encoding is not UTF-8"),
        ("<?xml encoding=GBK?><Package/>", "declared encoding is not UTF-8"),
        ("<?xml encoding?><Package/>", "declared encoding is not UTF-8"),
        ("<?xml encoding='utf-8?><Package/>", "declared encoding is not UTF-8"),
        ("<!-- open <Package/>", "unterminated comment"),
        ("<Package><![CDATA[x</Package>", "unterminated character data"),
        ("<![CDATA[x]]><Package/>", "character data outside the root element"),
        ("<!DOCTYPE p><Package/>", "declarations are not accepted"),
        ("<Package></Package", "unterminated end tag"),
        ("<Package></Other>", "end tag does not match the open element"),
        ("</Package>", "end tag does not match the open element"),
        ("<Other/>", "root element is not one Package"),
        ("<Package/><Package/>", "root element is not one Package"),
        (
            "<Package><FileProperty-Package><DOI><b/></DOI></FileProperty-Package></Package>",
            "unexpected element inside DOI or DURL",
        ),
        (
            "<Package><FileProperty-Package><DURL/><DURL/></FileProperty-Package></Package>",
            "duplicate DOI or DURL",
        ),
        (" ", "root element is missing or unclosed"),
        ("<Package>", "root element is missing or unclosed"),
    ],
)
def test_package_markup_outside_the_admitted_subset_is_rejected(xml: str, reason: str) -> None:
    """Each refused XML construct (appinfo/tests.rs:293-341): text or character data
    outside the root, an unterminated instruction, comment, character data or end tag,
    a declaration that does not name UTF-8, a DOCTYPE, a mismatched end tag, a root that
    is not one `Package`, an element inside DOI or DURL, a duplicate DURL, and a
    missing or unclosed root.

    Expected: the Malformed reason of the construct, in the `application-info XML`
    field.
    """
    assert xml_error(xml) == reason, xml


def test_a_package_that_is_not_utf8_is_refused() -> None:
    """A package of the three bytes `<`, 0xFF, `>`.

    Expected: `package is not UTF-8`.
    """
    found = defect_of(framed(c8(), 3, deflate(b"<\xff>")))
    assert found.reason == "package is not UTF-8"


def test_elements_nest_at_most_sixteen_deep() -> None:
    """`<Package>` followed by sixteen `<a>` elements, and by fifteen closed ones.

    Expected: the sixteenth nested element is `elements nest too deeply`; fifteen
    nested elements (a depth of sixteen with the root) are read.
    """
    assert xml_error("<Package>" + "<a>" * 16) == "elements nest too deeply"
    fifteen = "<Package>" + "<a>" * 15 + "</a>" * 15 + "</Package>"
    assert read(package(fifteen)) == ApplicationInfo()


@pytest.mark.parametrize(
    "tag",
    [
        "<>",
        "< Package/>",
        "<Package",
        "<Package a>",
        "<Package a=b>",
        '<Package ="b">',
        '<Package a="x<y">',
        '<Package a="x"b="y">',
        '<Package a="open>',
        "<Package/ >",
        "<Package a = >",
    ],
)
def test_malformed_start_tags_are_refused(tag: str) -> None:
    """Eleven start tags that are not well formed (appinfo/tests.rs:356-370): no name, a
    space before the name, no closing `>`, an attribute without a value, an unquoted
    value, no attribute name, `<` inside a quoted value, no space between attributes,
    an unterminated value, a space after `/`, and no value after `a =`.

    Expected: `malformed start tag`.
    """
    assert xml_error(tag) == "malformed start tag", tag


def test_entities_and_field_sizes_are_bounded() -> None:
    """A DOI with an unterminated reference; nine unknown entities or character
    references; a DOI of exactly 4096 bytes; and three values beyond it.

    Expected: `a&amp` is `unterminated entity reference`; `&nbsp;`, `&#;`, `&#x;`,
    `&#0;`, `&#+5;`, `&#xD800;`, `&#x+1;`, `&#X41;` and `&#99999999999;` are
    `unknown entity or character reference`; the 4096-byte DOI is read; 4097 bytes,
    4096 bytes plus `&amp;` and a 4097-byte CDATA are the limit `application-info field
    bytes`.
    """
    assert xml_error(doi_field("a&amp")) == "unterminated entity reference"
    for reference in [
        "&nbsp;",
        "&#;",
        "&#x;",
        "&#0;",
        "&#+5;",
        "&#xD800;",
        "&#x+1;",
        "&#X41;",
        "&#99999999999;",
    ]:
        assert xml_error(doi_field(reference)) == "unknown entity or character reference", reference
    longest = "d" * MAX_APPLICATION_INFO_FIELD_BYTES
    info = read(package(doi_field(longest)))
    assert info is not None and info.doi == longest
    assert len(info.doi) == MAX_APPLICATION_INFO_FIELD_BYTES
    for text in [longest + "e", longest + "&amp;", f"<![CDATA[{longest}e]]>"]:
        found = defect_of(package(doi_field(text)))
        assert (found.field, found.reason) == ("application-info field bytes", "limit"), text[:16]


def test_field_ceiling_counts_utf8_bytes_over_many_pieces() -> None:
    """The field ceiling counts UTF-8 bytes, not characters or pieces.

    A DOI of 2048 two-byte characters is exactly 4096 bytes and is read; one more
    byte is the limit "application-info field bytes".  A DOI built from 4000 entity
    references, one piece per reference, is read with every piece kept: the ceiling
    is checked against a running byte count, not by re-measuring the pieces appended
    so far.
    """
    half = MAX_APPLICATION_INFO_FIELD_BYTES // 2
    info = read(package(doi_field("\u00e9" * half)))
    assert info is not None and len(info.doi) == half
    assert len(info.doi.encode("utf-8")) == MAX_APPLICATION_INFO_FIELD_BYTES
    found = defect_of(package(doi_field("\u00e9" * half + "e")))
    assert (found.field, found.reason) == ("application-info field bytes", "limit")
    info = read(package(doi_field("&amp;" * 4000)))
    assert info is not None and info.doi == "&" * 4000


def test_defects_display_their_location_and_reason() -> None:
    """A package whose root is `<Other/>`.

    Expected: the defect displays as `ignored C8 application-info package at byte
    <package start + 8>: application-info XML: root element is not one Package`; a
    report without a package has the status Absent.
    """
    found = defect_of(package("<Other/>"))
    assert str(found) == (
        f"ignored C8 application-info package at byte {len(c8()) + 8}: "
        "application-info XML: root element is not one Package"
    )
    assert ApplicationInfoReport().status is ApplicationInfoStatus.ABSENT


def test_report_keeps_a_read_package_and_turns_a_defect_into_a_warning() -> None:
    """`application_info_report` on `package(VALID)`, on `package("<Other/>")`, on
    `c8()` alone, and on a reader whose signal is switched on after it was opened.

    Expected: Read with the values; Ignored with the defect and no values; Absent;
    and only the cancellation is an error.
    """
    reader = Hnc8Reader.open(BytesSource(package(VALID)), Limits(), NEVER_CANCEL)
    assert application_info_report(reader) == ApplicationInfoReport(
        VALID_INFO, ApplicationInfoStatus.READ, None
    )
    reader = Hnc8Reader.open(BytesSource(package("<Other/>")), Limits(), NEVER_CANCEL)
    report = application_info_report(reader)
    assert report.info is None and report.status is ApplicationInfoStatus.IGNORED
    assert report.defect is not None
    assert report.defect.reason == "root element is not one Package"
    reader = Hnc8Reader.open(BytesSource(bytes(c8())), Limits(), NEVER_CANCEL)
    assert application_info_report(reader) == ApplicationInfoReport()
    flag = Flag(False)
    reader = Hnc8Reader.open(BytesSource(package(VALID)), Limits(), flag)
    flag.set(True)
    with pytest.raises(Caj2pdfError) as rejected:
        application_info_report(reader)
    assert rejected.value.kind is ErrorKind.CANCELLED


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


def test_a_stored_zlib_package_is_read_or_ignored_with_its_location() -> None:
    """The CLI cases that reach the reader (cli.rs:1017-1049): the same XML in a stored
    zlib block, framed with its own length and with a decoded length one byte too many.

    Expected: the first package is read (one note, the DOI and the URL); the second is
    ignored with the defect at the byte where the stream ends before the declared
    length: the package start plus 8 and the stream length, with the reason
    `application-info zlib stream: stream ends before the declared lengths`.
    """
    xml = (
        b"<Package><Note-Package><NoteItems><Item/></NoteItems></Note-Package>"
        b"<FileProperty-Package><DOI>INVENTED:1</DOI><DURL>http://example.invalid/x</DURL>"
        b"</FileProperty-Package></Package>"
    )
    stream = stored_zlib(xml)
    start = len(c8())
    read_report = application_info_report(
        Hnc8Reader.open(BytesSource(framed(c8(), len(xml), stream)), Limits(), NEVER_CANCEL)
    )
    assert read_report == ApplicationInfoReport(
        ApplicationInfo("INVENTED:1", "http://example.invalid/x", 1),
        ApplicationInfoStatus.READ,
        None,
    )
    broken = application_info_report(
        Hnc8Reader.open(BytesSource(framed(c8(), len(xml) + 1, stream)), Limits(), NEVER_CANCEL)
    )
    assert broken.info is None and broken.status is ApplicationInfoStatus.IGNORED
    assert broken.defect is not None
    assert (broken.defect.offset, broken.defect.field, broken.defect.reason) == (
        start + 8 + len(stream),
        "application-info zlib stream",
        "stream ends before the declared lengths",
    )


def test_an_opaque_trailer_is_located_but_its_package_is_only_a_warning() -> None:
    """The CLI case of cli.rs:1904-1920: `c8()` followed by `opaque APPINFOSIGN <start>`.

    The trailer is well formed, but the seven bytes between the declared start and the
    marker are fewer than the eight-byte length header.  Expected: the structure tail
    reports the start and the trailer's length; the package report is Ignored with the
    defect at the marker, naming `application-info lengths` and `truncated`.
    """
    start = len(c8())
    data = bytes(c8()) + f"opaque APPINFOSIGN {start}".encode()
    reader = Hnc8Reader.open(BytesSource(data), Limits(), NEVER_CANCEL)
    tail = application_info_tail(reader)
    assert tail is not None and (tail.offset, tail.length) == (start, len(data) - start)
    report = application_info_report(reader)
    assert report.info is None and report.status is ApplicationInfoStatus.IGNORED
    assert report.defect is not None
    assert (report.defect.offset, report.defect.field, report.defect.reason) == (
        start + 7,
        "application-info lengths",
        "truncated",
    )


def test_cancellation_is_checked_before_every_inflate_step_even_without_a_read() -> None:
    """appinfo.rs:315-319: the inflater checks the signal at the top of every step.  A
    stream cut before its checksum ends after one read and one output step, so
    the second step has no read before it: only that check turns a cancellation
    into the Cancelled error at the stream's end instead of the stalled-stream
    defect.

    The checkpoints, counted from zero: opening the container (0-10), the variant
    check (11), the trailer read (12, 13), the length words (14, 15), the first
    step (16), the stream read (17, 18) and the second step (19)."""
    xml = b"<Package><FileProperty-Package><DOI>D</DOI></FileProperty-Package></Package>"
    stream = zlib.compress(xml)[:-4]
    data = framed(c8(), len(xml), stream)
    marker = len(c8()) + 8 + len(stream)
    for allowed in range(20):
        with pytest.raises(Caj2pdfError) as rejected:
            read_with(data, Limits(), CancelAfter(allowed))
        assert rejected.value.kind is ErrorKind.CANCELLED, allowed
    with pytest.raises(Caj2pdfError) as stalled:
        read_with(data, Limits(), NEVER_CANCEL)
    assert (stalled.value.kind, stalled.value.offset, stalled.value.reason) == (
        ErrorKind.MALFORMED,
        marker,
        "application-info zlib stream: truncated stream",
    )
