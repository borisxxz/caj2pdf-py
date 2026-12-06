"""Bounded TTKN rights metadata wrapper parser.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/pdf/input/ttkn/wrapper.rs`
(MIT licence).

Hashes the exact original XML bytes surrounding `<rights>...</rights>`, never
reserialized XML. Never resolves DTDs, external entities, URLs, or references.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ....error import (
    U64_MAX,
    Caj2pdfError,
    MalformedError,
    UnsupportedFormatError,
    limit,
)
from ....iosrc import Cancellation, RangedSource, read_exact_at
from ....limits import Limits
from ...types import PdfRange
from . import crypto

if TYPE_CHECKING:
    from . import TtknResponse

MAX_XML_BYTES = 16 * 1024
MAX_XML_DEPTH = 32
_ASCII_WS_BYTES = b" \t\n\x0c\r"
_ASCII_WS_SET = frozenset(_ASCII_WS_BYTES)
_HEX_BYTES = frozenset(b"0123456789abcdefABCDEF")
_XML_WS = frozenset((9, 10, 13, 32))
_NAME_STOP = _XML_WS | frozenset(b"<>/'\"=?")


@dataclass(slots=True)
class Wrapper:
    """Verified PDF byte range and derived 16-byte AESV2 file key (`wrapper.rs:18-21`)."""

    pdf: PdfRange
    key: bytearray

    def clear(self) -> None:
        crypto.zeroize(self.key)


def _malformed() -> MalformedError:
    return MalformedError(reason="invalid TTKN rights metadata")


def _unsupported() -> UnsupportedFormatError:
    return UnsupportedFormatError(reason="unsupported TTKN rights profile")


def read_chunked(
    source: RangedSource,
    offset: int,
    length: int,
    limits: Limits,
    cancellation: Cancellation,
) -> bytes:
    """Read `length` bytes at `offset` in bounded `io_chunk_bytes` steps (`wrapper.rs:31-45`)."""
    if length == 0:
        return b""
    chunk = limits.io_chunk_bytes
    if length <= chunk:
        return read_exact_at(source, offset, length, limits, cancellation)
    parts: list[bytes] = []
    done = 0
    while done < length:
        at = offset + done
        if at > U64_MAX:
            raise _malformed()
        step = min(length - done, chunk)
        parts.append(read_exact_at(source, at, step, limits, cancellation))
        done += step
    return b"".join(parts)


def decimal(raw: bytes) -> int:
    """Parse an exact unsigned 64-bit ASCII decimal integer (`wrapper.rs:47-56`)."""
    if not raw or not all(48 <= b <= 57 for b in raw):
        raise _malformed()
    value = 0
    for byte in raw:
        value = value * 10 + (byte - 48)
        if value > U64_MAX:
            raise _malformed()
    return value


def decode_base64(raw: bytes) -> bytes:
    """Strict RFC 4648 standard base64 decode without whitespace (`wrapper.rs:157-159`)."""
    if len(raw) % 4 != 0:
        raise _malformed()
    try:
        out = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError):
        raise _malformed() from None
    if base64.b64encode(out) != raw:
        raise _malformed()
    return out


def open_wrapper(
    source: RangedSource,
    span: PdfRange,
    response: TtknResponse,
    limits: Limits,
    cancellation: Cancellation,
) -> Wrapper:
    """Validate the TTKN trailer & XML metadata and derive the 16-byte file key."""
    limits.validate()
    limits.check_input_size(span.length)
    end = span.end()
    if end is None or end > source.size():
        raise _malformed()
    count = min(span.length, 128)
    tail = read_chunked(source, end - count, count, limits, cancellation)
    marker = tail.rfind(b"startrights ")
    if marker < 0:
        raise _unsupported()
    declaration = tail[marker + 12 :].strip(_ASCII_WS_BYTES)
    comma = declaration.find(b",")
    if comma < 0:
        raise _malformed()
    start = decimal(declaration[:comma])
    length = decimal(declaration[comma + 1 :])
    min_start = min(span.offset + 12, U64_MAX)
    if start < min_start or length == 0 or start + length != (end - count + marker):
        raise _malformed()
    if length > MAX_XML_BYTES:
        raise limit("TTKN XML bytes", MAX_XML_BYTES, length)
    limits.check_allocation(length)
    framing = read_chunked(source, start - 12, 12, limits, cancellation)
    if framing != b"WebFastLoad\x00":
        raise _malformed()
    xml = read_chunked(source, start, length, limits, cancellation)
    fields = parse_metadata(xml)
    if fields.password is None or fields.iv is None or fields.rights is None:
        raise _malformed()
    password_raw = decode_base64(xml[fields.password[0] : fields.password[1]])
    iv_raw = bytearray(decode_base64(xml[fields.iv[0] : fields.iv[1]]))
    rights_raw = decode_base64(xml[fields.rights[0] : fields.rights[1]])
    try:
        if (
            len(password_raw) != 48
            or len(iv_raw) != 32
            or not rights_raw
            or len(rights_raw) % 16 != 0
        ):
            raise _unsupported()
        password = crypto.unwrap_aes256_cbc(
            response.raw_bytes(), crypto.WRAPPING_IV, password_raw
        )
        try:
            sha = hashlib.sha256()
            sha.update(memoryview(password)[:32])
            sha.update(memoryview(xml)[: fields.rights[0]])
            sha.update(memoryview(xml)[fields.rights[1] :])
            rights_key = bytearray(sha.digest())
            try:
                rights = crypto.unwrap_aes256_cbc(
                    rights_key, memoryview(iv_raw)[:16], rights_raw
                )
                try:
                    nul = rights.find(0)
                    plain_len = len(rights) if nul < 0 else nul
                    if any(b != 0 for b in rights[plain_len:]):
                        raise crypto.rejected()
                    rights_slice = rights[:plain_len]
                    try:
                        enc_start, enc_end = encrypt_field_span(rights_slice)
                    except Caj2pdfError:
                        raise crypto.rejected() from None
                    finally:
                        crypto.zeroize(rights_slice)
                    enc_len = enc_end - enc_start
                    if enc_len != 32 or not all(
                        b in _HEX_BYTES for b in memoryview(rights)[enc_start:enc_end]
                    ):
                        raise crypto.rejected()
                    sha1 = hashlib.sha1()
                    sha1.update(memoryview(rights)[enc_start:enc_end])
                    sha1.update(b"AppendCA")
                    digest = bytearray(sha1.digest())
                    try:
                        key = bytearray(digest[:16])
                    finally:
                        crypto.zeroize(digest)
                finally:
                    crypto.zeroize(rights)
            finally:
                crypto.zeroize(rights_key)
        finally:
            crypto.zeroize(password)
    finally:
        crypto.zeroize(iv_raw)

    return Wrapper(
        pdf=PdfRange(offset=span.offset, length=start - 12 - span.offset),
        key=key,
    )


@dataclass(slots=True)
class MetadataFields:
    """Byte spans extracted from `<right-meta>` (`wrapper.rs:162-169`)."""

    password: tuple[int, int] | None = None
    iv: tuple[int, int] | None = None
    rights: tuple[int, int] | None = None
    version: bool = False
    auth: bool = False
    permit: bool = False


@dataclass(slots=True)
class _Element:
    name: bytes
    content: int


def _path(stack: list[_Element], names: tuple[bytes, ...]) -> bool:
    return len(stack) == len(names) and all(
        elem.name == name for elem, name in zip(stack, names, strict=True)
    )


def _skip_xml_ws(xml: bytes | bytearray, pos: int) -> int:
    length = len(xml)
    while pos < length and xml[pos] in _XML_WS:
        pos += 1
    return pos


def _read_xml_name(xml: bytes | bytearray, pos: int) -> tuple[bytes, int]:
    start = pos
    length = len(xml)
    while pos < length and xml[pos] not in _NAME_STOP:
        pos += 1
    if pos == start:
        raise _malformed()
    return (bytes(xml[start:pos]), pos)


def _read_attr_value(xml: bytes | bytearray, pos: int) -> tuple[bytes, int]:
    length = len(xml)
    if pos >= length or xml[pos] not in (34, 39):  # '"' or "'"
        raise _malformed()
    quote = xml[pos]
    pos += 1
    start = pos
    while pos < length and xml[pos] != quote:
        if xml[pos] == 60:  # '<'
            raise _malformed()
        pos += 1
    if pos >= length:
        raise _malformed()
    return (bytes(xml[start:pos]), pos + 1)


def _parse_xml_decl(body: bytes | bytearray) -> None:
    """Validate XML 1.0 declaration with strict `version`, `encoding`, `standalone` order."""
    pos = _skip_xml_ws(body, 0)
    ordered_keys: list[bytes] = []
    attrs: dict[bytes, bytes] = {}
    length = len(body)
    while pos < length:
        key, pos = _read_xml_name(body, pos)
        if key in attrs:
            raise _malformed()
        pos = _skip_xml_ws(body, pos)
        if pos >= length or body[pos] != 61:  # '='
            raise _malformed()
        pos = _skip_xml_ws(body, pos + 1)
        val, pos = _read_attr_value(body, pos)
        ordered_keys.append(key)
        attrs[key] = val
        next_pos = _skip_xml_ws(body, pos)
        if next_pos == pos and pos < length:
            raise _malformed()
        pos = next_pos
    order_rank = {b"version": 0, b"encoding": 1, b"standalone": 2}
    prev_rank = -1
    for key in ordered_keys:
        rank = order_rank.get(key)
        if rank is None or rank <= prev_rank:
            raise _malformed()
        prev_rank = rank
    version = attrs.get(b"version")
    if version is None:
        raise _malformed()
    if version != b"1.0":
        raise _unsupported()
    encoding = attrs.get(b"encoding")
    if encoding is not None and encoding.lower() != b"utf-8":
        raise _unsupported()
    standalone = attrs.get(b"standalone")
    if standalone is not None and standalone not in (b"yes", b"no"):
        raise _malformed()


def _has_closed_doctype(xml: bytes | bytearray, pos: int) -> bool:
    """Check whether `<!DOCTYPE ...>` terminates cleanly respecting quotes and `[...]` subset."""
    length = len(xml)
    in_subset = False
    quote: int | None = None
    while pos < length:
        ch = xml[pos]
        if quote is not None:
            if ch == quote:
                quote = None
        elif ch in (34, 39):  # '"', "'"
            quote = ch
        elif ch == 91:  # '['
            if in_subset:
                return False
            in_subset = True
        elif ch == 93:  # ']'
            if not in_subset:
                return False
            in_subset = False
        elif ch == 60 and not in_subset:  # bare '<' outside internal subset
            return False
        elif ch == 62 and not in_subset:  # closing '>'
            return True
        pos += 1
    return False


def _check_text_ampersand(chunk: bytes | bytearray) -> None:
    """Distinguish closed entity reference (`unsupported`) from bare/unclosed `&` (`malformed`)."""
    amp = chunk.find(b"&")
    if amp < 0:
        return
    semi = chunk.find(b";", amp + 1)
    if semi < 0 or semi == amp + 1:
        raise _malformed()
    ref_body = chunk[amp + 1 : semi]
    if any(b in _XML_WS or b in (38, 60) for b in ref_body):
        raise _malformed()
    raise _unsupported()


def _visit_xml(
    xml: bytes | bytearray,
    root: bytes,
    callback: Callable[[list[_Element], tuple[int, int], bytes | None], None],
) -> None:
    """Strict, bounded, byte-span-preserving XML visitor without entity/DTD resolution."""
    try:
        xml.decode("utf-8")
    except UnicodeDecodeError:
        raise _malformed() from None
    stack: list[_Element] = []
    seen_root = False
    seen_declaration = False
    pos = 0
    length = len(xml)
    while pos < length:
        before = pos
        if xml[pos] != 60:  # text node
            next_lt = xml.find(b"<", pos)
            text_end = length if next_lt < 0 else next_lt
            chunk = xml[pos:text_end]
            _check_text_ampersand(chunk)
            if b"]]>" in chunk:
                raise _malformed()
            if not stack and not all(b in _ASCII_WS_SET for b in chunk):
                raise _malformed()
            pos = text_end
            continue

        if xml.startswith(b"<!--", pos):
            end_comment = xml.find(b"-->", pos + 4)
            if end_comment < 0:
                raise _malformed()
            comment_body = xml[pos + 4 : end_comment]
            if b"--" in comment_body or comment_body.endswith(b"-"):
                raise _malformed()
            pos = end_comment + 3
            continue

        if xml.startswith(b"<?xml", pos) and (
            pos + 5 < length and xml[pos + 5] in _XML_WS
        ):
            end_decl = xml.find(b"?>", pos + 5)
            if end_decl < 0:
                raise _malformed()
            if seen_root or seen_declaration:
                raise _unsupported()
            _parse_xml_decl(xml[pos + 5 : end_decl])
            seen_declaration = True
            pos = end_decl + 2
            continue

        if xml.startswith(b"<![CDATA[", pos):
            if xml.find(b"]]>", pos + 9) < 0:
                raise _malformed()
            raise _unsupported()

        if xml.startswith(b"<!DOCTYPE", pos) and (
            pos + 9 < length and xml[pos + 9] in _XML_WS
        ):
            if not _has_closed_doctype(xml, pos + 9):
                raise _malformed()
            raise _unsupported()

        if xml.startswith(b"<?", pos):
            _pi_name, after_pi = _read_xml_name(xml, pos + 2)
            if xml.find(b"?>", after_pi) < 0:
                raise _malformed()
            raise _unsupported()

        if xml.startswith(b"<!", pos):
            raise _malformed()

        if xml.startswith(b"</", pos):
            name, cur = _read_xml_name(xml, pos + 2)
            cur = _skip_xml_ws(xml, cur)
            if cur >= length or xml[cur] != 62:  # '>'
                raise _malformed()
            if not stack or stack[-1].name != name:
                raise _malformed()
            callback(stack, (stack[-1].content, before), None)
            stack.pop()
            pos = cur + 1
            continue

        # Start or empty element: check root and depth before reading attributes.
        name, cur = _read_xml_name(xml, pos + 1)
        if not stack:
            if seen_root or name != root:
                raise _malformed()
            seen_root = True
        if len(stack) == MAX_XML_DEPTH:
            raise _malformed()
        seen_attrs: set[bytes] = set()
        kind: bytes | None = None
        while True:
            ws_end = _skip_xml_ws(xml, cur)
            if ws_end >= length:
                raise _malformed()
            if xml[ws_end] == 62:  # '>'
                empty = False
                cur = ws_end + 1
                break
            if xml.startswith(b"/>", ws_end):
                empty = True
                cur = ws_end + 2
                break
            if ws_end == cur:
                raise _malformed()
            attr_name, cur = _read_xml_name(xml, ws_end)
            if attr_name in seen_attrs:
                raise _malformed()
            seen_attrs.add(attr_name)
            cur = _skip_xml_ws(xml, cur)
            if cur >= length or xml[cur] != 61:  # '='
                raise _malformed()
            cur = _skip_xml_ws(xml, cur + 1)
            attr_val, cur = _read_attr_value(xml, cur)
            if attr_name == b"type":
                kind = attr_val

        stack.append(_Element(name=name, content=cur))
        callback(stack, (0, 0), kind)
        if empty:
            callback(stack, (cur, cur), None)
            stack.pop()
        pos = cur

    if not seen_root or stack:
        raise _malformed()


def parse_metadata(xml: bytes) -> MetadataFields:
    """Validate and extract unique `<right-meta>` spans (`wrapper.rs:268-307`)."""
    fields = MetadataFields()

    def _on_event(
        stack: list[_Element],
        span: tuple[int, int],
        kind: bytes | None,
    ) -> None:
        if span == (0, 0):
            if _path(stack, (b"right-meta", b"protect", b"auth")):
                if fields.auth or kind != b"1":
                    raise _unsupported()
                fields.auth = True
            if _path(stack, (b"right-meta", b"protect", b"auth", b"permit")):
                if fields.permit or kind != b"3":
                    raise _unsupported()
                fields.permit = True
            return
        if _path(stack, (b"right-meta", b"version")):
            if fields.version or xml[span[0] : span[1]].strip(_ASCII_WS_BYTES) != b"2.0":
                raise _unsupported()
            fields.version = True
        elif _path(stack, (b"right-meta", b"protect", b"auth", b"permit", b"password")):
            if fields.password is not None:
                raise _malformed()
            fields.password = span
        elif _path(stack, (b"right-meta", b"protect", b"auth", b"iv")):
            if fields.iv is not None:
                raise _malformed()
            fields.iv = span
        elif _path(stack, (b"right-meta", b"rights")):
            if fields.rights is not None:
                raise _malformed()
            fields.rights = span

    _visit_xml(xml, b"right-meta", _on_event)
    if not fields.version or not fields.auth or not fields.permit:
        raise _unsupported()
    return fields


def encrypt_field_span(xml: bytes | bytearray) -> tuple[int, int]:
    """Validate and return the byte span of `<rights><encrypt>` without copying."""
    found: list[tuple[int, int]] = []

    def _on_event(
        stack: list[_Element],
        span: tuple[int, int],
        _kind: bytes | None,
    ) -> None:
        if span != (0, 0) and _path(stack, (b"rights", b"encrypt")):
            if found:
                raise _malformed()
            found.append(span)

    _visit_xml(xml, b"rights", _on_event)
    if not found:
        raise _malformed()
    return found[0]


def encrypt_field(xml: bytes | bytearray) -> bytes:
    """Validate and extract the unique `<rights><encrypt>` bytes (`wrapper.rs:309-319`)."""
    start, end = encrypt_field_span(xml)
    return bytes(xml[start:end])


__all__ = [
    "MAX_XML_BYTES",
    "MAX_XML_DEPTH",
    "MetadataFields",
    "Wrapper",
    "decimal",
    "decode_base64",
    "encrypt_field",
    "open_wrapper",
    "parse_metadata",
    "read_chunked",
]
