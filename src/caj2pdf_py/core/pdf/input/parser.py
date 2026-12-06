"""Bounded, byte-oriented PDF syntax parsing outside stream payloads.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/pdf/input/parser.rs` (MIT licence).
"""

from __future__ import annotations

import math
from collections.abc import Iterator
from dataclasses import dataclass

from ...error import U16_MAX, U32_MAX, U64_MAX
from ..types import PdfRef

MAX_SYNTAX_DEPTH = 64
MAX_DICTIONARY_ENTRIES = 65_536
MAX_REFERENCES_PER_OBJECT = 262_144

DICT_ENTRY_BYTES = 56
"""64-bit `size_of::<DictEntry>()` in Rust (`Vec<u8>` 24 + two `Range<usize>` 32)."""

PDF_REF_BYTES = 8
"""64-bit `size_of::<PdfRef>()` in Rust (`u32` + `u16` + padding)."""

_SPACE_BYTES = frozenset((0, 9, 10, 12, 13, 32))
_DELIMITER_BYTES = _SPACE_BYTES | frozenset(b"()<>[]{}/%")

_HEX_VALUES: dict[int, int] = {}
for _d in range(10):
    _HEX_VALUES[ord("0") + _d] = _d
for _d in range(6):
    _HEX_VALUES[ord("a") + _d] = 10 + _d
    _HEX_VALUES[ord("A") + _d] = 10 + _d


def is_space(byte: int) -> bool:
    """Whether `byte` is a PDF whitespace byte (`parser.rs:877-879`)."""
    return byte in _SPACE_BYTES


def is_delimiter(byte: int) -> bool:
    """Whether `byte` is a PDF whitespace or delimiter byte (`parser.rs:881-887`)."""
    return byte in _DELIMITER_BYTES


def _hex_digit(byte: int) -> int | None:
    return _HEX_VALUES.get(byte)


def _is_ascii_digit(byte: int) -> bool:
    return 48 <= byte <= 57


def _parse_u32(data: bytes) -> int | None:
    try:
        value = int(data.decode("ascii"), 10)
    except (UnicodeDecodeError, ValueError):
        return None
    if 0 <= value <= U32_MAX:
        return value
    return None


def _parse_u16(data: bytes) -> int | None:
    try:
        value = int(data.decode("ascii"), 10)
    except (UnicodeDecodeError, ValueError):
        return None
    if 0 <= value <= U16_MAX:
        return value
    return None


@dataclass(slots=True)
class DictEntry:
    """One parsed dictionary key/value span (`parser.rs:14-32`)."""

    name: bytes
    pair_start: int
    pair_end: int
    value_start: int
    value_end: int

    def raw_pair(self, dictionary: bytes) -> bytes:
        return dictionary[self.pair_start : self.pair_end]

    def value(self, dictionary: bytes) -> bytes:
        return dictionary[self.value_start : self.value_end]


@dataclass(slots=True)
class Dictionary:
    """A raw PDF dictionary slice and its top-level parsed entries (`parser.rs:35-52`)."""

    raw: bytes
    entries: list[DictEntry]

    def entry(self, name: bytes) -> DictEntry | None:
        for item in self.entries:
            if item.name == name:
                return item
        return None

    def entries_named(self, name: bytes) -> Iterator[DictEntry]:
        return (item for item in self.entries if item.name == name)

    def value(self, name: bytes) -> bytes | None:
        item = self.entry(name)
        return None if item is None else item.value(self.raw)


@dataclass(frozen=True, slots=True)
class ParseIssue:
    """Syntax error or truncation returned by `Syntax` (`parser.rs:55-61`)."""

    at: int
    reason: str
    incomplete: bool = False
    ambiguous: bool = False
    limit: tuple[str, int, int] | None = None


class ParseError(Exception):
    """Internal exception carrying a `ParseIssue`."""

    def __init__(self, issue: ParseIssue) -> None:
        self.issue = issue
        super().__init__(issue.reason)


def _malformed(at: int, reason: str) -> ParseError:
    return ParseError(ParseIssue(at=at, reason=reason))


def _incomplete(at: int, reason: str) -> ParseError:
    return ParseError(ParseIssue(at=at, reason=reason, incomplete=True))


def _ambiguous(at: int, reason: str) -> ParseError:
    return ParseError(ParseIssue(at=at, reason=reason, ambiguous=True))


def _limit_issue(at: int, resource: str, limit_val: int, attempted: int) -> ParseError:
    return ParseError(
        ParseIssue(
            at=at,
            reason="PDF syntax resource limit exceeded",
            limit=(resource, limit_val, attempted),
        )
    )


@dataclass(frozen=True, slots=True)
class ResourceDuplicate:
    """Single measured `Resources/ExtGState` duplicate candidate (`parser.rs:534-538`)."""

    first: PdfRef
    second: PdfRef
    blank_start: int
    blank_end: int


@dataclass(frozen=True, slots=True)
class EndObjectTail:
    """Object terminated by `endobj` (`ObjectTail::EndObject`, `parser.rs:513`)."""

    end: int


@dataclass(frozen=True, slots=True)
class StreamTail:
    """Object header followed by `stream<EOL>` (`ObjectTail::Stream`, `parser.rs:514`)."""

    data_start: int


ObjectTail = EndObjectTail | StreamTail


@dataclass(slots=True)
class ObjectHead:
    """Parsed header and syntax of one indirect PDF object (`parser.rs:518-531`)."""

    reference: PdfRef
    dictionary: Dictionary | None
    dictionary_start: int | None
    scalar: tuple[int, int] | None
    bytes: bytes
    tail: ObjectTail
    max_reference: int
    references: list[PdfRef]
    resource_duplicate: ResourceDuplicate | None = None


class Syntax:
    """Bounded cursor over PDF syntax outside stream payloads (`parser.rs:105-509`)."""

    __slots__ = (
        "bytes",
        "pos",
        "max_reference",
        "references",
        "resource_path",
        "collect_resource_duplicate",
        "resource_duplicate",
    )

    def __init__(self, data: bytes) -> None:
        self.bytes = data
        self.pos = 0
        self.max_reference = 0
        self.references: list[PdfRef] = []
        self.resource_path = 0
        self.collect_resource_duplicate = False
        self.resource_duplicate: ResourceDuplicate | None = None

    def skip_space(self) -> None:
        data = self.bytes
        length = len(data)
        pos = self.pos
        while True:
            while pos < length and data[pos] in _SPACE_BYTES:
                pos += 1
            if pos >= length or data[pos] != 37:  # b'%'
                break
            while pos < length and data[pos] not in (13, 10):
                pos += 1
        self.pos = pos

    def _peek(self) -> int:
        if self.pos >= len(self.bytes):
            raise _incomplete(self.pos, "PDF value is truncated")
        return self.bytes[self.pos]

    def expect_byte(self, expected: int, reason: str) -> None:
        found = self._peek()
        if found != expected:
            raise _malformed(self.pos, reason)
        self.pos += 1

    def keyword(self, keyword: bytes) -> None:
        data = self.bytes
        klen = len(keyword)
        if len(data) - self.pos < klen:
            raise _incomplete(self.pos, "PDF keyword is truncated")
        if data[self.pos : self.pos + klen] != keyword:
            raise _malformed(self.pos, "unexpected PDF keyword")
        self.pos += klen
        if self.pos < len(data) and data[self.pos] not in _DELIMITER_BYTES:
            raise _malformed(self.pos, "PDF keyword lacks a delimiter")

    def consume_keyword(self, keyword: bytes) -> bool:
        data = self.bytes
        length = len(data)
        if self.pos == length:
            raise _incomplete(self.pos, "PDF keyword is truncated")
        rem = length - self.pos
        if rem < len(keyword):
            if keyword.startswith(data[self.pos :]):
                raise _incomplete(self.pos, "PDF keyword is truncated")
            return False
        if not data.startswith(keyword, self.pos):
            return False
        self.keyword(keyword)
        return True

    def read_number_token(self) -> tuple[int, int, bool]:
        data = self.bytes
        length = len(data)
        start = self.pos
        first = self._peek()
        if first in (43, 45):  # b'+', b'-'
            self.pos += 1
        digits = 0
        while self.pos < length and 48 <= data[self.pos] <= 57:
            self.pos += 1
            digits += 1
        integer = True
        if self.pos < length and data[self.pos] == 46:  # b'.'
            integer = False
            self.pos += 1
            while self.pos < length and 48 <= data[self.pos] <= 57:
                self.pos += 1
                digits += 1
        if digits == 0:
            raise _malformed(start, "PDF number has no digits")
        if self.pos < length and data[self.pos] not in _DELIMITER_BYTES:
            raise _malformed(self.pos, "PDF number lacks a delimiter")
        return (start, self.pos, integer)

    def unsigned(self) -> int:
        self.skip_space()
        start, end, integer = self.read_number_token()
        if not integer or self.bytes[start] == 45:  # b'-'
            raise _malformed(start, "expected a nonnegative PDF integer")
        value = 0
        for byte in self.bytes[start:end]:
            if byte == 43:  # b'+'
                continue
            value = value * 10 + (byte - 48)
            if value > U64_MAX:
                raise _malformed(self.pos, "PDF integer overflows 64 bits")
        return value

    def reference(self) -> PdfRef:
        start = self.pos
        number = self.unsigned()
        generation = self.unsigned()
        self.skip_space()
        self.keyword(b"R")
        if number > U32_MAX:
            raise _malformed(start, "PDF object number exceeds 32 bits")
        if generation > U16_MAX:
            raise _malformed(start, "PDF generation exceeds 16 bits")
        if number == 0:
            raise _malformed(start, "PDF object zero cannot be referenced")
        ref = PdfRef(number, generation)
        self._remember_reference(ref)
        return ref

    def _remember_reference(self, ref: PdfRef) -> None:
        if len(self.references) >= MAX_REFERENCES_PER_OBJECT:
            raise _limit_issue(
                self.pos,
                "PDF object references",
                MAX_REFERENCES_PER_OBJECT,
                len(self.references) + 1,
            )
        if ref.number > self.max_reference:
            self.max_reference = ref.number
        self.references.append(ref)

    def name(self) -> bytes:
        result = bytearray()
        self._scan_name(result)
        return bytes(result)

    def _scan_name(self, out: bytearray | None) -> None:
        self.expect_byte(47, "expected PDF name")  # b'/'
        data = self.bytes
        length = len(data)
        pos = self.pos
        while pos < length:
            byte = data[pos]
            if byte in _DELIMITER_BYTES:
                break
            if byte == 35:  # b'#'
                if length - pos < 3:
                    self.pos = pos
                    raise _incomplete(pos, "escaped PDF name is truncated")
                high = _HEX_VALUES.get(data[pos + 1])
                if high is None:
                    self.pos = pos
                    raise _malformed(pos + 1, "invalid PDF name escape")
                low = _HEX_VALUES.get(data[pos + 2])
                if low is None:
                    self.pos = pos
                    raise _malformed(pos + 2, "invalid PDF name escape")
                if out is not None:
                    out.append((high << 4) | low)
                pos += 3
            else:
                if out is not None:
                    out.append(byte)
                pos += 1
        self.pos = pos

    def skip_value(self, depth: int) -> None:
        if depth > MAX_SYNTAX_DEPTH:
            raise _limit_issue(self.pos, "PDF syntax depth", MAX_SYNTAX_DEPTH, depth)
        self.skip_space()
        data = self.bytes
        length = len(data)
        byte = self._peek()
        if byte == 47:  # b'/'
            self._scan_name(None)
        elif byte == 91:  # b'['
            self.pos += 1
            while True:
                self.skip_space()
                if self._peek() == 93:  # b']'
                    self.pos += 1
                    break
                self.skip_value(depth + 1)
        elif byte == 60 and self.pos + 1 < length and data[self.pos + 1] == 60:  # b'<<'
            self.dictionary(depth + 1)
        elif byte == 60:  # b'<'
            self.pos += 1
            while True:
                ch = self._peek()
                self.pos += 1
                if ch == 62:  # b'>'
                    break
                if ch not in _SPACE_BYTES and ch not in _HEX_VALUES:
                    raise _malformed(self.pos - 1, "invalid PDF hexadecimal string")
        elif byte == 40:  # b'('
            self.pos += 1
            nesting = 1
            while nesting != 0:
                ch = self._peek()
                self.pos += 1
                if ch == 92:  # b'\\'
                    self._peek()
                    self.pos += 1
                elif ch == 40:  # b'('
                    nesting += 1
                    if nesting > MAX_SYNTAX_DEPTH:
                        raise _limit_issue(
                            self.pos,
                            "PDF string nesting",
                            MAX_SYNTAX_DEPTH,
                            nesting,
                        )
                elif ch == 41:  # b')'
                    nesting -= 1
        elif byte in (43, 45, 46) or (48 <= byte <= 57):
            first_start, first_end, integer = self.read_number_token()
            if integer and data[first_start] != 45:  # b'-'
                saved = self.pos
                self.skip_space()
                if self.pos < length and 48 <= data[self.pos] <= 57:
                    second_start = self.pos
                    try:
                        sec_start, sec_end, sec_int = self.read_number_token()
                    except ParseError:
                        sec_int = False
                        sec_start = sec_end = 0
                    if sec_int:
                        self.skip_space()
                        if self.pos == length:
                            raise _incomplete(self.pos, "PDF reference may be truncated")
                        if data[self.pos] == 82 and (  # b'R'
                            self.pos + 1 == length or data[self.pos + 1] in _DELIMITER_BYTES
                        ):
                            number = _parse_u32(data[first_start:first_end])
                            generation = _parse_u16(data[sec_start:sec_end])
                            if number is not None and generation is not None:
                                self._remember_reference(PdfRef(number, generation))
                                self.pos += 1
                                return
                    self.pos = second_start
                self.pos = saved
        elif byte == 116:  # b't'
            self.keyword(b"true")
        elif byte == 102:  # b'f'
            self.keyword(b"false")
        elif byte == 110:  # b'n'
            self.keyword(b"null")
        else:
            raise _malformed(self.pos, "invalid PDF value token")

    def dictionary(self, depth: int) -> list[DictEntry]:
        if depth > MAX_SYNTAX_DEPTH:
            raise _limit_issue(self.pos, "PDF dictionary depth", MAX_SYNTAX_DEPTH, depth)
        data = self.bytes
        length = len(data)
        if length - self.pos < 2:
            raise _incomplete(self.pos, "PDF dictionary is truncated")
        if data[self.pos : self.pos + 2] != b"<<":
            raise _malformed(self.pos, "expected PDF dictionary")
        self.pos += 2
        entries: list[DictEntry] = []
        while True:
            self.skip_space()
            if length - self.pos < 2:
                raise _incomplete(self.pos, "PDF dictionary is truncated")
            if data[self.pos : self.pos + 2] == b">>":
                self.pos += 2
                break
            start = self.pos
            if len(entries) >= MAX_DICTIONARY_ENTRIES:
                raise _limit_issue(
                    self.pos,
                    "PDF dictionary entries",
                    MAX_DICTIONARY_ENTRIES,
                    len(entries) + 1,
                )
            key = self.name()
            self.skip_space()
            value_start = self.pos
            parent_path = self.resource_path
            if parent_path == 0 and depth == 0 and key == b"Resources":
                self.resource_path = 1
            elif parent_path == 1 and depth == 2 and key == b"ExtGState":
                self.resource_path = 2
            else:
                self.resource_path = 0
            try:
                self.skip_value(depth + 1)
            finally:
                self.resource_path = parent_path
            entries.append(
                DictEntry(
                    name=key,
                    pair_start=start,
                    pair_end=self.pos,
                    value_start=value_start,
                    value_end=self.pos,
                )
            )
        if depth > 0 and len(entries) > 1:
            order = sorted(range(len(entries)), key=lambda idx: entries[idx].name)
            for pos in range(len(order) - 1):
                i0 = order[pos]
                i1 = order[pos + 1]
                if entries[i0].name != entries[i1].name:
                    continue
                err = _ambiguous(
                    entries[i1].pair_start,
                    "duplicate nested PDF dictionary keys have undefined value",
                )
                if (
                    not self.collect_resource_duplicate
                    or self.resource_path != 2
                    or depth != 4
                    or self.resource_duplicate is not None
                ):
                    raise err
                first = entries[min(i0, i1)]
                second = entries[max(i0, i1)]
                first_ref = exact_reference(first.value(data))
                second_ref = exact_reference(second.value(data))
                if first_ref is None or second_ref is None:
                    raise err
                self.resource_duplicate = ResourceDuplicate(
                    first=first_ref,
                    second=second_ref,
                    blank_start=second.pair_start,
                    blank_end=second.pair_end,
                )
        return entries

    def at_end(self) -> bool:
        self.skip_space()
        return self.pos == len(self.bytes)


def parse_object_head(data: bytes) -> ObjectHead:
    """Parse one indirect object header in strict mode (`parser.rs:540-542`)."""
    return _parse_object_head_mode(data, False)


def parse_resource_repair_candidate(data: bytes) -> ObjectHead:
    """Parse one indirect object allowing a single `Resources/ExtGState` duplicate."""
    return _parse_object_head_mode(data, True)


def _parse_object_head_mode(data: bytes, resource_repair: bool) -> ObjectHead:
    parser = Syntax(data)
    parser.collect_resource_duplicate = resource_repair
    number = parser.unsigned()
    generation = parser.unsigned()
    parser.skip_space()
    parser.keyword(b"obj")
    parser.skip_space()
    value_start = parser.pos
    if data[value_start : value_start + 2] == b"<<":
        entries = parser.dictionary(0)
        value_end = parser.pos
        for entry in entries:
            entry.pair_start -= value_start
            entry.pair_end -= value_start
            entry.value_start -= value_start
            entry.value_end -= value_start
        dictionary: Dictionary | None = Dictionary(
            raw=data[value_start:value_end],
            entries=entries,
        )
    else:
        parser.skip_value(0)
        dictionary = None
    value_end = parser.pos
    parser.skip_space()
    if parser.consume_keyword(b"stream"):
        byte = parser._peek()
        if byte == 10:  # b'\n'
            parser.pos += 1
        elif byte == 13:  # b'\r'
            parser.pos += 1
            # A read ending in CR cannot yet distinguish CR from CRLF.
            if parser._peek() == 10:
                parser.pos += 1
        else:
            raise _malformed(parser.pos, "PDF stream requires an end-of-line marker")
        tail: ObjectTail = StreamTail(data_start=parser.pos)
    elif parser.consume_keyword(b"endobj"):
        tail = EndObjectTail(end=parser.pos)
    else:
        raise _malformed(parser.pos, "PDF object lacks endobj or stream")

    if number > U32_MAX:
        raise _malformed(0, "PDF object number exceeds 32 bits")
    if generation > U16_MAX:
        raise _malformed(0, "PDF generation exceeds 16 bits")
    if number == 0:
        raise _malformed(0, "PDF object zero is reserved")

    is_dict = data[value_start:value_end].startswith(b"<<")
    return ObjectHead(
        reference=PdfRef(number, generation),
        dictionary=dictionary,
        dictionary_start=value_start if is_dict else None,
        scalar=None if (value_start == value_end or is_dict) else (value_start, value_end),
        bytes=data,
        tail=tail,
        max_reference=parser.max_reference,
        references=parser.references,
        resource_duplicate=parser.resource_duplicate,
    )


def exact_unsigned(data: bytes) -> int | None:
    """Parse an exact nonnegative PDF integer (`parser.rs:636-640`)."""
    parser = Syntax(data)
    try:
        value = parser.unsigned()
    except ParseError:
        return None
    return value if parser.at_end() else None


def exact_reference(data: bytes) -> PdfRef | None:
    """Parse an exact indirect object reference (`parser.rs:642-646`)."""
    parser = Syntax(data)
    try:
        value = parser.reference()
    except ParseError:
        return None
    return value if parser.at_end() else None


def exact_name(data: bytes) -> bytes | None:
    """Parse and unescape an exact PDF name token (`parser.rs:648-653`)."""
    parser = Syntax(data)
    parser.skip_space()
    try:
        value = parser.name()
    except ParseError:
        return None
    return value if parser.at_end() else None


def unsigned_array(data: bytes, max_items: int) -> list[int] | None:
    """Parse a bounded direct array of nonnegative integers (`parser.rs:655-674`)."""
    parser = Syntax(data)
    parser.skip_space()
    try:
        parser.expect_byte(91, "expected PDF integer array")  # b'['
        result: list[int] = []
        while True:
            parser.skip_space()
            if parser._peek() == 93:  # b']'
                parser.pos += 1
                break
            if len(result) >= max_items:
                return None
            result.append(parser.unsigned())
    except ParseError:
        return None
    return result if parser.at_end() else None


def first_id_string(data: bytes) -> bytes | None:
    """Return the first raw string of a two-string trailer `/ID` array (`parser.rs:678-699`)."""
    parser = Syntax(data)
    parser.skip_space()
    try:
        parser.expect_byte(91, "expected PDF ID array")  # b'['
    except ParseError:
        return None
    first_start = 0
    first_end = 0
    length = len(data)
    for index in range(2):
        parser.skip_space()
        start = parser.pos
        if start >= length or data[start] not in (40, 60):  # b'(', b'<'
            return None
        if data[start : start + 2] == b"<<":
            return None
        try:
            parser.skip_value(0)
        except ParseError:
            return None
        if index == 0:
            first_start = start
            first_end = parser.pos
    parser.skip_space()
    try:
        parser.expect_byte(93, "expected PDF ID array end")  # b']'
    except ParseError:
        return None
    return data[first_start:first_end] if parser.at_end() else None


def valid_text_string(data: bytes) -> bool:
    """Whether `data` is a single direct literal or hexadecimal string (`parser.rs:701-710`)."""
    parser = Syntax(data)
    parser.skip_space()
    pos = parser.pos
    if pos >= len(data) or data[pos] not in (40, 60) or data[pos : pos + 2] == b"<<":
        return False
    try:
        parser.skip_value(0)
    except ParseError:
        return False
    return parser.at_end()


def reference_array(data: bytes, max_items: int) -> list[PdfRef] | None:
    """Parse a bounded direct array of indirect references (`parser.rs:712-729`)."""
    parser = Syntax(data)
    parser.skip_space()
    try:
        parser.expect_byte(91, "expected PDF array")  # b'['
        result: list[PdfRef] = []
        while True:
            parser.skip_space()
            if parser._peek() == 93:  # b']'
                parser.pos += 1
                break
            if len(result) >= max_items:
                return None
            result.append(parser.reference())
    except ParseError:
        return None
    return result if parser.at_end() else None


def goto_destination(data: bytes) -> bytes | None:
    """Extract `/D` from a direct local GoTo action dictionary (`parser.rs:733-758`)."""
    parser = Syntax(data)
    parser.skip_space()
    try:
        entries = parser.dictionary(0)
    except ParseError:
        return None
    if not parser.at_end() or len(entries) > 3:
        return None
    destination: bytes | None = None
    goto = False
    action_type = False
    for entry in entries:
        key = entry.name
        if key == b"Type" and not action_type and exact_name(entry.value(data)) == b"Action":
            action_type = True
        elif key == b"S" and not goto and exact_name(entry.value(data)) == b"GoTo":
            goto = True
        elif key == b"D" and destination is None:
            destination = entry.value(data)
        else:
            return None
    return destination if goto else None


def destination_page(data: bytes) -> PdfRef | None:
    """Return the target page reference of a direct destination array (`parser.rs:760-781`)."""
    parser = Syntax(data)
    parser.skip_space()
    try:
        parser.expect_byte(91, "expected PDF destination array")  # b'['
        page = parser.reference()
        parser.skip_space()
        mode = parser.name()
        if not mode:
            return None
        while True:
            parser.skip_space()
            if parser._peek() == 93:  # b']'
                parser.pos += 1
                break
            parser.skip_value(0)
    except ParseError:
        return None
    return page if parser.at_end() else None


def array_values(data: bytes) -> Iterator[bytes]:
    """Yield raw slices of each direct array item, raising `ParseError` on bad syntax.

    Opening `[` is validated eagerly before returning the iterator (`parser.rs:784-825`).
    """
    parser = Syntax(data)
    parser.skip_space()
    parser.expect_byte(91, "expected PDF array")  # b'['
    return _iter_array_values(parser)


def _iter_array_values(parser: Syntax) -> Iterator[bytes]:
    data = parser.bytes
    length = len(data)
    while True:
        parser.skip_space()
        if parser.pos < length and data[parser.pos] == 93:  # b']'
            parser.pos += 1
            if not parser.at_end():
                raise _malformed(parser.pos, "trailing data after PDF array")
            return
        start = parser.pos
        parser.references.clear()
        parser.skip_value(0)
        yield data[start : parser.pos]


def xyz_destination_page(data: bytes) -> PdfRef | None:
    """Strict `[page /XYZ left top zoom]` admission for name trees (`parser.rs:829-852`)."""
    page = destination_page(data)
    if page is None:
        return None
    try:
        values = array_values(data)
        next(values)
        if exact_name(next(values)) != b"XYZ":
            return None
        for _ in range(3):
            raw = next(values)
            if raw == b"null":
                continue
            parser = Syntax(raw)
            start, end, _ = parser.read_number_token()
            number = float(raw[start:end].decode("ascii"))
            if not parser.at_end() or not math.isfinite(number):
                return None
        extra = next(values, None)
    except (ParseError, StopIteration, UnicodeDecodeError, ValueError):
        return None
    return page if extra is None else None


def media_box(data: bytes) -> tuple[float, float, float, float] | None:
    """Parse a direct 4-number MediaBox with positive width and height (`parser.rs:854-875`)."""
    parser = Syntax(data)
    parser.skip_space()
    coords: list[float] = []
    try:
        parser.expect_byte(91, "expected PDF array")  # b'['
        for _ in range(4):
            parser.skip_space()
            start, end, _ = parser.read_number_token()
            number = float(data[start:end].decode("ascii"))
            if not math.isfinite(number):
                return None
            coords.append(number)
        parser.skip_space()
        parser.expect_byte(93, "expected PDF array end")  # b']'
    except (ParseError, UnicodeDecodeError, ValueError):
        return None
    if parser.at_end() and coords[2] > coords[0] and coords[3] > coords[1]:
        return (coords[0], coords[1], coords[2], coords[3])
    return None


__all__ = [
    "DICT_ENTRY_BYTES",
    "MAX_DICTIONARY_ENTRIES",
    "MAX_REFERENCES_PER_OBJECT",
    "MAX_SYNTAX_DEPTH",
    "PDF_REF_BYTES",
    "DictEntry",
    "Dictionary",
    "EndObjectTail",
    "ObjectHead",
    "ObjectTail",
    "ParseError",
    "ParseIssue",
    "ResourceDuplicate",
    "StreamTail",
    "Syntax",
    "array_values",
    "destination_page",
    "exact_name",
    "exact_reference",
    "exact_unsigned",
    "first_id_string",
    "goto_destination",
    "is_delimiter",
    "is_space",
    "media_box",
    "parse_object_head",
    "parse_resource_repair_candidate",
    "reference_array",
    "unsigned_array",
    "valid_text_string",
    "xyz_destination_page",
]
