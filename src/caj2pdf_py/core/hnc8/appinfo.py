"""The C8 application-info package: the zlib stream its trailer frames and the
DOI, URL and note count a bounded scanner reads from its XML.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/hnc8/appinfo.rs` (MIT
licence): the report types (`ApplicationInfo`, `ApplicationInfoDefect`,
`ApplicationInfoStatus`, `ApplicationInfoReport`), the package reader
(`application_info_report`, `application_info`, `find_package`, `inflate`)
and the XML scanner (`scan`, `start_tag`, `decode_text`), whose error
reasons are copied verbatim.  Two parts live elsewhere: the trailer locator
(`application_info_trailer`, appinfo.rs:172-216) is ported in `structure.py`
and reused here, and the link scanner of `appinfo/links.rs` lives in
`appinfo_links.py` for C8 native-text composition.

The Rust methods of `Hnc8Reader` become functions over the reader, using its
source, limits and cancellation signal.  A defective package is a warning,
never a failure of `inspect`: only cancellation is an error.  The package is
inflated through the exact-length inflater of `structure.py` (the port of
inflate.rs) in the same bounded steps, with the fault kinds and reasons of
inflate.rs.  On a corrupt stream the fault's offset, and which kind is
reported, come from Python's zlib backend and may differ from the reference
(see the module docstring of `structure.py`).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum, auto, unique
from typing import cast

from ..error import Caj2pdfError, ErrorKind, LimitExceededError
from ..limits import Limits
from .container import Hnc8Reader, Location, Variant, read_fixed
from .inflate import TEXT_DECODER_RESERVATION_BYTES, ExactInflate, InflateFault
from .structure import application_info_trailer as _application_info_trailer

__all__ = [
    "MAX_APPLICATION_INFO_BYTES",
    "MAX_APPLICATION_INFO_FIELD_BYTES",
    "ApplicationInfo",
    "ApplicationInfoDefect",
    "ApplicationInfoReport",
    "ApplicationInfoStatus",
    "application_info",
    "application_info_report",
]

MAX_APPLICATION_INFO_BYTES = 1024 * 1024
"""Ceiling for both the compressed and the inflated package (appinfo.rs:18)."""

MAX_APPLICATION_INFO_FIELD_BYTES = 4096
"""Ceiling for one decoded DOI or URL value (appinfo.rs:20)."""

_HEADER_BYTES = 8
"""Decoded and compressed lengths, two u32 words, before the zlib stream (appinfo.rs:27)."""

_CHUNK_BYTES = 64 * 1024
"""Largest source request or decoder output step of the package reader (appinfo.rs:28)."""

_MAX_DEPTH = 16
"""Elements the scanner nests at most (appinfo.rs:29)."""

_CDATA = "<![CDATA["
"""The start of character data, whose content is taken verbatim (appinfo.rs:445)."""

_BOM = "\ufeff"
"""A UTF-8 byte order mark the scanner strips (appinfo.rs:30)."""

_LENGTHS = "application-info lengths"
"""Field name of the package header checks (appinfo.rs:222, 232)."""

_STREAM = "application-info zlib stream"
"""Field name of the stream reads (appinfo.rs:287)."""

_STREAM_REASONS = {
    "invalid": "application-info zlib stream: invalid stream or checksum",
    "excess": "application-info zlib stream: output exceeds the declared length",
    "end_mismatch": "application-info zlib stream: stream ends before the declared lengths",
    "stalled": "application-info zlib stream: truncated stream",
}
"""The located error of each inflate fault kind (appinfo.rs:308-321)."""


@dataclass
class ApplicationInfo:
    """Values read from a C8 application-info package (appinfo.rs:40-49).

    Text is trimmed of XML white space and entity-decoded; an empty value is
    `None`.  The observed DOI values are CNKI identifiers, not verified
    registered DOIs; the URL is never followed.
    """

    doi: str | None = None
    url: str | None = None
    note_count: int = 0
    """`Item` children of every `Package/Note-Package/NoteItems`."""


@dataclass(frozen=True)
class ApplicationInfoDefect:
    """Why a present application-info package was ignored (appinfo.rs:53-56)."""

    offset: int
    """Absolute byte offset in the source."""

    field: str
    reason: str

    @classmethod
    def from_error(cls, error: Caj2pdfError) -> ApplicationInfoDefect:
        """Locate and name the failure of `error` (appinfo.rs:62-82).

        A malformed package names its field before the first  `": "` of the
        reason; any other failure names the field or resource it concerns.
        """
        if error.kind is ErrorKind.MALFORMED:
            field, separator, reason = error.reason.partition(": ")
            if not separator:
                field, reason = error.reason, "malformed"
        elif error.kind is ErrorKind.UNSUPPORTED_FORMAT:
            field, reason = error.reason, "unsupported"
        elif error.kind is ErrorKind.ENCRYPTED:
            field, reason = error.reason, "encrypted"
        elif error.kind is ErrorKind.TRUNCATED:
            field, reason = error.reason, "truncated"
        elif error.kind is ErrorKind.LIMIT_EXCEEDED:
            field = error.resource if isinstance(error, LimitExceededError) else ""
            reason = "limit"
        elif error.kind is ErrorKind.IO:
            field, reason = error.reason, "source"
        else:
            field, reason = error.reason, "cancelled"
        return cls(0 if error.offset is None else error.offset, field, reason)

    def __str__(self) -> str:
        return (
            f"ignored C8 application-info package at byte {self.offset}: "
            f"{self.field}: {self.reason}"
        )


@unique
class ApplicationInfoStatus(Enum):
    """What conversion did with a C8 application-info package (appinfo.rs:95-106)."""

    ABSENT = auto()
    """No package, or not a C8 source."""

    READ = auto()
    """The package was read."""

    IGNORED = auto()
    """The package was defective and ignored; `ApplicationInfoReport.defect` says why."""


@dataclass(frozen=True)
class ApplicationInfoReport:
    """A lenient read: the package when it was read, and what happened to it
    (appinfo.rs:109-114).

    `defect` is set if and only if `status` is `IGNORED`, which is the Rust
    `ApplicationInfoStatus::Ignored(defect)`.
    """

    info: ApplicationInfo | None = None
    status: ApplicationInfoStatus = ApplicationInfoStatus.ABSENT
    defect: ApplicationInfoDefect | None = None


def application_info_report(reader: Hnc8Reader) -> ApplicationInfoReport:
    """Like `application_info`, but a defect becomes an ignored package; only
    cancellation is an error (appinfo.rs:117-130)."""
    try:
        info = application_info(reader)
    except Caj2pdfError as error:
        if error.kind is ErrorKind.CANCELLED:
            raise error from error.__cause__
        return ApplicationInfoReport(
            None, ApplicationInfoStatus.IGNORED, ApplicationInfoDefect.from_error(error)
        )
    if info is None:
        return ApplicationInfoReport()
    return ApplicationInfoReport(info, ApplicationInfoStatus.READ, None)


def application_info(reader: Hnc8Reader) -> ApplicationInfo | None:
    """Read the trailing application-info package of a C8 source (appinfo.rs:140-165).

    `None` for other variants and when the file does not end with the
    `APPINFOSIGN` trailer.  Declared lengths must exactly frame one zlib
    stream ending at the trailer.  Callers should treat every error except
    cancellation as a warning.  Independent of the page cursor.
    """
    found = _application_info_xml(reader)
    if found is None:
        return None
    xml, loc = found
    return _scan(xml, loc)


def _application_info_xml(
    reader: Hnc8Reader,
) -> tuple[bytes, Location] | None:
    """The inflated package of a C8 source and the location of its start (appinfo.rs:167-180)."""
    if reader.header.variant is not Variant.C8:
        return None
    loc = Location(Variant.C8, 0, None, None)
    if reader.cancellation.is_cancelled():
        raise loc.cancelled()
    package = _find_package(reader, loc)
    if package is None:
        return None
    xml = _inflate(reader, package, loc.at(package.offset))
    return xml, loc.at(package.offset)


@dataclass(frozen=True)
class _Package:
    """A checked zlib stream that ends exactly at the trailer marker (appinfo.rs:339-344)."""

    offset: int
    compressed: int
    decoded: int


def _find_package(reader: Hnc8Reader, loc: Location) -> _Package | None:
    """Locate the trailer and check the lengths of the zlib stream it frames
    (appinfo.rs:219-282)."""
    trailer = _application_info_trailer(reader)
    if trailer is None:
        return None
    marker, start = trailer.marker, trailer.start
    header = reader.header
    if start < header.page_index.offset + header.page_index.length:
        raise loc.at(marker).malformed(
            _LENGTHS + ": package starts inside the header or page index"
        )
    if start > marker or marker - start < _HEADER_BYTES:
        raise loc.at(marker).truncated(_LENGTHS, _HEADER_BYTES, max(0, marker - start))
    limits: Limits = reader.limits
    cancellation = reader.cancellation
    lengths = read_fixed(
        reader.source,
        limits,
        cancellation,
        start,
        _HEADER_BYTES,
        loc.at(start),
        _LENGTHS,
    )
    decoded = int.from_bytes(lengths[0:4], "little")
    compressed = int.from_bytes(lengths[4:8], "little")
    for resource, value in (
        ("application-info decoded bytes", decoded),
        ("application-info compressed bytes", compressed),
    ):
        if value > MAX_APPLICATION_INFO_BYTES:
            raise loc.at(start).limit(resource, MAX_APPLICATION_INFO_BYTES, value)
    if decoded == 0:
        raise loc.at(start).malformed(_LENGTHS + ": declared empty package")
    offset = start + _HEADER_BYTES
    if offset + compressed != marker:
        raise loc.at(start).malformed(_LENGTHS + ": compressed length does not end at the marker")
    return _Package(offset, compressed, decoded)


def _inflate(reader: Hnc8Reader, package: _Package, loc: Location) -> bytes:
    """Inflate exactly the declared stream into exactly the declared length
    (appinfo.rs:284-337)."""
    limits: Limits = reader.limits
    cancellation = reader.cancellation
    chunk = min(limits.io_chunk_bytes, _CHUNK_BYTES, package.compressed)
    # One sentinel byte detects output beyond the declared length.
    planned = (package.decoded + 1) + chunk + TEXT_DECODER_RESERVATION_BYTES
    resource = "application-info allocation bytes"
    if planned > limits.max_allocation_bytes:
        raise loc.limit(resource, limits.max_allocation_bytes, planned)
    try:
        input_buffer = bytearray(chunk)
        output = bytearray(package.decoded + 1)
    except MemoryError as error:
        raise loc.limit(resource, limits.max_allocation_bytes, planned) from error
    inflate = ExactInflate(package.offset, package.compressed, package.decoded)

    def fault(failure: InflateFault) -> Caj2pdfError:
        return loc.at(inflate.offset + failure.relative).malformed(_STREAM_REASONS[failure.kind])

    while True:
        if cancellation.is_cancelled():
            raise loc.at(inflate.position()).cancelled()
        read = inflate.next_read(chunk)
        if read is not None:
            at, length = read
            input_buffer[:length] = read_fixed(
                reader.source, limits, cancellation, at, length, loc.at(at), _STREAM
            )
        # The inflater writes at the start of the buffer it is given, so it is
        # given the output window that starts at the decoded length so far; a
        # memoryview of that window supports the slice assignment it performs.
        window = cast("bytearray", memoryview(output)[inflate.total_out :])
        writable = inflate.writable(len(window))
        try:
            step = inflate.step(input_buffer, window, writable)
            inflate.check_length(step)
            finished = inflate.finished(step)
        except InflateFault as failure:
            raise fault(failure) from None
        if finished:
            return bytes(output[: package.decoded])


# --- The XML scanner (appinfo.rs:357-652) ---


@unique
class _Field(Enum):
    DOI = auto()
    URL = auto()


def _is_space(character: str) -> bool:
    return character in " \t\r\n"


def _is_name_byte(character: str) -> bool:
    return (character.isascii() and (character.isalnum() or character in "-_.:")) or ord(
        character
    ) >= 0x80


@dataclass(frozen=True, slots=True)
class _StartEvent:
    parents: list[str]
    name: str
    empty: bool
    tag: str


@dataclass(frozen=True, slots=True)
class _EndEvent:
    path: list[str]


@dataclass(frozen=True, slots=True)
class _TextEvent:
    path: list[str]
    text: str


_XmlEvent = _StartEvent | _EndEvent | _TextEvent


def _scan(data: bytes, loc: Location) -> ApplicationInfo:
    """Extract the selected fields from a complete UTF-8 package (appinfo.rs:357-360)."""
    return _scan_with(data, loc, None)


def _scan_with(
    data: bytes,
    loc: Location,
    on_event: Callable[[_XmlEvent], None] | None,
) -> ApplicationInfo:
    """Scan a complete UTF-8 application-info XML package, optionally emitting events."""

    def bad(reason: str) -> Caj2pdfError:
        return loc.malformed(reason)

    try:
        xml = data.decode("utf-8")
    except UnicodeDecodeError:
        raise bad("application-info XML: package is not UTF-8") from None
    body = xml[1:] if xml.startswith(_BOM) else xml
    info = ApplicationInfo()
    stack: list[str] = []
    root_closed = False
    seen = {_Field.DOI: False, _Field.URL: False}
    capture: tuple[_Field, _Value] | None = None
    rest = body
    while rest:
        if not rest.startswith("<"):
            end = rest.find("<")
            end = len(rest) if end < 0 else end
            text = rest[:end]
            if capture is not None:
                _decode_text(text, capture[1], loc)
            elif not stack and any(not _is_space(char) for char in text):
                raise bad("application-info XML: text outside the root element")
            if on_event is not None:
                on_event(_TextEvent(stack, text))
            rest = rest[end:]
        elif rest.startswith("<?"):
            end = rest.find("?>", 2)
            if end < 0:
                raise bad("application-info XML: unterminated processing instruction")
            if len(rest) == len(body) and rest.startswith("xml", 2):
                if not _check_encoding(rest[5:end]):
                    raise bad("application-info XML: declared encoding is not UTF-8")
            rest = rest[end + 2 :]
        elif rest.startswith("<!--"):
            end = rest.find("-->", 4)
            if end < 0:
                raise bad("application-info XML: unterminated comment")
            rest = rest[end + 3 :]
        elif rest.startswith(_CDATA):
            end = rest.find("]]>", len(_CDATA))
            if end < 0:
                raise bad("application-info XML: unterminated character data")
            if not stack:
                raise bad("application-info XML: character data outside the root element")
            cdata = rest[len(_CDATA) : end]
            if capture is not None:
                _push(capture[1], cdata, loc)
            if on_event is not None:
                on_event(_TextEvent(stack, cdata))
            rest = rest[end + 3 :]
        elif rest.startswith("<!"):
            raise bad("application-info XML: declarations are not accepted")
        elif rest.startswith("</"):
            end = rest.find(">", 2)
            if end < 0:
                raise bad("application-info XML: unterminated end tag")
            name = rest[2:end].rstrip(" \t\r\n")
            if not stack or stack[-1] != name:
                raise bad("application-info XML: end tag does not match the open element")
            if on_event is not None:
                on_event(_EndEvent(stack))
            stack.pop()
            root_closed = not stack
            if capture is not None:
                field, value = capture
                capture = None
                _store(info, field, value.text())
            rest = rest[end + 1 :]
        else:
            tag = _start_tag(rest)
            if tag is None:
                raise bad("application-info XML: malformed start tag")
            name, empty, length = tag
            if capture is not None:
                raise bad("application-info XML: unexpected element inside DOI or DURL")
            if not stack and (root_closed or name != "Package"):
                raise bad("application-info XML: root element is not one Package")
            selected: _Field | None = None
            if name == "DOI":
                selected = _Field.DOI
            elif name == "DURL":
                selected = _Field.URL
            if selected is not None and stack == ["Package", "FileProperty-Package"]:
                if seen[selected]:
                    raise bad("application-info XML: duplicate DOI or DURL")
                seen[selected] = True
                if not empty:
                    capture = (selected, _Value())
            elif name == "Item" and stack == ["Package", "Note-Package", "NoteItems"]:
                # A 1 MiB package holds fewer than 2^32 elements.
                info.note_count += 1
            if on_event is not None:
                on_event(_StartEvent(stack, name, empty, rest[:length]))
            if not empty:
                if len(stack) == _MAX_DEPTH:
                    raise bad("application-info XML: elements nest too deeply")
                stack.append(name)
            elif not stack:
                root_closed = True
            rest = rest[length:]
    if not root_closed or stack:
        raise bad("application-info XML: root element is missing or unclosed")
    return info


class _Value:
    """The value of one captured field: its parts and their length in UTF-8 bytes.

    The Rust scanner appends to one String and reads its length for the field
    ceiling; the parts are kept here and the length carried along, so that the
    ceiling check stays O(1) per appended piece however many there are.
    """

    __slots__ = ("parts", "length")

    def __init__(self) -> None:
        self.parts: list[str] = []
        self.length = 0

    def text(self) -> str:
        return "".join(self.parts)


def _store(info: ApplicationInfo, field: _Field, value: str) -> None:
    """Trim the captured value; an empty one is absent (appinfo.rs:525-539)."""
    trimmed = value.strip(" \t\r\n")
    text = trimmed if trimmed else None
    if field is _Field.DOI:
        info.doi = text
    else:
        info.url = text


def _start_tag(tag: str) -> tuple[str, bool, int] | None:
    """Parse one start tag: its name, whether it is empty-element, and its length
    (appinfo.rs:541-583).  Attribute names and quoted values are checked, not kept."""
    at = 1
    while at < len(tag) and _is_name_byte(tag[at]):
        at += 1
    name = tag[1:at]
    if not name:
        return None
    while True:
        spaced = at < len(tag) and _is_space(tag[at])
        while at < len(tag) and _is_space(tag[at]):
            at += 1
        if at >= len(tag):
            return None
        current = tag[at]
        if current == ">":
            return name, False, at + 1
        if current == "/":
            return (name, True, at + 2) if tag[at + 1 : at + 2] == ">" else None
        if not spaced:
            return None
        attribute = at
        while at < len(tag) and _is_name_byte(tag[at]):
            at += 1
        while at < len(tag) and _is_space(tag[at]):
            at += 1
        if at == attribute or tag[at : at + 1] != "=":
            return None
        at += 1
        while at < len(tag) and _is_space(tag[at]):
            at += 1
        quote = tag[at : at + 1]
        if quote not in ('"', "'"):
            return None
        value = tag[at + 1 :].find(quote)
        if value < 0:
            return None
        if "<" in tag[at + 1 : at + 1 + value]:
            return None
        at += value + 2


def _check_encoding(declaration: str) -> bool:
    """Accept an XML declaration whose `encoding`, if present, names UTF-8
    (appinfo.rs:585-598)."""
    at = declaration.find("encoding")
    if at < 0:
        return True
    value = declaration[at + 8 :].lstrip()
    if not value.startswith("="):
        return False
    value = value[1:].lstrip()
    if not value or value[0] not in ('"', "'"):
        return False
    end = value.find(value[0], 1)
    return end > 0 and value[1:end].lower() == "utf-8"


def _push(value: _Value, text: str, loc: Location) -> None:
    """Append `text` to the captured value, within the field ceiling (appinfo.rs:600-610)."""
    total = value.length + len(text.encode("utf-8"))
    if total > MAX_APPLICATION_INFO_FIELD_BYTES:
        raise loc.limit("application-info field bytes", MAX_APPLICATION_INFO_FIELD_BYTES, total)
    value.parts.append(text)
    value.length = total


def _decode_text(text: str, value: _Value, loc: Location) -> None:
    """Append text with the five predefined entities and numeric character
    references decoded; any other reference is rejected (appinfo.rs:612-637)."""
    while True:
        at = text.find("&")
        if at < 0:
            break
        _push(value, text[:at], loc)
        tail = text[at + 1 :]
        end = tail.find(";")
        if end < 0:
            raise loc.malformed("application-info XML: unterminated entity reference")
        reference = tail[:end]
        decoded = _ENTITIES.get(reference)
        if decoded is None:
            decoded = _character_reference(reference)
        if decoded is None:
            raise loc.malformed("application-info XML: unknown entity or character reference")
        _push(value, decoded, loc)
        text = tail[end + 1 :]
    _push(value, text, loc)


_ENTITIES = {"lt": "<", "gt": ">", "amp": "&", "quot": '"', "apos": "'"}
"""The five predefined entities (appinfo.rs:620-626)."""


def _character_reference(reference: str) -> str | None:
    """Decode `#NNN` or `#xHH`, rejecting signs, empty digits and NUL
    (appinfo.rs:639-652)."""
    if reference.startswith("#x"):
        digits, radix = reference[2:], 16
    elif reference.startswith("#"):
        digits, radix = reference[1:], 10
    else:
        return None
    if not digits:
        return None
    try:
        number = int(digits, radix)
    except ValueError:
        return None
    # int() accepts signs, surrounding whitespace and underscores that Rust's
    # is_digit check refuses.
    if number < 0 or not all(_is_radix_digit(char, radix) for char in digits):
        return None
    if number > 0x10FFFF or 0xD800 <= number <= 0xDFFF or number == 0:
        return None
    return chr(number)


def _is_radix_digit(char: str, radix: int) -> bool:
    if radix == 16:
        return char in "0123456789abcdefABCDEF"
    return char in "0123456789"
