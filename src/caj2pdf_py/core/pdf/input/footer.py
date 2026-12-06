"""Observed CAJ download metadata recognition after a PDF's logical EOF.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/pdf/input/footer.rs` (MIT licence).

Recognizes only bounded suffixes already read by the tail scanner; never
interprets metadata as PDF syntax or follows a metadata URL.
"""

from __future__ import annotations

import struct
import zlib

from ...error import cancelled
from ...iosrc import Cancellation

_FORBIDDEN_MARKERS: tuple[bytes, ...] = (
    b"startxref",
    b"%%EOF",
    b"xref",
    b"trailer",
    b"obj",
)
_GB2312_PREFIX = b'WebFastLoad\r\n<?xml version="1.0" encoding="gb2312"?>'
_MAX_DECODED_BYTES = 4 * 1024 * 1024
_SCRATCH_BYTES = 4096


def recognized(suffix: bytes, offset: int, cancellation: Cancellation) -> bool:
    """Whether `suffix` after `%%EOF` matches an observed CAJ footer (`footer.rs:10-50`)."""
    if any(marker in suffix for marker in _FORBIDDEN_MARKERS):
        return False
    if suffix.startswith(_GB2312_PREFIX):
        raw_xml = suffix[len(_GB2312_PREFIX) :]
        if not raw_xml.isascii():
            return False
        text = raw_xml.decode("ascii")
        if not (
            text.startswith("<FileProperty-Package>")
            and text.endswith("</FileProperty-Package>")
        ):
            return False
        inner = text[len("<FileProperty-Package>") : -len("</FileProperty-Package>")]
        return _plain_fields(inner, ("DOI", "SCODE", "PCODE", "DURL"))
    if suffix.startswith((b"WebFastLoadP", b"WebFastLoadW")):
        return True
    if suffix.startswith(b"WebFastLoad"):
        payload = suffix[len(b"WebFastLoad") :]
        if payload and not payload.startswith(b"\xef\xbb\xbf"):
            return _framed(payload, offset + 11, cancellation)
    return _property(suffix)


def _property(suffix: bytes) -> bool:
    if suffix.startswith(b"WebFastLoad"):
        suffix = suffix[len(b"WebFastLoad") :]
    if not suffix:
        return True
    if not suffix.startswith(b"\xef\xbb\xbf"):
        return False
    try:
        xml = suffix[3:].decode("utf-8")
    except UnicodeDecodeError:
        return False
    if not (xml.startswith("<FileProperty>") and xml.endswith("</FileProperty>")):
        return False
    inner = xml[len("<FileProperty>") : -len("</FileProperty>")]
    return _plain_fields(inner, ("Doi", "FileName", "TableName", "Type"))


def _plain_fields(fields: str, tags: tuple[str, ...]) -> bool:
    for tag in tags:
        prefix = f"<{tag}"
        if not fields.startswith(prefix):
            return False
        rest = fields[len(prefix) :]
        if rest.startswith(" />"):
            fields = rest[3:]
            continue
        if not rest.startswith(">"):
            return False
        rest = rest[1:]
        split_at = rest.find("</")
        if split_at < 0:
            return False
        text = rest[:split_at]
        closing = rest[split_at + 2 :]
        for ch in text:
            if ch in ("<", ">", "&", "\ufffe", "\uffff") or (
                ch < " " and ch not in ("\t", "\r", "\n")
            ):
                return False
        close_marker = f"{tag}>"
        if not closing.startswith(close_marker):
            return False
        fields = closing[len(close_marker) :]
    return fields == ""


def _framed(payload: bytes, position: int, cancellation: Cancellation) -> bool:
    if len(payload) < 8:
        return False
    decoded, encoded = struct.unpack_from("<II", payload, 0)
    if decoded == 0 or decoded > _MAX_DECODED_BYTES or encoded > len(payload) - 8:
        return False
    rest = payload[8 + encoded :]
    if not rest.startswith(b"APPINFOSIGN "):
        return False
    if rest[len(b"APPINFOSIGN ") :] != str(position).encode("ascii"):
        return False
    compressed = payload[8 : 8 + encoded]
    inflater = zlib.decompressobj(wbits=15)
    in_pos = 0
    total_out = 0
    pending = b""
    while True:
        if cancellation.is_cancelled():
            raise cancelled()
        if pending:
            source_chunk = pending
            fed_from_input = False
        else:
            source_chunk = compressed[in_pos : in_pos + _SCRATCH_BYTES]
            in_pos += len(source_chunk)
            fed_from_input = len(source_chunk) > 0
        try:
            out = inflater.decompress(source_chunk, _SCRATCH_BYTES)
        except zlib.error:
            return False
        total_out += len(out)
        if total_out > decoded:
            return False
        pending = inflater.unconsumed_tail
        if inflater.eof:
            consumed_all = in_pos == encoded and not pending and not inflater.unused_data
            return consumed_all and total_out == decoded
        if not out and not pending and not fed_from_input:
            return False


def block_padding(suffix: bytes, extent: int) -> bool:
    """Whether `suffix` is 16-byte PKCS#7-like block padding after `%%EOF` (`footer.rs:154-159`)."""
    if suffix.startswith(b"WebFastLoad"):
        suffix = suffix[len(b"WebFastLoad") :]
    n = len(suffix)
    return 1 <= n <= 16 and extent % 16 == 0 and all(byte == n for byte in suffix)


__all__ = ["block_padding", "recognized"]
