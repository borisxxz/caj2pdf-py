"""Lazy plaintext PDF view backed by bounded metadata and ciphertext ranges.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/pdf/input/ttkn/source.rs`
(MIT licence).

Streams are decrypted on demand in bounded <=8 KiB AES-128-CBC slices; the
complete document payload is never buffered.
"""

from __future__ import annotations

import io
from bisect import bisect_right
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ....error import (
    U64_MAX,
    Caj2pdfError,
    MalformedError,
    UnsupportedFormatError,
    cancelled,
    limit,
)
from ....iosrc import ByteCounter, ByteSink, Cancellation, CountingSource, RangedSource
from ....limits import Limits
from ...types import PdfRange, PdfRef
from ...writer import HEADER, _Output
from ...xref import Trailer, dense_xref_len, write_xref
from ..index import CompressedSlot, FreeSlot, InUseSlot, Reader
from ..named_destinations import name_bytes
from ..parser import (
    Dictionary,
    EndObjectTail,
    ParseError,
    Syntax,
    exact_name,
    exact_reference,
    exact_unsigned,
    first_id_string,
    is_delimiter,
    is_space,
)
from . import crypto, wrapper

if TYPE_CHECKING:
    from ...append import PdfCopySummary
    from . import TtknResponse

_ALLOWED_HANDLER_KEYS = frozenset(
    (
        b"Filter",
        b"SubFilter",
        b"V",
        b"R",
        b"Length",
        b"EncryptMetadata",
        b"CF",
        b"StrF",
        b"StmF",
    )
)
_ASCII_WS_BYTES = b" \t\n\x0c\r"
_PIECE_BYTES = 48
_SLOT_PLUS_ENTRY_BYTES = 40  # size_of::<Option<XrefSlot>>() (24) + size_of::<(PdfRef, u64)>() (16)


def _unsupported() -> UnsupportedFormatError:
    return UnsupportedFormatError(reason="unsupported TTKN PDF encryption profile")


def _malformed() -> MalformedError:
    return MalformedError(reason="invalid TTKN PDF structure")


def _parse_dictionary(raw: bytes) -> Dictionary:
    syntax = Syntax(raw)
    try:
        entries = syntax.dictionary(0)
    except ParseError:
        raise _malformed() from None
    syntax.skip_space()
    if syntax.pos != len(raw):
        raise _malformed()
    seen: set[bytes] = set()
    for entry in entries:
        if entry.name in seen:
            raise _malformed()
        seen.add(entry.name)
    return Dictionary(raw=raw, entries=entries)


def _required(dictionary: Dictionary, name: bytes) -> bytes:
    value = dictionary.value(name)
    if value is None:
        raise _unsupported()
    return value


def _check_handler(dictionary: Dictionary) -> None:
    if any(entry.name not in _ALLOWED_HANDLER_KEYS for entry in dictionary.entries):
        raise _unsupported()
    for field, expected_name in (
        (b"Filter", b"TTKN.PubSec"),
        (b"SubFilter", b"TTKN.PubSec.s1"),
        (b"StrF", b"DefaultCryptFilter"),
        (b"StmF", b"DefaultCryptFilter"),
    ):
        if exact_name(_required(dictionary, field)) != expected_name:
            raise _unsupported()
    for field, expected_num in ((b"V", 2), (b"R", 2), (b"Length", 40)):
        if exact_unsigned(_required(dictionary, field)) != expected_num:
            raise _unsupported()
    if _required(dictionary, b"EncryptMetadata") != b"true":
        raise _unsupported()
    filters = _parse_dictionary(_required(dictionary, b"CF"))
    if len(filters.entries) != 1:
        raise _unsupported()
    cf = _parse_dictionary(_required(filters, b"DefaultCryptFilter"))
    if exact_name(_required(cf, b"CFM")) != b"AESV2" or len(cf.entries) != 2:
        raise _unsupported()
    recipients = _required(cf, b"Recipients").strip(_ASCII_WS_BYTES)
    if not (recipients.startswith(b"[") and recipients.endswith(b"]")):
        raise _unsupported()
    if name_bytes(recipients[1:-1], 32) != b"AppendCA":
        raise _unsupported()


def check_filters(raw: bytes) -> None:
    """Reject `/Crypt` (including `#`-escaped forms) and indirect stream filters."""
    parser = Syntax(raw)
    parser.skip_space()
    is_array = parser.pos < len(raw) and raw[parser.pos] == 91  # b'['
    if is_array:
        parser.pos += 1
    while True:
        parser.skip_space()
        if is_array and parser.pos < len(raw) and raw[parser.pos] == 93:  # b']'
            parser.pos += 1
            break
        start = parser.pos
        try:
            parser.skip_value(0)
        except ParseError:
            raise _malformed() from None
        name = exact_name(raw[start : parser.pos])
        if name is None or name == b"Crypt":
            raise _unsupported()
        if not is_array:
            break
    parser.skip_space()
    if parser.pos != len(raw):
        raise _malformed()


def rewrite_strings(raw: bytes, key: bytes | bytearray, limits: Limits) -> bytes:
    """Decrypt PDF literal/hex strings to uppercase hex, preserving comments/names."""
    out = bytearray()
    pos = 0
    copied = 0
    length = len(raw)

    def _append(chunk: bytes) -> None:
        limits.check_allocation(len(out) + len(chunk))
        out.extend(chunk)

    while pos < length:
        byte = raw[pos]
        if byte == 37:  # b'%'
            while pos < length and raw[pos] not in (13, 10):
                pos += 1
        elif byte == 47:  # b'/'
            pos += 1
            while pos < length and not is_delimiter(raw[pos]) and not is_space(raw[pos]):
                pos += 1
        elif byte == 60 and pos + 1 < length and raw[pos + 1] == 60:  # b'<<'
            pos += 2
        elif byte in (40, 60):  # b'(', b'<'
            _append(raw[copied:pos])
            syntax = Syntax(raw[pos:])
            try:
                syntax.skip_value(0)
            except ParseError:
                raise _malformed() from None
            decoded = name_bytes(raw[pos : pos + syntax.pos], limits.max_allocation_bytes)
            if decoded is None:
                raise _malformed()
            plain = crypto.decrypt_string(key, decoded)
            _append(b"<")
            limits.check_allocation(len(out) + len(plain) * 2 + 1)
            out.extend(plain.hex().upper().encode("ascii"))
            out.append(62)  # b'>'
            pos += syntax.pos
            copied = pos
        else:
            pos += 1
    _append(raw[copied:])
    return bytes(out)


@dataclass(slots=True)
class _MetadataPiece:
    data: bytes


@dataclass(slots=True)
class _StreamPiece:
    source_offset: int
    key: bytearray


@dataclass(slots=True)
class _Piece:
    start: int
    length: int
    payload: _MetadataPiece | _StreamPiece


class _PieceBuilder:
    def __init__(self, initial_retained: int) -> None:
        self.pieces: list[_Piece] = []
        self.starts: list[int] = []
        self.size = 0
        self.retained = initial_retained

    def add(self, payload: _MetadataPiece | _StreamPiece, length: int, limits: Limits) -> None:
        extra = len(payload.data) if isinstance(payload, _MetadataPiece) else 0
        next_retained = self.retained + extra + _PIECE_BYTES
        if next_retained > U64_MAX:
            raise _malformed()
        limits.check_allocation(next_retained)
        next_size = self.size + length
        if next_size > U64_MAX:
            raise _malformed()
        if next_size > limits.max_output_bytes:
            raise limit("output bytes", limits.max_output_bytes, next_size)
        self.retained = next_retained
        self.starts.append(self.size)
        self.pieces.append(_Piece(start=self.size, length=length, payload=payload))
        self.size = next_size

    def metadata(self, data: bytes, limits: Limits) -> None:
        self.add(_MetadataPiece(data), len(data), limits)

    def clear_keys(self) -> None:
        for piece in self.pieces:
            if isinstance(piece.payload, _StreamPiece):
                crypto.zeroize(piece.payload.key)


class _PlaintextView:
    """Lazy `RangedSource` exposing decrypted TTKN PDF bytes (`source.rs:161-482`)."""

    def __init__(
        self,
        source: RangedSource,
        pieces: list[_Piece],
        starts: list[int],
        size: int,
        limits: Limits,
        cancellation: Cancellation,
    ) -> None:
        self._source = source
        self._pieces = pieces
        self._starts = starts
        self._size = size
        self._limits = limits
        self._cancellation = cancellation

    def close(self) -> None:
        for piece in self._pieces:
            if isinstance(piece.payload, _StreamPiece):
                crypto.zeroize(piece.payload.key)

    @classmethod
    def open(
        cls,
        source: RangedSource,
        span: PdfRange,
        response: TtknResponse,
        limits: Limits,
        cancellation: Cancellation,
    ) -> _PlaintextView:
        wrap = wrapper.open_wrapper(source, span, response, limits, cancellation)
        builder: _PieceBuilder | None = None
        try:
            reader = Reader(source, wrap.pdf, limits, cancellation)
            reader.allow_encrypted = True
            reader.check_header()
            latest, _ = reader.find_tail()
            if reader.read_bytes(latest, 4) != b"xref":
                raise _unsupported()
            slots, trailer = reader.read_xref_chain(latest)
            if trailer.prev is not None:
                raise _unsupported()
            if trailer.encrypt is None:
                raise _unsupported()
            if trailer.root is None:
                raise _malformed()
            encryption = trailer.encrypt
            root = trailer.root
            enc_slot = slots[encryption.number] if encryption.number < len(slots) else None
            if (
                enc_slot is None
                or enc_slot.generation != encryption.generation
                or not isinstance(enc_slot.kind, InUseSlot)
            ):
                raise _malformed()
            enc_at = enc_slot.kind.offset
            enc_head = reader.load_head(enc_at, encryption)
            if not isinstance(enc_head.tail, EndObjectTail) or enc_head.dictionary is None:
                raise _unsupported()
            reader.reject_duplicate_names(enc_head.dictionary, enc_at, encryption)
            _check_handler(enc_head.dictionary)

            index_bytes = len(slots) * _SLOT_PLUS_ENTRY_BYTES
            limits.check_allocation(index_bytes)
            builder = _PieceBuilder(index_bytes)
            builder.metadata(HEADER, limits)
            entries: list[tuple[PdfRef, int]] = []
            for number, slot in enumerate(slots):
                if slot is None:
                    continue
                if isinstance(slot.kind, FreeSlot):
                    continue
                if isinstance(slot.kind, CompressedSlot):
                    raise _unsupported()
                at = slot.kind.offset
                ref = PdfRef(number, slot.generation)
                if ref.number == 0:
                    raise _malformed()
                if ref == encryption:
                    continue
                head, _ = reader.load_object(at, ref, slots)
                obj_key = crypto.object_key(wrap.key, ref)
                entries.append((ref, builder.size))
                if isinstance(head.tail, EndObjectTail):
                    try:
                        rewritten = rewrite_strings(head.bytes[: head.tail.end], obj_key, limits)
                    finally:
                        crypto.zeroize(obj_key)
                    builder.metadata(rewritten, limits)
                    builder.metadata(b"\n", limits)
                else:
                    data_start = head.tail.data_start
                    dictionary = head.dictionary
                    if dictionary is None:
                        crypto.zeroize(obj_key)
                        raise _malformed()
                    keep_key = False
                    try:
                        filt = dictionary.value(b"Filter")
                        if filt is not None:
                            check_filters(filt)
                        length_entry = dictionary.entry(b"Length")
                        if length_entry is None:
                            raise _malformed()
                        raw_len = length_entry.value(dictionary.raw)
                        direct_len = exact_unsigned(raw_len)
                        if direct_len is not None:
                            encrypted_length = direct_len
                        else:
                            len_ref = exact_reference(raw_len)
                            if len_ref is None:
                                raise _malformed()
                            encrypted_length = reader.resolve_length(len_ref, slots)
                        if encrypted_length < 32 or encrypted_length % 16 != 0:
                            raise crypto.rejected()
                        source_at = wrap.pdf.offset + at + data_start
                        tail_blocks = wrapper.read_chunked(
                            source,
                            source_at + encrypted_length - 32,
                            32,
                            limits,
                            cancellation,
                        )
                        last_plain = crypto.decrypt_aes128_cbc(
                            obj_key, tail_blocks[:16], tail_blocks[16:]
                        )
                        plain_length = encrypted_length - 16 - crypto.padding_length(last_plain)
                        if head.dictionary_start is None:
                            raise _malformed()
                        before = head.dictionary_start + length_entry.value_start
                        after = head.dictionary_start + length_entry.value_end
                        part_before = rewrite_strings(head.bytes[:before], obj_key, limits)
                        len_bytes = str(plain_length).encode("ascii")
                        limits.check_allocation(len(part_before) + len(len_bytes))
                        part_after = rewrite_strings(head.bytes[after:data_start], obj_key, limits)
                        limits.check_allocation(
                            len(part_before) + len(len_bytes) + len(part_after)
                        )
                        builder.metadata(part_before + len_bytes + part_after, limits)
                        if plain_length != 0:
                            builder.add(
                                _StreamPiece(source_offset=source_at, key=obj_key),
                                plain_length,
                                limits,
                            )
                            keep_key = True
                        builder.metadata(b"\nendstream\nendobj\n", limits)
                    finally:
                        if not keep_key:
                            crypto.zeroize(obj_key)

            first_id = None if trailer.id is None else first_id_string(trailer.id)
            xref_trailer = Trailer(
                size=trailer.size,
                root=root,
                prev=None,
                info=trailer.info,
                id=None if first_id is None else (first_id, 0),
            )
            xref_len = dense_xref_len(xref_trailer, builder.size)
            limits.check_allocation(min(builder.retained + xref_len, U64_MAX))
            table_buf = io.BytesIO()
            table_out = _Output(table_buf, limits, cancellation)
            table_out.position = builder.size
            write_xref(table_out.write, entries, xref_trailer, builder.size, dense=True)
            builder.metadata(table_buf.getvalue(), limits)
            return cls(
                source=source,
                pieces=builder.pieces,
                starts=builder.starts,
                size=builder.size,
                limits=limits,
                cancellation=cancellation,
            )
        except BaseException:
            if builder is not None:
                builder.clear_keys()
            raise
        finally:
            wrap.clear()

    def size(self) -> int:
        return self._size

    def read_at(self, offset: int, length: int) -> bytes:
        if self._cancellation.is_cancelled():
            raise cancelled()
        if offset >= self._size or length == 0:
            return b""
        idx = bisect_right(self._starts, offset) - 1
        piece = self._pieces[idx]
        relative = offset - piece.start
        count = min(length, piece.length - relative)
        payload = piece.payload
        if isinstance(payload, _MetadataPiece):
            return payload.data[relative : relative + count]
        out = bytearray(count)
        done = 0
        while done < count:
            position = relative + done
            skip = position % 16
            take = min(count - done, 8192 - skip)
            encrypted = ((skip + take + 15) // 16) * 16
            block_base = (position // 16) * 16
            raw = wrapper.read_chunked(
                self._source,
                payload.source_offset + block_base,
                encrypted + 16,
                self._limits,
                self._cancellation,
            )
            plain = crypto.decrypt_aes128_cbc(payload.key, raw[:16], raw[16:])
            out[done : done + take] = plain[skip : skip + take]
            done += take
        return bytes(out)


def convert_ttkn(
    source: RangedSource,
    sink: ByteSink,
    range: PdfRange,
    response: TtknResponse,
    limits: Limits,
    cancellation: Cancellation,
) -> PdfCopySummary:
    """Decrypt and validate a measured TTKN encrypted PDF (`source.rs:484-508`)."""
    from ...append import PdfCopySummary, copy_pdf_range

    counter = ByteCounter(0)
    counted = CountingSource(source, counter)
    try:
        view = _PlaintextView.open(counted, range, response, limits, cancellation)
        try:
            summary = copy_pdf_range(
                view,
                sink,
                PdfRange(offset=0, length=view.size()),
                limits=limits,
                cancellation=cancellation,
            )
        finally:
            view.close()
    except Caj2pdfError as exc:
        raise exc.in_pdf(None) from exc.__cause__
    return PdfCopySummary(
        input_bytes_read=counter.value,
        output_bytes_written=summary.output_bytes_written,
        pages_converted=summary.pages_converted,
        bookmarks_written=summary.bookmarks_written,
    )


__all__ = ["check_filters", "convert_ttkn", "rewrite_strings"]
