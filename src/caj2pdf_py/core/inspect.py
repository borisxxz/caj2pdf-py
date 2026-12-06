"""The `inspect` operation: bounded document metadata, its text and JSON reports
and the per-page structure report.

Ported from caj2pdf-rust (MIT licence): `crates/caj2pdf-core/src/operations/inspect.rs`
(`InspectOptions`, `Structure`, `DocumentInfo`, `inspect`, `inspect_hnc8`,
`PageVisitor`, `inspect_pages`, `page_error`) and the report writers of
`crates/caj2pdf-cli/src/report.rs` (`SCHEMA_VERSION`, `write_text`,
`write_json`, `write_tree`, `Pages`, `write_warnings`,
`write_application_info_warning`) together with `unsupported_reason` of
`crates/caj2pdf-cli/src/document.rs:22-28`.

The family is detected unless `InspectOptions.format` names it, and is reported
to `Progress.format`; an empty or unrecognized input is refused with
"unsupported input format".  This build reads PDF, CAJ, KDH, HN and C8 with the
ported readers; NH, TEB and CAA report their format and `None` for every count.
`CONVERTIBLE_FORMATS` contains `PDF`, `CAJ`, `KDH`, `HN` and `C8`, so
`conversion_supported` is `true` for them (text report: `"supported"` for
PDF/CAJ/KDH, `"experimental"` for HN/C8) and `false` with an
`unsupported_reason` for `NH`, `TEB`, and `CAA`.  Both `index_pdf` and
`read_outline` are exported.

Rust writes a report to a `Write` sink and returns `io::Result`; here a report
is written as UTF-8 to a `ByteSink` and the sink's `OSError` propagates for
the caller to word.  The JSON form follows serde_json's compact layout with
the escapes of the reference (backspace and form feed as `\u0008` and
`\u000c`, every other character as UTF-8), written member by member in the
documented field order.
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass, field
from typing import Protocol

from .bookmarks import Bookmark, BookmarkVisitor, Collected, CountingVisitor, page_number
from .caj import parse_metadata as parse_caj_metadata
from .detect import Detection, InputFormat, Observer, Progress, refused
from .error import (
    U64_MAX,
    Caj2pdfError,
    ErrorKind,
)
from .hnc8 import (
    ApplicationInfoTail,
    Header,
    Hnc8Reader,
    ImageRecord,
    OutlineReport,
    PageRecord,
    TextStructure,
    Variant,
    application_info_tail,
    declared_bookmark_count,
    inspect_text,
    visit_bookmarks,
)
from .hnc8.appinfo import (
    ApplicationInfo,
    ApplicationInfoDefect,
    ApplicationInfoReport,
    ApplicationInfoStatus,
    application_info_report,
)
from .iosrc import (
    NEVER_CANCEL,
    ByteCounter,
    ByteSink,
    Cancellation,
    CountingSource,
    RangedSource,
    read_exact_at,
)
from .kdh import HEADER_SIGNATURE as KDH_HEADER_SIGNATURE
from .kdh import KdhPdfSource
from .limits import Limits
from .pdf import PdfIndex, pdf_range

__all__ = [
    "CONVERTIBLE_FORMATS",
    "KDH_HEADER_SIGNATURE",
    "MAX_OUTLINE_DEPTH",
    "SCHEMA_VERSION",
    "ApplicationInfo",
    "ApplicationInfoDefect",
    "ApplicationInfoReport",
    "ApplicationInfoStatus",
    "Bookmark",
    "BookmarkVisitor",
    "DocumentInfo",
    "Hnc8Structure",
    "InspectOptions",
    "KdhStructure",
    "PageVisitor",
    "Pages",
    "Structure",
    "application_info_report",
    "conversion_supported",
    "index_pdf",
    "inspect",
    "inspect_pages",
    "page_error",
    "printable",
    "read_outline",
    "signature_text",
    "unsupported_reason",
    "write_application_info_warning",
    "write_json",
    "write_text",
    "write_warnings",
]

SCHEMA_VERSION = 1
"""Version of the JSON report (report.rs:15)."""

MAX_OUTLINE_DEPTH = 64
"""The initial validated HN-A outline depth (inspect.rs:199, 203)."""

CONVERTIBLE_FORMATS: frozenset[InputFormat] = frozenset(
    {InputFormat.PDF, InputFormat.CAJ, InputFormat.KDH, InputFormat.HN, InputFormat.C8}
)
"""The families this build can convert to PDF.

Supports PDF pass-through/TTKN, CAJ reconstruction, KDH decoding, and
image-based HN/C8 composition. `conversion_supported`, `unsupported_reason` and
the `Conversion:` line all follow this set, so the report never claims a route
this build lacks.
"""


# --- Options and result types (inspect.rs:18-92) ---


@dataclass(frozen=True)
class InspectOptions:
    """What `inspect` reads besides the summary (inspect.rs:18-27)."""

    format: InputFormat | None = None
    """The input family; `None` detects it from the leading signature.  An explicit
    family skips detection, so an explicit PDF must start with its header."""

    bookmarks: bool = False
    """List the outline entries where the format has a readable outline (CAJ and
    HN-A in this build); otherwise they are only counted."""

    structure: bool = False
    """Read the document-level `Structure` for a per-page report."""


@dataclass(frozen=True)
class KdhStructure:
    """The leading wrapper bytes of a KDH input, at most 32, and whether they
    are the supported signature (`Structure::Kdh`, inspect.rs:33-35)."""

    signature: bytes
    supported: bool


@dataclass(frozen=True)
class Hnc8Structure:
    """The HN/C8 page-index layout and application-info tail (`Structure::Hnc8`,
    inspect.rs:36-41)."""

    header: Header
    page_row_bytes: int
    application_info: ApplicationInfoTail | None


Structure = KdhStructure | Hnc8Structure
"""Structure-only document facts; never document text (`Structure`, inspect.rs:30-41)."""


@dataclass
class DocumentInfo:
    """Bounded summary returned by `inspect` (inspect.rs:44-70).

    A field is `None` when the family has no reader for it in this build or the
    value is unknown; the HN-A fields follow the validation of the outline.
    """

    format: InputFormat
    variant: Variant | None = None
    """The measured HN/C8 container layout; `None` for other families."""

    page_count: int | None = None
    """`None` for a family this build cannot read."""

    has_outline: bool | None = None
    """Whether the document has an outline; `None` when unknown."""

    bookmark_count: int | None = None
    """Outline entries written after validation (HN-A); `None` if not counted."""

    bookmarks: list[Bookmark] | None = None
    """The listed outline, with `InspectOptions.bookmarks`, for HN-A."""

    outline: OutlineReport = field(default_factory=OutlineReport)
    """HN-A entries skipped or clamped while reading the outline; empty otherwise."""

    application_info: ApplicationInfoReport = field(default_factory=ApplicationInfoReport)
    """The C8 application-info package; absent for other families.  A defective
    package is reported here, not as an error."""

    structure: Structure | None = None
    """Read only with `InspectOptions.structure`, for KDH and HN/C8."""

    input_bytes_read: int = 0
    """Input bytes read, detection included."""

    @classmethod
    def unknown(cls, format: InputFormat) -> DocumentInfo:
        """A summary that knows only the family (inspect.rs:73-86)."""
        return cls(format)


def conversion_supported(format: InputFormat) -> bool:
    """Whether this build has a conversion route for `format` (`CONVERTIBLE_FORMATS`)."""
    return format in CONVERTIBLE_FORMATS


def unsupported_reason(format: InputFormat) -> str | None:
    """Why this version does not convert a recognized format (document.rs:22-28).

    Returns `"target-descriptor"` for CAA, `"not-implemented"` for any other
    family outside `CONVERTIBLE_FORMATS`, and `None` for convertible families.
    """
    if format is InputFormat.CAA:
        return "target-descriptor"
    if format not in CONVERTIBLE_FORMATS:
        return "not-implemented"
    return None


# --- inspect (inspect.rs:101-209) ---


def inspect(
    source: RangedSource,
    limits: Limits,
    cancellation: Progress | Cancellation = NEVER_CANCEL,
    options: InspectOptions | None = None,
) -> DocumentInfo:
    """Read bounded document metadata without writing or decoding any page
    (inspect.rs:101-120).

    The family is detected unless `options.format` names it, and reported to
    `Progress.format`; an empty or unrecognized input is refused.  HN/C8
    metadata and outlines are read; the other families report only their
    family in this build.  `cancellation` is the caller's `Progress`, or a
    bare `Cancellation` such as `NEVER_CANCEL`, which reports nothing.
    """
    if options is None:
        options = InspectOptions()
    observer = Observer(cancellation)
    tracked = observer.track(source)
    detection = observer.resolve(tracked, options.format, limits)
    read = ByteCounter()
    info = _read_info(CountingSource(tracked, read), detection, options, limits, observer)
    info.input_bytes_read = min(read.value + detection.bytes_read, U64_MAX)
    return info


def _read_info(
    source: RangedSource,
    detection: Detection,
    options: InspectOptions,
    limits: Limits,
    observer: Observer,
) -> DocumentInfo:
    """Fill a summary for the detected family (inspect.rs:122-169).

    PDF, CAJ, KDH, HN and C8 are read and validated; NH, TEB and CAA report
    only their family.
    """
    info = DocumentInfo.unknown(detection.format)
    if detection.format is InputFormat.PDF:
        span = pdf_range(source.size(), detection.header_offset)
        index = PdfIndex.open(source, span, limits, observer)
        info.page_count = len(index.pages)
        info.has_outline = index.has_outlines
    elif detection.format is InputFormat.CAJ:
        metadata = parse_caj_metadata(source, limits, observer)
        info.page_count = metadata.page_count
        info.has_outline = bool(metadata.bookmarks)
        info.bookmark_count = len(metadata.bookmarks)
        if options.bookmarks:
            info.bookmarks = metadata.bookmarks
    elif detection.format is InputFormat.KDH:
        if options.structure:
            # A different signature is reported instead of an error, so that it
            # can be diagnosed.
            length = min(source.size(), len(KDH_HEADER_SIGNATURE))
            signature = read_exact_at(source, 0, length, limits, observer)
            supported = signature == KDH_HEADER_SIGNATURE
            info.structure = KdhStructure(signature, supported)
            if not supported:
                return info
        decoded = KdhPdfSource.open(source, limits, observer)
        index = PdfIndex.open(decoded, pdf_range(decoded.size(), 0), limits, observer)
        info.page_count = len(index.pages)
        info.has_outline = index.has_outlines
    elif detection.format in (InputFormat.HN, InputFormat.C8):
        _inspect_hnc8(source, info, options, limits, observer)
    return info


def read_outline(
    source: RangedSource,
    limits: Limits,
    cancellation: Progress | Cancellation = NEVER_CANCEL,
) -> list[Bookmark]:
    """Read CAJ outline entries from a detected CAJ source (`inspect.rs:345-356`).

    Refuses any non-CAJ family via `refused()`.
    """
    observer = Observer(cancellation)
    tracked = observer.track(source)
    detection = observer.resolve(tracked, None, limits)
    if detection.format is InputFormat.CAJ:
        return parse_caj_metadata(tracked, limits, observer).bookmarks
    raise refused()


def index_pdf(
    source: RangedSource,
    limits: Limits,
    cancellation: Progress | Cancellation = NEVER_CANCEL,
) -> PdfIndex:
    """Index a PDF (whose `%PDF-` header may follow leading bytes) for outline append.

    Ported from `inspect.rs:361-376`. Refuses any non-PDF family via `refused()`.
    """
    observer = Observer(cancellation)
    tracked = observer.track(source)
    detection = observer.resolve(tracked, None, limits)
    if detection.format is InputFormat.PDF:
        span = pdf_range(tracked.size(), detection.header_offset)
        return PdfIndex.open(tracked, span, limits, observer)
    raise refused()


def _inspect_hnc8(
    source: RangedSource,
    info: DocumentInfo,
    options: InspectOptions,
    limits: Limits,
    observer: Observer,
) -> None:
    """Keep only bounded outline and application-info metadata; image payloads
    are never read (inspect.rs:174-209).  The structure adds the page-index
    layout and the application-info tail."""
    reader = Hnc8Reader.open(source, limits, observer)
    header = reader.header
    info.variant = header.variant
    info.page_count = header.page_count
    if options.structure:
        info.structure = Hnc8Structure(header, reader.page_row_bytes, application_info_tail(reader))
    info.application_info = application_info_report(reader)
    count = declared_bookmark_count(reader)
    if count is None:
        return

    def map_page(page: int) -> int | None:
        # One-based source page to zero-based emitted page (inspect.rs:206).
        return page - 1

    if options.bookmarks:
        collected = Collected(count, limits)
        outline = visit_bookmarks(reader, MAX_OUTLINE_DEPTH, header.page_count, map_page, collected)
        info.bookmarks = collected.items
    else:
        outline = visit_bookmarks(
            reader, MAX_OUTLINE_DEPTH, header.page_count, map_page, CountingVisitor()
        )
    info.bookmark_count = outline.written
    info.has_outline = outline.written != 0
    info.outline = outline


# --- The per-page report (inspect.rs:257-341) ---


class PageVisitor(Protocol):
    """A recipient for `inspect_pages`.  An error it raises ends the report and is
    returned as it is (inspect.rs:257-282)."""

    def begin(self) -> None:
        """Called once, before the first page."""
        ...

    def page(self, number: int, row: PageRecord | None) -> None:
        """A page's row, or `None` when the row could not be read."""
        ...

    def image(self, image: ImageRecord) -> None:
        """One image descriptor of the current page, in order."""
        ...

    def end_page(
        self,
        text: TextStructure | None,
        text_error: Caj2pdfError | None,
        error: Caj2pdfError | None,
    ) -> None:
        """The end of the current page: its text structure or the error reading
        it, or, for a page whose row or image descriptors failed, that `error`
        alone."""
        ...

    def finish(self) -> None:
        """Called once, after the last page."""
        ...


def inspect_pages(
    source: RangedSource,
    info: DocumentInfo,
    limits: Limits,
    cancellation: Progress | Cancellation,
    visitor: PageVisitor,
) -> bool:
    """Stream one structural record per page of the HN/C8 document that `info`
    describes (inspect.rs:257-334); image payloads and text content are never
    reported.  Returns `False` without calling `visitor` when the family has no
    per-page records.

    Each page uses a fresh cursor, so a malformed page is reported and later
    pages are still inspected.  A failure that would repeat on every later page
    (reopening the container, a failed read or cancellation) ends the report
    with an error.
    """
    if info.variant is None or info.page_count is None:
        return False
    observer = Observer(cancellation)
    tracked = observer.track(source)
    visitor.begin()
    for number in range(1, info.page_count + 1):
        reader = Hnc8Reader.probe_at_page(tracked, limits, observer, number)
        try:
            row = reader.next_page()
        except Caj2pdfError as error:
            failure = page_error(error)
            visitor.page(number, None)
            visitor.end_page(None, None, failure)
            continue
        assert row is not None, "a probe opens at a declared page"
        visitor.page(number, row)
        image_error: Caj2pdfError | None = None
        while True:
            try:
                image = reader.next_image()
            except Caj2pdfError as error:
                image_error = page_error(error)
                break
            if image is None:
                break
            visitor.image(image)
        if image_error is not None:
            visitor.end_page(None, None, image_error)
            continue
        try:
            text = inspect_text(reader)
        except Caj2pdfError as error:
            visitor.end_page(None, page_error(error), None)
            continue
        visitor.end_page(text, None, None)
    visitor.finish()
    return True


def page_error(error: Caj2pdfError) -> Caj2pdfError:
    """A failure of one page, reported for that page; a failed read or
    cancellation would repeat on every later page and ends the report
    (inspect.rs:336-341): those are raised again, any other error is returned.
    """
    if error.kind in (ErrorKind.CANCELLED, ErrorKind.IO):
        raise error from error.__cause__
    return error


# --- The text report (report.rs:17-174) ---


def _write_all(out: ByteSink, data: bytes) -> None:
    """Write all of `data`, looping over partial writes as `io::Write::write_all`.

    The sink's `OSError` propagates unchanged for the caller to word; a write
    that accepts nothing is the Rust `WriteZero` error.
    """
    position = 0
    while position < len(data):
        try:
            count = out.write(data[position:])
        except InterruptedError:
            continue
        if count is None or count == 0:
            raise OSError("failed to write whole buffer")
        if count > len(data) - position:
            raise ValueError("sink reported more bytes than offered")
        position += count


class _Sink:
    """A `ByteSink` receiving UTF-8 text."""

    def __init__(self, out: ByteSink) -> None:
        self.out = out

    def write(self, text: str) -> None:
        _write_all(self.out, text.encode("utf-8"))

    def writeln(self, text: str = "") -> None:
        self.write(text + "\n")


def _yes_no(value: bool | None) -> str:
    if value is None:
        return "unknown"
    return "yes" if value else "no"


def printable(title: str) -> str:
    r"""Replace control characters so that a title cannot drive the terminal
    (report.rs:26-36): every Unicode control character (`Cc`) becomes `\u{hex}`
    with lowercase hex and no padding."""
    pieces: list[str] = []
    for character in title:
        if unicodedata.category(character) == "Cc":
            pieces.append(f"\\u{{{ord(character):x}}}")
        else:
            pieces.append(character)
    return "".join(pieces)


def signature_text(data: bytes) -> str:
    r"""Show wrapper bytes as ASCII: quotes, backslashes and bytes outside printable
    ASCII are written as `\xNN` (report.rs:40-50)."""
    pieces: list[str] = []
    for byte in data:
        if 0x20 <= byte <= 0x7E and byte not in (0x22, 0x5C):
            pieces.append(chr(byte))
        else:
            pieces.append(f"\\x{byte:02x}")
    return "".join(pieces)


def _pair_text(pair: tuple[int, int] | None) -> str:
    return "unknown" if pair is None else f"{pair[0]} {pair[1]}"


def _conversion_text(format: InputFormat) -> str:
    """The `Conversion:` line of the text report (report.rs:116-128), worded by
    the routes this build has."""
    if conversion_supported(format):
        if format in (InputFormat.HN, InputFormat.C8):
            return "experimental"
        return "supported"
    if format is InputFormat.CAA:
        return "not supported (target descriptor; obtain the referenced document)"
    return "not supported"


def _write_structure_text(out: _Sink, structure: Structure) -> None:
    """The document-level structure lines (`write_structure_text`, report.rs:56-102)."""
    if isinstance(structure, KdhStructure):
        state = "supported" if structure.supported else "unsupported"
        out.writeln(f'KDH signature: "{signature_text(structure.signature)}" ({state})')
        return
    header = structure.header
    out.writeln(
        f"Page index: {header.page_index.offset}+{header.page_index.length} "
        f"({structure.page_row_bytes}-byte rows)"
    )
    mode = "unknown" if header.native_mode is None else str(header.native_mode)
    out.writeln(f"Native mode: {mode}")
    out.writeln(f"Native origin: {_pair_text(header.native_origin)}")
    out.writeln(f"Page size: {_pair_text(header.page_size)}")
    tail = structure.application_info
    if tail is None:
        out.writeln("Application info: none")
    elif tail.length is not None:
        out.writeln(f"Application info: {tail.length} bytes at {tail.offset}")
    else:
        out.writeln(f"Application info: declared at {tail.offset}, outside the input")


def write_text(
    out: ByteSink, info: DocumentInfo, list_bookmarks: bool = False, pages: bool = False
) -> None:
    """Write the human-readable report (`write_text`, report.rs:106-174).

    With `pages`, the document-level structure lines follow; `Pages` then
    streams one line per page.  Each line ends with LF.
    """
    sink = _Sink(out)
    sink.writeln(f"Format: {info.format.name}")
    if info.variant is not None:
        sink.writeln(f"Variant: {info.variant.as_str()}")
    sink.writeln(f"Conversion: {_conversion_text(info.format)}")
    if info.page_count is None:
        sink.writeln("Pages: unknown")
    else:
        sink.writeln(f"Pages: {info.page_count}")
    sink.writeln(f"Outline: {_yes_no(info.has_outline)}")
    if info.bookmarks is not None:
        sink.writeln(f"Bookmarks: {len(info.bookmarks)}")
        if info.outline.defects != 0:
            sink.writeln(f"Outline warnings: {info.outline.defects}")
        if list_bookmarks:
            for bookmark in info.bookmarks:
                indent = " " * (2 + 2 * bookmark.depth)
                sink.writeln(
                    f"{indent}- {printable(bookmark.title)} (page {page_number(bookmark)})"
                )
    elif list_bookmarks:
        sink.writeln(f"Bookmarks: listing is not available for {info.format.name} input")
    package = info.application_info.info
    if package is not None:
        if package.doi is not None:
            sink.writeln(f"DOI: {printable(package.doi)}")
        if package.url is not None:
            sink.writeln(f"URL: {printable(package.url)}")
        sink.writeln(f"Notes: {package.note_count}")
    if pages and info.structure is not None:
        _write_structure_text(sink, info.structure)


# --- The JSON report (report.rs:176-414) ---


def _json_string(text: str) -> str:
    r"""A JSON string as the reference writes it (report.rs:176-195): `"`, `\`,
    `\n`, `\r` and `\t` use their short escapes, backspace and form feed
    are `\u0008` and `\u000c`, every other control character is `\u00XX`
    with lowercase hex, and all other characters are written as UTF-8."""
    pieces: list[str] = ['"']
    for character in text:
        if character == '"':
            pieces.append('\\"')
        elif character == "\\":
            pieces.append("\\\\")
        elif character == "\n":
            pieces.append("\\n")
        elif character == "\r":
            pieces.append("\\r")
        elif character == "\t":
            pieces.append("\\t")
        elif character == "\b":
            pieces.append("\\u0008")
        elif character == "\f":
            pieces.append("\\u000c")
        elif character < " ":
            pieces.append(f"\\u{ord(character):04x}")
        else:
            pieces.append(character)
    pieces.append('"')
    return "".join(pieces)


def _json_value(value: object) -> str:
    """serde_json's compact form of the values the report holds."""
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return _json_string(value)
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(_json_value(item) for item in value) + "]"
    if isinstance(value, dict):
        members = ",".join(
            _json_string(key) + ":" + _json_value(item) for key, item in value.items()
        )
        return "{" + members + "}"
    raise TypeError(f"cannot serialize {type(value).__name__}")


class _Json:
    """A JSON document written member by member (`Json`, report.rs:197-270).

    This only tracks whether the innermost object or array is still empty, so
    that pages and image descriptors are written as they are read.
    """

    def __init__(self, out: _Sink, open: bool = False) -> None:
        """`open` continues an object that already has members."""
        self.out = out
        self.first = not open

    def key(self, key: str) -> None:
        if not self.first:
            self.out.write(",")
        self.first = False
        self.out.write(_json_string(key) + ":")

    def field(self, key: str, value: object) -> None:
        self.key(key)
        self.out.write(_json_value(value))

    def element(self) -> None:
        """Start the next element of the innermost array."""
        if not self.first:
            self.out.write(",")
        self.first = False

    def begin_object(self) -> None:
        self.first = True
        self.out.write("{")

    def end_object(self) -> None:
        # Closing a container completes a member of its parent, which is
        # therefore no longer empty.
        self.first = False
        self.out.write("}")

    def begin_array(self) -> None:
        self.first = True
        self.out.write("[")

    def end_array(self) -> None:
        self.first = False
        self.out.write("]")

    def finish(self) -> None:
        """Close the top-level object and end the line."""
        self.end_object()
        self.out.write("\n")


def _write_tree(json: _Json, bookmarks: list[Bookmark]) -> None:
    """Write a depth-ordered outline as nested `children` arrays
    (`write_tree`, report.rs:342-364).  A bookmark deeper than its predecessor
    allows becomes that predecessor's child."""
    json.begin_array()
    open = 0
    for bookmark in bookmarks:
        depth = min(bookmark.depth, open)
        for _ in range(depth, open):
            json.end_array()
            json.end_object()
        json.element()
        json.begin_object()
        json.field("title", bookmark.title)
        json.field("page", page_number(bookmark))
        json.key("children")
        json.begin_array()
        open = depth + 1
    for _ in range(open):
        json.end_array()
        json.end_object()
    json.end_array()


def _structure_json(structure: Structure) -> dict[str, object]:
    if isinstance(structure, KdhStructure):
        return {
            "kdh_signature": signature_text(structure.signature),
            "kdh_signature_supported": structure.supported,
        }
    header = structure.header
    tail = structure.application_info
    return {
        "page_index_offset": header.page_index.offset,
        "page_index_length": header.page_index.length,
        "page_row_bytes": structure.page_row_bytes,
        "native_mode": header.native_mode,
        "native_origin": header.native_origin,
        "page_size": header.page_size,
        "application_info": None
        if tail is None
        else {"offset": tail.offset, "length": tail.length},
    }


def write_json(
    out: ByteSink, info: DocumentInfo, list_bookmarks: bool = False, pages: bool = False
) -> None:
    """Write the compact JSON report (`write_json`, report.rs:368-414).

    With `pages`, the `structure` field follows and the object stays open for
    `Pages` to add `pages` and close it.
    """
    json = _Json(_Sink(out))
    bookmarks = info.bookmarks
    json.begin_object()
    json.field("schema_version", SCHEMA_VERSION)
    json.field("format", info.format.name)
    json.field("variant", None if info.variant is None else info.variant.as_str())
    json.field("conversion_supported", conversion_supported(info.format))
    json.field("page_count", info.page_count)
    json.field("has_outline", info.has_outline)
    json.field("bookmark_count", None if bookmarks is None else len(bookmarks))
    if list_bookmarks:
        json.key("bookmarks")
        if bookmarks is None:
            json.out.write("null")
        else:
            _write_tree(json, bookmarks)
    json.field("outline_warnings", None if bookmarks is None else info.outline.defects)
    reason = unsupported_reason(info.format)
    if reason is not None:
        json.field("unsupported_reason", reason)
    package = info.application_info.info
    if package is not None:
        json.field(
            "application_info",
            {"doi": package.doi, "url": package.url, "note_count": package.note_count},
        )
    if pages:
        json.field("structure", None if info.structure is None else _structure_json(info.structure))
    else:
        json.finish()


class Pages:
    """Streams one line (text) or one object (JSON) per page, so retained state
    does not grow with the page or image count (`Pages`, report.rs:418-562)."""

    def __init__(self, out: ByteSink, json: bool) -> None:
        """For JSON, `out` continues the open object of `write_json`."""
        self.out = _Json(_Sink(out), open=True)
        self.json = json
        self.row = False
        self.images = 0

    def unavailable(self, format: InputFormat) -> None:
        """Report that `format` has no per-page structure and end the report."""
        if self.json:
            self.out.field("pages", None)
            self.out.finish()
        else:
            self.out.out.writeln(f"Page structure: not available for {format.name} input")

    def begin(self) -> None:
        if self.json:
            self.out.key("pages")
            self.out.begin_array()

    def page(self, number: int, row: PageRecord | None) -> None:
        """Start a page; `row` is `None` when its page-index row was rejected."""
        self.row = row is not None
        self.images = 0
        if self.json:
            self.out.element()
            self.out.begin_object()
            self.out.field("page", number)
            self.out.field("text_offset", None if row is None else row.text.offset)
            self.out.field("text_length", None if row is None else row.text.length)
            self.out.field("image_count", None if row is None else row.image_count)
            self.out.key("images")
            self.out.begin_array()
        else:
            self.out.out.write(f"Page {number}:")
            if row is not None:
                self.out.out.write(f" text {row.text.offset}+{row.text.length}, images [")

    def image(self, image: ImageRecord) -> None:
        """One image descriptor: its type and payload span, never its bytes."""
        first = self.images == 0
        self.images += 1
        if self.json:
            self.out.element()
            self.out.out.write(
                _json_value(
                    {
                        "type": image.record_type,
                        "offset": image.payload.offset,
                        "length": image.payload.length,
                    }
                )
            )
        else:
            separator = "" if first else ", "
            self.out.out.write(
                f"{separator}type {image.record_type} at "
                f"{image.payload.offset}+{image.payload.length}"
            )

    def end_page(
        self,
        text: TextStructure | None,
        text_error: str | None,
        error: str | None,
    ) -> None:
        """Finish a page with its text framing, or the error that stopped it."""
        if self.json:
            self.out.end_array()
            self.out.field("text_framing", None if text is None else text.framing.as_str())
            self.out.field("text_records", None if text is None else text.records)
            self.out.field("text_decoded_length", None if text is None else text.decoded_length)
            self.out.field("text_error", text_error)
            self.out.field("error", error)
            self.out.end_object()
            return
        out = self.out.out
        if self.row:
            out.write("]")
        if text is not None:
            out.write(f", framing {text.framing.as_str()} ({text.records} records")
            if text.decoded_length is not None:
                out.write(f", {text.decoded_length} decoded bytes")
            out.write(")")
        if text_error is not None:
            out.write(f", text error: {text_error}")
        if error is not None:
            out.write(f"{',' if self.row else ''} error: {error}")
        out.writeln()

    def finish(self) -> None:
        if self.json:
            self.out.end_array()
            self.out.finish()


# --- Warnings (report.rs:564-597) ---


def write_application_info_warning(out: ByteSink, status: ApplicationInfoReport) -> None:
    """Write one diagnostic line when a C8 application-info package was ignored."""
    if status.status is ApplicationInfoStatus.IGNORED and status.defect is not None:
        _Sink(out).writeln(f"caj2pdf: warning: {status.defect}")


def write_warnings(out: ByteSink, info: DocumentInfo) -> None:
    """Write one diagnostic line per recorded HN-A outline defect, then a count of
    defects whose locations were not retained (`write_warnings`, report.rs:580-597).

    The `unverified` line is written by conversion only; `inspect` never sets it.
    """
    outline = info.outline
    sink = _Sink(out)
    if outline.unverified:
        sink.writeln(
            "caj2pdf: warning: C8/HN-B bookmarks are not verified; wrote no outline "
            "(--no-bookmarks silences this)"
        )
    recorded = outline.recorded_defects()
    for defect in recorded:
        sink.writeln(f"caj2pdf: warning: {defect}")
    omitted = outline.defects - len(recorded)
    if omitted != 0:
        sink.writeln(f"caj2pdf: warning: {omitted} more HN-A bookmark defects were not listed")
    write_application_info_warning(out, info.application_info)
