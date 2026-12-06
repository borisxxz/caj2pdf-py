"""C8 application-info URI links (`PointsM` / `Link` / `LineStyle=4` / `ShowType=1`).

Ported from caj2pdf-rust `crates/caj2pdf-core/src/hnc8/appinfo/links.rs` (MIT licence).
"""

from __future__ import annotations

from dataclasses import dataclass

from ..error import U32_MAX, Caj2pdfError, ErrorKind
from ..iosrc import Cancellation
from ..limits import Limits
from .appinfo import (
    MAX_APPLICATION_INFO_FIELD_BYTES,
    ApplicationInfo,
    ApplicationInfoDefect,
    ApplicationInfoReport,
    ApplicationInfoStatus,
    _application_info_xml,
    _decode_text,
    _EndEvent,
    _is_name_byte,
    _is_space,
    _scan,
    _scan_with,
    _start_tag,
    _StartEvent,
    _TextEvent,
    _Value,
    _XmlEvent,
)
from .container import Hnc8Reader, Location

_NOTES = ["Package", "Note-Package", "NoteItems"]
_LINK = ["Package", "Note-Package", "NoteItems", "Item"]
MAX_LINKS = 8192
MAX_COORDINATE = 1_440_000
_MAX_ATTRS = 16
# Rust 64-bit `size_of::<Link>()`: String (24) + [i32; 4] (16) + 2*u32 (8) + [u8; 3] (3) + 5 pad.
_SIZE_OF_LINK = 56
_I32_MIN = -(1 << 31)
_I32_MAX = (1 << 31) - 1
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")
_ASCII_DIGITS = frozenset("0123456789")


@dataclass(slots=True)
class Link:
    """One validated URI link note in hundredths of points (top-left origin)."""

    page: int
    ordinal: int
    rect: tuple[int, int, int, int]
    rgb: tuple[int, int, int]
    uri: str


def _parse_rust_u32(text: str) -> int | None:
    if not text:
        return None
    body = text[1:] if text.startswith("+") else text
    if not body or not all(ch in _ASCII_DIGITS for ch in body):
        return None
    val = int(body)
    return val if val <= U32_MAX else None


def _parse_rust_i32(text: str) -> int | None:
    if not text:
        return None
    body = text[1:] if text[0] in "+-" else text
    if not body or not all(ch in _ASCII_DIGITS for ch in body):
        return None
    val = int(text)
    return val if _I32_MIN <= val <= _I32_MAX else None


class _Attributes:
    __slots__ = ("entries",)

    def __init__(self, entries: list[tuple[str, str]]) -> None:
        self.entries = entries

    @classmethod
    def read(cls, tag: str, allowed: tuple[str, ...], loc: Location) -> _Attributes:
        if _start_tag(tag) is None:
            raise loc.malformed("application-info link: malformed attributes")
        rest = tag[1:]
        pos = 0
        while pos < len(rest) and _is_name_byte(rest[pos]):
            pos += 1
        rest = rest[pos:]
        entries: list[tuple[str, str]] = []
        while True:
            rest = rest.lstrip(" \t\r\n")
            if rest.startswith(">") or rest.startswith("/>"):
                break
            end = 0
            while end < len(rest) and _is_name_byte(rest[end]):
                end += 1
            name = rest[:end]
            rest = rest[end:].lstrip(" \t\r\n")
            rest = rest[1:].lstrip(" \t\r\n")  # validated '='
            quote = rest[0]
            rest = rest[1:]
            q_end = rest.find(quote)
            assert q_end >= 0
            raw_value = rest[:q_end]
            rest = rest[q_end + 1 :]
            if any(k == name for k, _ in entries):
                raise loc.malformed("application-info link: duplicate attribute")
            if name not in allowed:
                raise loc.unsupported("application-info link attribute")
            if len(entries) == _MAX_ATTRS:
                raise loc.unsupported("application-info link attribute count")
            entries.append((name, raw_value))
        return cls(entries)

    def value(self, name: str, limits: Limits, loc: Location) -> str:
        raw: str | None = None
        for k, v in self.entries:
            if k == name:
                raw = v
                break
        if raw is None:
            raise loc.malformed("application-info link: missing attribute")
        raw_bytes = len(raw.encode("utf-8"))
        ceiling = min(MAX_APPLICATION_INFO_FIELD_BYTES, limits.max_allocation_bytes)
        if raw_bytes > ceiling:
            raise loc.limit("application-info link attribute bytes", ceiling, raw_bytes)
        out = _Value()
        _decode_text(raw, out, loc)
        return out.text()

    def require(self, name: str, expected: str, limits: Limits, loc: Location) -> None:
        if self.value(name, limits, loc) != expected:
            raise loc.unsupported("application-info link appearance profile")


def parse_links(
    xml: bytes,
    info: ApplicationInfo,
    pages: int,
    limits: Limits,
    cancellation: Cancellation,
    loc: Location,
) -> list[Link]:
    """Parse validated URI links from an already-scanned application-info XML payload."""
    count = info.note_count
    if count > MAX_LINKS:
        raise loc.limit("application-info links", MAX_LINKS, count)
    planned = len(xml) * 2 + count * _SIZE_OF_LINK + 6 * MAX_APPLICATION_INFO_FIELD_BYTES
    if planned > limits.max_allocation_bytes:
        raise loc.limit(
            "application-info link allocation bytes",
            limits.max_allocation_bytes,
            planned,
        )

    links: list[Link] = []
    profile = False
    pending_page = 0
    pending_ord = 0
    pending_rgb: tuple[int, int, int] = (0, 0, 0)
    pending_rect: tuple[int, int, int, int] = (0, 0, 0, 0)
    pending_uri = ""
    has_pending = False
    has_rect = False
    has_target = False

    def handle(event: _XmlEvent) -> None:
        nonlocal profile, pending_page, pending_ord, pending_rgb
        nonlocal pending_rect, pending_uri, has_pending, has_rect, has_target

        if cancellation.is_cancelled():
            raise loc.cancelled()
        if isinstance(event, _StartEvent):
            parents = event.parents
            name = event.name
            if name == "NoteItems" and parents == _NOTES[:2]:
                attrs = _Attributes.read(
                    event.tag,
                    ("Author", "TextEncode1", "ReadOnly", "Version", "Unit", "Embedded"),
                    loc,
                )
                try:
                    ver_ok = attrs.value("Version", limits, loc) == "1.0"
                except Caj2pdfError:
                    ver_ok = False
                try:
                    unit_ok = attrs.value("Unit", limits, loc) == "PointsM"
                except Caj2pdfError:
                    unit_ok = False
                profile = ver_ok and unit_ok
            elif name == "Item" and parents == _NOTES:
                if not profile:
                    raise loc.unsupported("application-info link units or version")
                attrs = _Attributes.read(
                    event.tag,
                    ("acp", "Type", "Page", "Color", "LineStyle", "ShowType"),
                    loc,
                )
                for req_k, req_v in (("Type", "Link"), ("LineStyle", "4"), ("ShowType", "1")):
                    attrs.require(req_k, req_v, limits, loc)
                if event.empty:
                    raise loc.malformed("application-info link: missing rectangle and target")
                page = _parse_rust_u32(attrs.value("Page", limits, loc))
                if page is None:
                    raise loc.malformed("application-info link: invalid page")
                if page == 0 or page > pages:
                    raise loc.malformed("application-info link: page outside document")
                color_str = attrs.value("Color", limits, loc)
                if len(color_str) != 8 or not all(ch in _HEX_DIGITS for ch in color_str):
                    raise loc.malformed("application-info link: invalid color")
                color = int(color_str, 16)
                if (color >> 24) != 0:
                    raise loc.unsupported("application-info link color profile")
                pending_page = page
                pending_ord = len(links)
                pending_rgb = (color & 0xFF, (color >> 8) & 0xFF, (color >> 16) & 0xFF)
                pending_rect = (0, 0, 0, 0)
                pending_uri = ""
                has_pending = True
                has_rect = False
                has_target = False
            elif parents[: len(_LINK)] == _LINK:
                if parents != _LINK or not event.empty:
                    raise loc.unsupported("application-info link child structure")
                if not has_pending:
                    raise loc.malformed("application-info link: orphan child")
                if name == "RC":
                    if has_rect:
                        raise loc.malformed("application-info link: duplicate rectangle")
                    attrs = _Attributes.read(event.tag, ("l", "t", "r", "b"), loc)
                    coords: list[int] = []
                    for key in ("l", "t", "r", "b"):
                        coord = _parse_rust_i32(attrs.value(key, limits, loc))
                        if coord is None:
                            raise loc.malformed("application-info link: invalid coordinate")
                        if not (-MAX_COORDINATE <= coord <= MAX_COORDINATE):
                            raise loc.unsupported("application-info link coordinate range")
                        coords.append(coord)
                    if coords[0] >= coords[2] or coords[1] >= coords[3]:
                        raise loc.malformed("application-info link: empty or inverted rectangle")
                    pending_rect = (coords[0], coords[1], coords[2], coords[3])
                    has_rect = True
                elif name == "Item":
                    if has_target:
                        raise loc.malformed("application-info link: duplicate target")
                    attrs = _Attributes.read(event.tag, ("Type", "Aim", "ID"), loc)
                    attrs.require("Type", "UrlLink", limits, loc)
                    uri = attrs.value("Aim", limits, loc)
                    if not uri.startswith(("http://", "https://")):
                        raise loc.unsupported("application-info link URI scheme")
                    if not uri.isascii() or any(ord(c) <= 0x20 or ord(c) == 127 for c in uri):
                        raise loc.unsupported("application-info link URI encoding")
                    pending_uri = uri
                    has_target = True
                else:
                    raise loc.unsupported("application-info link child")
            elif parents == _NOTES:
                raise loc.unsupported("application-info note element")
        elif isinstance(event, _EndEvent):
            if event.path == _LINK:
                if not has_rect or not has_target:
                    raise loc.malformed("application-info link: missing rectangle or target")
                if not has_pending:
                    raise loc.malformed("application-info link: missing item")
                links.append(
                    Link(
                        page=pending_page,
                        ordinal=pending_ord,
                        rect=pending_rect,
                        rgb=pending_rgb,
                        uri=pending_uri,
                    )
                )
                has_pending = False
        elif isinstance(event, _TextEvent):
            if event.path[: len(_NOTES)] == _NOTES and any(
                not _is_space(ch) for ch in event.text
            ):
                raise loc.unsupported("application-info link text content")

    _scan_with(xml, loc, handle)
    links.sort(key=lambda item: (item.page, item.ordinal))
    return links


def application_info_with_links(reader: Hnc8Reader) -> tuple[ApplicationInfoReport, list[Link]]:
    """Read C8 application-info metadata and URI links (`appinfo/links.rs:27-71`).

    Propagates `Cancelled` and `UnsupportedFormat`; downgrades damaged packages
    to `ApplicationInfoStatus.IGNORED` after scanning the whole XML first.
    """
    try:
        found = _application_info_xml(reader)
        if found is None:
            return (ApplicationInfoReport(), [])
        xml, loc = found
        # Validate entire XML first so a damaged tail stays a warning even if an
        # unfamiliar note precedes the defect.
        info = _scan(xml, loc)
        links = parse_links(
            xml,
            info,
            reader.header.page_count,
            reader.limits,
            reader.cancellation,
            loc,
        )
        return (ApplicationInfoReport(info, ApplicationInfoStatus.READ, None), links)
    except Caj2pdfError as error:
        if error.kind in (ErrorKind.CANCELLED, ErrorKind.UNSUPPORTED_FORMAT):
            raise error from error.__cause__
        return (
            ApplicationInfoReport(
                None,
                ApplicationInfoStatus.IGNORED,
                ApplicationInfoDefect.from_error(error),
            ),
            [],
        )


__all__ = [
    "MAX_COORDINATE",
    "MAX_LINKS",
    "Link",
    "application_info_with_links",
    "parse_links",
]
