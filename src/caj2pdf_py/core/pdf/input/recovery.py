"""Damaged-input recovery and blank-page substitution for CAJ fragment scans.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/pdf/input/recovery.rs`
(MIT licence).
"""

from __future__ import annotations

import math
from bisect import bisect_right
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ...error import (
    U32_MAX,
    U64_MAX,
    Caj2pdfError,
    ErrorKind,
    PdfContext,
    from_os_error,
    invalid,
    malformed,
)
from ...error import cancelled as _cancelled
from ...iosrc import Cancellation, RangedSource, read_exact_at
from ...limits import Limits
from ..fragment import FragmentObject, append_replacement
from ..types import OmittedPage, PdfRange, PdfRef, ambiguous_repair, is_malformed_pdf, pdf_error
from . import empty_form, epilogue, orphan, stream_substitution
from .fragment_inspect import inspect_generated_object
from .fragment_scan import (
    Failure,
    FragmentCandidate,
    FragmentScan,
    Pass,
    ScannedObject,
    StreamFailure,
    StreamObjFailure,
    SyntaxFailure,
)
from .index import Reader
from .parser import (
    EndObjectTail,
    ParseError,
    StreamTail,
    exact_name,
    exact_reference,
    exact_unsigned,
    media_box,
    parse_object_head,
)

if TYPE_CHECKING:
    from ...caj.metadata import CajMetadata, CajPageRow

_MAX_REPLAY_DISTANCE = 1024 * 1024
_MAX_COPY_PREFIX = 64 * 1024
_MAX_STREAM_LENGTH_REPAIR = 64
_OVERREAD = "source reported more bytes than requested"

# Rust `u8::is_ascii_whitespace` (excludes VT 0x0B).
_ASCII_WS = frozenset((9, 10, 12, 13, 32))
_ASCII_WS_BYTES = b" \t\n\x0c\r"
_PDF_WS = frozenset((0, 9, 10, 12, 13, 32))

_INTERRUPTED_SYNTAX_REASONS = frozenset(
    (
        "expected PDF name",
        "invalid PDF value token",
        "PDF object lacks endobj or stream",
        "unexpected PDF keyword",
    )
)
_KNOWN_PREFIX_REASONS = _INTERRUPTED_SYNTAX_REASONS | frozenset(
    (
        "PDF number has no digits",
        "PDF keyword is truncated",
    )
)
_PAGE_GEOMETRY_KEYS = (
    b"MediaBox",
    b"CropBox",
    b"BleedBox",
    b"TrimBox",
    b"ArtBox",
    b"Rotate",
    b"UserUnit",
)


@dataclass(frozen=True, slots=True)
class FragmentPatch:
    """An equal-width correction to measured CAJ fragment metadata (`recovery.rs:1114-1118`)."""

    offset: int
    original: bytes
    replacement: bytes


@dataclass(frozen=True, slots=True)
class ResumeRecovery:
    resume: int


@dataclass(frozen=True, slots=True)
class DeferRecovery:
    resume: int
    prefix: FragmentObject
    counterpart: FragmentObject | None


@dataclass(frozen=True, slots=True)
class OrphanRecovery:
    resume: int
    prefix: FragmentObject


@dataclass(frozen=True, slots=True)
class RepairedRecovery:
    end: int
    patch: FragmentPatch


@dataclass(frozen=True, slots=True)
class EmbeddedRecovery:
    object: FragmentObject
    end: int


@dataclass(frozen=True, slots=True)
class DiscardedRecovery:
    resume: int | None


Recovery = (
    ResumeRecovery
    | DeferRecovery
    | OrphanRecovery
    | RepairedRecovery
    | EmbeddedRecovery
    | DiscardedRecovery
)


def _split_ascii_ws(data: bytes) -> list[bytes]:
    """Split on Rust ASCII whitespace (excluding 0x0B) and omit empty slices."""
    parts: list[bytes] = []
    pos = 0
    length = len(data)
    while pos < length:
        while pos < length and data[pos] in _ASCII_WS:
            pos += 1
        if pos >= length:
            break
        start = pos
        while pos < length and data[pos] not in _ASCII_WS:
            pos += 1
        parts.append(data[start:pos])
    return parts


def _is_rust_finite_f64(raw: bytes) -> bool:
    if not raw or raw[0] in _ASCII_WS or raw[-1] in _ASCII_WS or b"_" in raw:
        return False
    try:
        text = raw.decode("ascii")
        if text.strip() != text:
            return False
        value = float(text)
    except (UnicodeDecodeError, ValueError):
        return False
    return math.isfinite(value)


def try_recover(
    reader: Reader,
    scan_pass: Pass,
    start: int,
    failure: Failure,
) -> Recovery | None:
    """Recover from `failure` at `start`, or return `None` to keep its error (`L51-84`)."""
    caught: Caj2pdfError | None = None
    try:
        result: Recovery | None
        if isinstance(failure, SyntaxFailure):
            result = _syntax_recovery(reader, scan_pass, start, failure.error)
        elif isinstance(failure, StreamObjFailure):
            result = _stream_recovery(reader, scan_pass, start, failure.stream)
        else:
            result = None
        if result is not None:
            return result
    except Caj2pdfError as exc:
        caught = exc

    rows = scan_pass.rows
    if rows is None:
        if caught is not None:
            raise caught
        return None
    reported = caught if caught is not None else failure.error
    if (
        reported.kind is ErrorKind.MALFORMED
        and reported.offset is not None
        and isinstance(reported.context, PdfContext)
        and not reported.context.repair
    ):
        return _salvage(reader, scan_pass, rows, start, reported.context.object, reported.offset)
    if caught is not None:
        raise caught
    return None


def _syntax_recovery(
    reader: Reader,
    scan_pass: Pass,
    start: int,
    error: Caj2pdfError,
) -> Recovery | None:
    end = epilogue.end(reader, scan_pass, start)
    if end is not None:
        return ResumeRecovery(end)
    end = replay_end(reader, start, scan_pass.objects, scan_pass.lengths)
    if end is not None:
        return ResumeRecovery(end)
    expected = (
        (scan_pass.pending_lengths[-1].target, scan_pass.pending_lengths[-1].length)
        if scan_pass.pending_lengths
        else None
    )
    end = _orphan_length_end(reader, start, expected)
    if end is not None:
        return ResumeRecovery(end)
    end = _known_prefix_end(reader, start, error, scan_pass.objects)
    if end is not None:
        return ResumeRecovery(end)
    end = _adjacent_header_end(reader, start, error, scan_pass.objects)
    if end is not None:
        return ResumeRecovery(end)
    end = candidate_prefix_end(reader, start, scan_pass.candidates, None)
    if end is not None:
        return ResumeRecovery(end)
    orph = orphan.opener(reader, start, error)
    if orph is not None:
        return OrphanRecovery(resume=orph[0], prefix=orph[1])
    interrupted = interrupted_syntax_prefix(reader, start, error)
    if interrupted is None:
        return None
    resume, prefix = interrupted
    target = prefix.reference
    cand_count = sum(1 for c in scan_pass.candidates if c.object.reference == target)
    obj_count = sum(1 for o in scan_pass.objects if o.object.reference == target)
    if cand_count > 1 or obj_count > 1:
        return None
    return DeferRecovery(resume=resume, prefix=prefix, counterpart=None)


def _stream_recovery(
    reader: Reader,
    scan_pass: Pass,
    start: int,
    stream: StreamFailure,
) -> Recovery | None:
    embedded = empty_form.candidate(reader, start, stream)
    if embedded is not None:
        return EmbeddedRecovery(object=embedded[0], end=embedded[1])
    if stream.reference.generation == 0:
        original = _unique(scan_pass.objects, lambda r: r == stream.reference)
        if original is not None:
            copied = _copy_prefix(reader, start, original, stream.data_start)
            if copied is not None:
                return ResumeRecovery(copied[0])
    img = orphan.image_prefix(reader, scan_pass, start, stream)
    if img is not None:
        return OrphanRecovery(resume=img[0], prefix=img[1])
    meta = orphan.metadata_prefix(reader, scan_pass, start, stream)
    if meta is not None:
        return OrphanRecovery(resume=meta[0], prefix=meta[1])
    cand_end = candidate_prefix_end(reader, start, scan_pass.candidates, stream.data_start)
    if cand_end is not None:
        return ResumeRecovery(cand_end)
    dup_cands = 0
    for c in scan_pass.candidates:
        if c.object.reference == stream.reference:
            dup_cands += 1
            if dup_cands > 1:
                return None
    if stream.direct is None:
        r_end = replay_end(reader, start, scan_pass.objects, scan_pass.lengths)
        if r_end is not None:
            return ResumeRecovery(r_end)
        status, rec = _stream_replay(reader, start, stream)
        return rec if status == "found" else None
    patch_offset, original_digits = stream.direct
    status, rec = _stream_replay(reader, start, stream)
    if status == "found":
        return rec
    if status == "unproven":
        return None
    assert stream.length is not None
    length = stream.length
    data_at = start + stream.data_start
    corrected, end = _repair_stream_length(reader, data_at + length, data_at, stream.reference)
    replacement = str(corrected).encode("ascii")
    if scan_pass.retries:
        sub = stream_substitution.candidate(reader, start, stream, corrected, end)
        if sub is not None:
            scan_pass.push_substitution(sub, reader.limits)
    if len(original_digits) != len(replacement):
        raise reader.problem(
            data_at + length,
            stream.reference,
            ErrorKind.UNSUPPORTED_FORMAT,
            "stream Length repair changes PDF object width",
        )
    return RepairedRecovery(
        end=end,
        patch=FragmentPatch(
            offset=patch_offset,
            original=original_digits,
            replacement=replacement,
        ),
    )


def _stream_replay(
    reader: Reader,
    start: int,
    stream: StreamFailure,
) -> tuple[str, Recovery | None]:
    length = stream.length
    if length is None:
        return ("absent", None)
    header = stream.data_start
    first = start + 1 + header + length
    if first > U64_MAX:
        return ("absent", None)
    last = min(first + _MAX_REPLAY_DISTANCE + 2, U64_MAX)
    search_limit = min(last + 9, U64_MAX)
    original = reader.read_bytes(start, header)
    cur = first
    while True:
        marker = find_endstream(reader, cur, search_limit)
        if marker is None:
            return ("absent", None)
        cur = marker + 1
        for eol in (2, 1, 0):
            copy = marker - eol - length - header
            if copy > start and copy - start <= _MAX_REPLAY_DISTANCE:
                if reader.read_bytes(copy, header) == original:
                    rec = _deferred_replay(reader, start, copy, stream)
                    if rec is not None:
                        return ("found", rec)
                    return ("unproven", None)


def _deferred_replay(
    reader: Reader,
    start: int,
    copy: int,
    stream: StreamFailure,
) -> Recovery | None:
    assert stream.length is not None
    after = copy + stream.data_start + stream.length
    if after > U64_MAX:
        return None
    try:
        end = reader.check_stream_tail(after, stream.reference)
    except Caj2pdfError as exc:
        if is_malformed_pdf(exc):
            return None
        raise
    original = FragmentObject(
        reference=stream.reference,
        range=PdfRange(offset=reader.absolute(copy), length=end - copy),
    )
    copied = _copy_prefix(reader, start, original, stream.data_start)
    if copied is None:
        return None
    resume, prefix = copied
    return DeferRecovery(resume=resume, prefix=prefix, counterpart=original)


def find_endstream(reader: Reader, search_from: int, limit_pos: int) -> int | None:
    """Return the next `endstream` offset at or after `search_from` ending by `limit_pos`."""
    keyword = b"endstream"
    klen = 9
    bound = min(limit_pos, reader.range.length)
    at = search_from
    while at + klen <= bound:
        if reader.byte(at) is None:
            break
        first = at - reader._window_offset
        window = reader._window
        avail = len(window) - first
        if avail >= klen:
            idx = window.find(keyword, first)
            if idx >= 0:
                found = at + (idx - first)
                return found if found + klen <= bound else None
            at += avail - (klen - 1)
            continue
        matched = True
        for i, expected in enumerate(keyword):
            if reader.byte(at + i) != expected:
                matched = False
                break
        if matched:
            return at
        at += 1
    return None


def data_end_before(reader: Reader, marker: int) -> int:
    """Return the data end before `endstream` at `marker`, excluding one EOL (`L356-372`)."""
    if marker >= 2 and reader.byte(marker - 2) == 13 and reader.byte(marker - 1) == 10:
        return marker - 2
    if marker >= 1 and reader.byte(marker - 1) in (13, 10):
        return marker - 1
    return marker


def _repair_stream_length(
    reader: Reader,
    declared_after: int,
    data_at: int,
    reference: PdfRef,
) -> tuple[int, int]:
    last = min(
        min(declared_after + _MAX_STREAM_LENGTH_REPAIR, U64_MAX),
        max(0, reader.range.length - 9),
    )
    search_limit = min(last + 9, U64_MAX)
    found: tuple[int, int] | None = None
    cur = min(declared_after + 1, U64_MAX)
    while True:
        marker = find_endstream(reader, cur, search_limit)
        if marker is None:
            break
        cur = marker + 1
        after = data_end_before(reader, marker)
        if after <= declared_after or after < data_at:
            continue
        try:
            end = reader.check_stream_tail(after, reference)
        except Caj2pdfError as exc:
            if is_malformed_pdf(exc):
                continue
            raise
        if found is not None:
            raise ambiguous_repair(
                reader.problem(
                    marker,
                    reference,
                    ErrorKind.MALFORMED,
                    "multiple nearby stream terminators match an understated Length",
                )
            )
        found = (after - data_at, end)
    if found is None:
        raise reader.malformed(
            declared_after,
            reference,
            "stream Length has no unique bounded repair",
        )
    return found


def _salvage(
    reader: Reader,
    scan_pass: Pass,
    rows: Sequence[CajPageRow],
    start: int,
    obj_tuple: tuple[int, int] | None,
    offset: int,
) -> Recovery:
    reference = None if obj_tuple is None else PdfRef(obj_tuple[0], obj_tuple[1])
    scan_pass.push_damaged(reference, offset)
    end = damaged_stream_end(reader, start, scan_pass.lengths)
    if end is not None:
        return DiscardedRecovery(end)
    body_start = reader.range.offset
    nxt = next((r for r in rows if r.offset > body_start + start and r.length != 0), None)
    if nxt is None:
        return DiscardedRecovery(None)
    return DiscardedRecovery(damaged_page_anchor(reader, nxt))


def damaged_stream_end(
    reader: Reader,
    start: int,
    lengths: dict[PdfRef, int],
) -> int | None:
    """Return the framed end of a damaged stream if its Length still anchors it (`L446-486`)."""
    try:
        head = reader.load_head(start, None)
        if not isinstance(head.tail, StreamTail) or head.dictionary is None:
            return None
        val = head.dictionary.value(b"Length")
        if val is None:
            return None
        length = exact_unsigned(val)
        if length is None:
            target = exact_reference(val)
            if target is not None:
                length = lengths.get(target)
        if length is None:
            return None
        end = start + head.tail.data_start + length
        if end > U64_MAX:
            return None
        try:
            return reader.check_stream_tail(end, head.reference)
        except Caj2pdfError as exc:
            if is_malformed_pdf(exc):
                _, rep_end = _repair_stream_length(
                    reader, end, start + head.tail.data_start, head.reference
                )
                return rep_end
            raise
    except Caj2pdfError as exc:
        if is_malformed_pdf(exc):
            return None
        raise


def damaged_page_anchor(reader: Reader, row: CajPageRow) -> int:
    """Locate the unique Page dictionary header within 64 bytes of a table row (`L492-534`)."""
    relative = row.offset - reader.range.offset
    header = f"{row.page_object_id} 0 obj".encode("ascii")
    raw = reader.read_bytes(relative, min(row.length, 64 + len(header)))
    found: int | None = None
    expected = PdfRef(row.page_object_id, 0)
    search_from = 0
    while True:
        index = raw.find(header, search_from)
        if index < 0 or index > 64:
            break
        search_from = index + 1
        if index != 0 and raw[index - 1] not in _PDF_WS:
            continue
        try:
            head = reader.load_head(relative + index, expected)
        except Caj2pdfError as exc:
            if is_malformed_pdf(exc):
                continue
            raise
        type_raw = None if head.dictionary is None else head.dictionary.value(b"Type")
        if (
            isinstance(head.tail, EndObjectTail)
            and type_raw is not None
            and exact_name(type_raw) == b"Page"
        ):
            if found is not None:
                raise reader.malformed(relative, expected, "ambiguous damaged page boundary")
            found = relative + index
    if found is None:
        raise reader.malformed(relative, None, "damaged page boundary is unavailable")
    return found


def interrupted_syntax_prefix(
    reader: Reader,
    start: int,
    error: Caj2pdfError,
) -> tuple[int, FragmentObject] | None:
    """Defer a short syntax interruption until the full scan proves its counterpart (`L538-668`)."""
    if (
        error.offset is None
        or not isinstance(error.context, PdfContext)
        or error.reason not in _INTERRUPTED_SYNTAX_REASONS
    ):
        return None
    reason = error.reason
    header_error = reason == "unexpected PDF keyword"
    end = max(0, error.offset - reader.range.offset)
    if end <= start or end - start > 256 or (header_error and end - start > 64):
        return None

    if header_error and reader.byte(end) == 111:  # b'o'
        end += 1
        if reader.byte(end) == 98:  # b'b'
            end += 1
        end_opt = _skip_bounded_space(reader, start, end, 64)
        if end_opt is None:
            return None
        end = end_opt

    if reason == "PDF object lacks endobj or stream":
        first_ch = reader.byte(end)
        keyword = b"stream" if first_ch == 115 else (b"endobj" if first_ch == 101 else b"")
        if keyword:
            begin = end
            for expected in keyword:
                if reader.byte(end) != expected:
                    break
                end += 1
            after_kw = reader.byte(end)
            if end - begin == len(keyword) or after_kw is None or after_kw not in _ASCII_WS:
                return None
            end_opt = _skip_bounded_space(reader, start, end, 256)
            if end_opt is None:
                return None
            end = end_opt

    if reason == "expected PDF name" and reader.byte(end) == 48:  # b'0'
        end += 1
        after_zero = reader.byte(end)
        if after_zero is None or after_zero not in _ASCII_WS:
            return None
        end_opt = _skip_bounded_space(reader, start, end, 256)
        if end_opt is None:
            return None
        end = end_opt

    if reader.byte(end) == 62:  # b'>'
        end += 1
        end_opt = _skip_bounded_space(reader, start, end, 256)
        if end_opt is None:
            return None
        end = end_opt

    raw = reader.read_bytes(start, end - start)
    rp = _replay_prefix(raw)
    if rp is None:
        return None
    reference, _ = rp
    boundary = len(raw)
    for _ in range(3):
        if boundary == 0:
            break
        prefix = raw[:boundary].rstrip(_ASCII_WS_BYTES)
        loaded = False
        try:
            reader.load_head(start + boundary, None)
            loaded = True
        except Caj2pdfError as exc:
            if not is_malformed_pdf(exc):
                raise
        if loaded:
            if header_error:
                fields = _split_ascii_ws(prefix)
                if not fields or len(fields) > 3:
                    return None
                num = exact_unsigned(fields[0])
                gen = fields[1] if len(fields) >= 2 else None
                kw = fields[2] if len(fields) >= 3 else None
                if (
                    num != reference.number
                    or gen not in (None, b"0")
                    or kw not in (None, b"o", b"ob")
                    or (kw is not None and gen != b"0")
                ):
                    return None
            return (
                start + boundary,
                FragmentObject(
                    reference=reference,
                    range=PdfRange(offset=reader.range.offset + start, length=len(prefix)),
                ),
            )
        prev_ws = 0
        for idx in range(len(prefix) - 1, -1, -1):
            if prefix[idx] in _ASCII_WS:
                prev_ws = idx + 1
                break
        boundary = prev_ws
    return None


def _skip_bounded_space(reader: Reader, start: int, end: int, budget: int) -> int | None:
    while end - start <= budget:
        ch = reader.byte(end)
        if ch is None or ch not in _ASCII_WS:
            break
        end += 1
    return end if end - start <= budget else None


def candidate_prefix_end(
    reader: Reader,
    start: int,
    candidates: Sequence[FragmentCandidate],
    data_start: int | None,
) -> int | None:
    """Compare an interrupted object with a uniquely indexed later copy (`L691-725`)."""
    if not candidates:
        return None
    raw = reader.read_bytes(start, min(64, reader.range.length - start))
    rp = _replay_prefix(raw)
    if rp is None:
        return None
    reference, header_end = rp
    matched_cand: FragmentCandidate | None = None
    for cand in candidates:
        if cand.object.reference == reference:
            if matched_cand is not None:
                return None
            matched_cand = cand
    if matched_cand is None or matched_cand.object.range.offset <= reader.absolute(start):
        return None
    min_shared = header_end if data_start is None else data_start
    copied = _copy_prefix(reader, start, matched_cand.object, min_shared)
    if copied is not None:
        matched_cand.used = True
        return copied[0]
    return None


def shared_prefix(reader: Reader, left_at: int, right_at: int, bound: int) -> int:
    """Return the exact shared byte prefix length up to `bound` (`L727-767`)."""
    matched = 0
    while matched < bound:
        count = min(bound - matched, 256, reader.limits.io_chunk_bytes)
        reader.limits.check_allocation(count * 2)
        left = reader.read_bytes(left_at + matched, count)
        try:
            right = read_exact_at(
                reader.source,
                reader.absolute(right_at + matched),
                count,
                reader.limits,
                reader.cancellation,
            )
        except Caj2pdfError as exc:
            raise reader.locate_limit(right_at + matched, None, exc) from None
        if left == right:
            matched += count
            continue
        for i in range(count):
            if left[i] != right[i]:
                return matched + i
    return matched


def _copy_prefix(
    reader: Reader,
    start: int,
    original: FragmentObject,
    minimum_shared: int,
) -> tuple[int, FragmentObject] | None:
    if original.range.offset < reader.range.offset:
        return None
    at = original.range.offset - reader.range.offset
    src_size = reader.source.size()
    if (
        at == start
        or original.range.offset > src_size
        or original.range.length > src_size - original.range.offset
        or (at < start and original.range.length > start - at)
    ):
        return None
    bound = min(_MAX_COPY_PREFIX + 1, reader.range.length - start, original.range.length)
    shared = shared_prefix(reader, start, at, bound)
    if shared <= minimum_shared or shared == bound or shared > _MAX_COPY_PREFIX:
        return None
    boundary = start + shared
    nxt = boundary
    while True:
        ch = reader.byte(nxt)
        if ch is None or ch not in _ASCII_WS:
            break
        nxt += 1
        if nxt - boundary > 64:
            return None
    first_next = reader.byte(nxt)
    if first_next is None or not (48 <= first_next <= 57):
        return None
    whitespace = reader.read_bytes(boundary, nxt - boundary)
    try:
        reader.load_head(nxt, None)
    except Caj2pdfError as exc:
        if is_malformed_pdf(exc):
            return None
        raise
    if (
        shared_prefix(reader, start, at, shared + 1) != shared
        or reader.read_bytes(boundary, len(whitespace)) != whitespace
    ):
        raise reader.malformed(
            start, original.reference, "interrupted copy changed while reading"
        )
    return (
        nxt,
        FragmentObject(
            reference=original.reference,
            range=PdfRange(offset=reader.absolute(start), length=shared),
        ),
    )


def _unique(
    objects: Sequence[ScannedObject],
    predicate: Callable[[PdfRef], bool],
) -> FragmentObject | None:
    first: FragmentObject | None = None
    for item in objects:
        if predicate(item.object.reference):
            if first is not None:
                return None
            first = item.object
    return first


def _adjacent_header_end(
    reader: Reader,
    start: int,
    error: Caj2pdfError,
    objects: Sequence[ScannedObject],
) -> int | None:
    if (
        error.offset is None
        or not isinstance(error.context, PdfContext)
        or error.reason != "unexpected PDF keyword"
    ):
        return None
    end = error.offset - reader.range.offset
    if end <= start or end - start > 64:
        return None
    raw = reader.read_bytes(start, end - start)
    prefix = raw.rstrip(_ASCII_WS_BYTES)
    fields = _split_ascii_ws(prefix)
    if len(fields) != 2 or fields[1] != b"0":
        return None
    number = exact_unsigned(fields[0])
    try:
        head = reader.load_head(end, None)
    except Caj2pdfError as exc:
        if is_malformed_pdf(exc):
            return None
        raise
    if (
        number == head.reference.number
        and head.reference.generation == 0
        and head.bytes.startswith(prefix)
    ):
        return end
    original = _unique(objects, lambda r: number == r.number and r.generation == 0)
    if original is None:
        return None
    orig_prefix = reader.read_bytes(original.range.offset - reader.range.offset, len(prefix))
    return end if orig_prefix == prefix else None


def _known_prefix_end(
    reader: Reader,
    start: int,
    error: Caj2pdfError,
    objects: Sequence[ScannedObject],
) -> int | None:
    if (
        error.offset is None
        or not isinstance(error.context, PdfContext)
        or error.reason not in _KNOWN_PREFIX_REASONS
    ):
        return None
    end = error.offset - reader.range.offset
    if end <= start or end - start > 256:
        return None
    amount = min(256, reader.range.length - start)
    raw = reader.read_bytes(start, amount)
    rp = _replay_prefix(raw)
    if rp is None:
        return None
    reference, _ = rp
    original = _unique(objects, lambda item: item == reference)
    if original is None:
        return None
    original_start = original.range.offset - reader.range.offset
    original_head = reader.load_head(original_start, reference)
    integer: int | None = None
    if original_head.scalar is not None:
        s0, s1 = original_head.scalar
        integer = exact_unsigned(original_head.bytes[s0:s1])
    if original_head.dictionary is None and integer is None:
        return None
    orig_bytes = original_head.bytes
    lim = min(len(raw), len(orig_bytes))
    shared = 0
    while shared < lim and raw[shared] == orig_bytes[shared]:
        shared += 1
    boundary = shared
    while boundary < len(raw) and raw[boundary] in _ASCII_WS:
        boundary += 1
    if (
        start + boundary == reader.range.length
        and reader.absolute(reader.range.length) == reader.source.size()
        and isinstance(original_head.tail, EndObjectTail)
    ):
        prefix = raw.rstrip(_ASCII_WS_BYTES)
        fields = _split_ascii_ws(prefix)
        if (
            len(fields) == 2
            and fields[0]
            and all(48 <= b <= 57 for b in fields[0])
            and fields[1] == b"0"
            and orig_bytes.startswith(prefix)
        ):
            return reader.range.length
    if (
        shared >= original.range.length
        or (isinstance(original_head.tail, StreamTail) and shared >= original_head.tail.data_start)
        or boundary >= len(raw)
        or not (48 <= raw[boundary] <= 57)
    ):
        return None
    return start + boundary


def _orphan_length_end(
    reader: Reader,
    start: int,
    expected: tuple[PdfRef, int] | None,
) -> int | None:
    if expected is None:
        return None
    reference, length = expected
    amount = min(256, reader.range.length - start)
    raw = reader.read_bytes(start, amount)
    for split in range(1, len(raw)):
        if raw[split - 1] not in _ASCII_WS or not (48 <= raw[split] <= 57):
            continue
        prefix = raw[:split].rstrip(_ASCII_WS_BYTES)
        first_ws = 0
        while first_ws < len(prefix) and prefix[first_ws] not in _ASCII_WS:
            first_ws += 1
        if exact_unsigned(prefix[:first_ws]) != reference.number or not raw.startswith(
            prefix, split
        ):
            continue
        try:
            head = parse_object_head(raw[split:])
        except ParseError:
            continue
        if (
            head.reference == reference
            and isinstance(head.tail, EndObjectTail)
            and head.scalar is not None
            and exact_unsigned(head.bytes[head.scalar[0] : head.scalar[1]]) == length
        ):
            return start + split
    return None


def replay_end(
    reader: Reader,
    start: int,
    objects: Sequence[ScannedObject],
    lengths: dict[PdfRef, int],
) -> int | None:
    """Recognize a partial known object followed by an exact earlier integer copy (`L1039`)."""
    amount = min(256, reader.range.length - start)
    raw = reader.read_bytes(start, amount)
    rp = _replay_prefix(raw)
    if rp is None:
        return None
    reference, header_end = rp
    original = _unique(objects, lambda item: item == reference)
    if original is None:
        return None
    original_bytes = reader.read_bytes(
        original.range.offset - reader.range.offset,
        min(original.range.length, amount),
    )
    result: int | None = None
    for split in range(header_end + 1, len(raw)):
        if raw[split - 1] not in _ASCII_WS or not (48 <= raw[split] <= 57):
            continue
        prefix = raw[:split].rstrip(_ASCII_WS_BYTES)
        if len(prefix) >= original.range.length or not original_bytes.startswith(prefix):
            continue
        try:
            head = parse_object_head(raw[split:])
        except ParseError:
            continue
        if not isinstance(head.tail, EndObjectTail) or head.scalar is None:
            continue
        end = head.tail.end
        value = exact_unsigned(head.bytes[head.scalar[0] : head.scalar[1]])
        if value is None or lengths.get(head.reference) != value:
            continue
        scalar = _unique(objects, lambda item, target=head.reference: item == target)  # type: ignore[misc]
        if scalar is None or scalar.range.length != end:
            continue
        scalar_bytes = reader.read_bytes(scalar.range.offset - reader.range.offset, end)
        if raw[split : split + end] != scalar_bytes:
            continue
        if result is not None:
            return None
        result = start + split + end
    return result


def _replay_prefix(data: bytes) -> tuple[PdfRef, int] | None:
    end = -1
    for i, b in enumerate(data):
        if b in _ASCII_WS:
            end = i
            break
    if end < 0:
        return None
    number = exact_unsigned(data[:end])
    if number is None or number > U32_MAX:
        return None
    return (PdfRef(number, 0), end)


class PatchedSource:
    """Apply verified same-width fragment metadata repairs over ranged reads (`L1124-1176`)."""

    def __init__(self, source: RangedSource, patches: Sequence[FragmentPatch]) -> None:
        self._source = source
        self._patches = patches
        self._patch_ends = [min(p.offset + len(p.replacement), U64_MAX) for p in patches]

    def size(self) -> int:
        return self._source.size()

    def read_at(self, offset: int, length: int) -> bytes:
        try:
            data = self._source.read_at(offset, length)
        except OSError as exc:
            err = from_os_error(exc)
            raise err from err.__cause__
        count = len(data)
        if count > length:
            raise invalid(_OVERREAD)
        if not self._patches or count == 0:
            return data
        end = min(offset + count, U64_MAX)
        first_patch = bisect_right(self._patch_ends, offset)
        if first_patch >= len(self._patches) or self._patches[first_patch].offset >= end:
            return data
        buf = bytearray(data)
        for idx in range(first_patch, len(self._patches)):
            patch = self._patches[idx]
            if patch.offset >= end:
                break
            patch_end = self._patch_ends[idx]
            first = max(offset, patch.offset)
            last = min(end, patch_end)
            if first < last:
                src_start = first - patch.offset
                dst_start = first - offset
                seg_len = last - first
                if buf[dst_start : dst_start + seg_len] != patch.original[
                    src_start : src_start + seg_len
                ]:
                    raise pdf_error(
                        ErrorKind.MALFORMED,
                        first,
                        None,
                        "source changed after fragment patch validation",
                    )
                buf[dst_start : dst_start + seg_len] = patch.replacement[
                    src_start : src_start + seg_len
                ]
        return bytes(buf)


def blank_fragment_page(
    source: RangedSource,
    obj: FragmentObject,
    limits: Limits,
    cancellation: Cancellation,
) -> bytes:
    """Preserve page geometry & parentage while stripping rendering deps (`L1180-1246`)."""
    reader = Reader(source, obj.range, limits, cancellation)
    head = reader.load_head(0, obj.reference)

    def _fail() -> Caj2pdfError:
        return reader.malformed(0, obj.reference, "damaged page geometry is unavailable")

    d = head.dictionary
    if d is None:
        raise _fail()
    type_raw = d.value(b"Type")
    if type_raw is None or exact_name(type_raw) != b"Page":
        raise _fail()
    parent_raw = d.value(b"Parent")
    parent = exact_reference(parent_raw) if parent_raw is not None else None
    if parent is None:
        raise _fail()
    body = bytearray(
        f"{obj.reference.number} 0 obj\n"
        f"<< /Type /Page /Parent {parent.number} {parent.generation} R /Resources << >>".encode(
            "ascii"
        )
    )
    for key in _PAGE_GEOMETRY_KEYS:
        val = d.value(key)
        if val is None:
            continue
        valid = media_box(val) is not None if key.endswith(b"Box") else _is_rust_finite_f64(val)
        if not valid:
            raise _fail()
        needed = len(body) + len(key) + len(val) + 32
        limits.check_allocation(needed)
        body.extend(b" /")
        body.extend(key)
        body.append(32)
        body.extend(val)
    body.extend(b" >>\nendobj\n")
    return bytes(body)


def substitute_damaged_pages(
    source: RangedSource,
    metadata: CajMetadata,
    scan: FragmentScan,
    limits: Limits,
    cancellation: Cancellation,
) -> tuple[bytes, list[OmittedPage]]:
    """Blank every page whose objects or transitive deps failed (`L1252-1385`)."""
    pages = {PdfRef(row.page_object_id, 0) for row in metadata.page_rows}
    present = {item.object.reference for item in scan.objects}
    failed: dict[PdfRef, int] = {}
    dependents: dict[PdfRef, list[PdfRef]] = {}
    for item in scan.objects:
        if cancellation.is_cancelled():
            raise _cancelled()
        obj = item.object
        if item.inspection_error is not None:
            err = item.inspection_error
            if (
                err.kind is ErrorKind.MALFORMED
                and err.offset is not None
                and isinstance(err.context, PdfContext)
                and not err.context.repair
            ):
                failed[obj.reference] = err.offset
                continue
            raise err
        insp = item.inspection
        assert insp is not None
        parent = insp.page_parent()
        for dep in insp.references:
            if dep == parent or dep in pages:
                continue
            if dep not in present:
                failed[obj.reference] = obj.range.offset
            dependents.setdefault(dep, []).append(obj.reference)

    for ref, offset in scan.damaged:
        if ref is not None and ref not in present:
            failed[ref] = offset
        owner_row = next(
            (r for r in reversed(metadata.page_rows) if r.offset <= offset and r.length != 0),
            None,
        )
        if owner_row is not None:
            failed[PdfRef(owner_row.page_object_id, 0)] = offset

    queue: deque[tuple[PdfRef, int]] = deque(sorted(failed.items()))
    while queue:
        if cancellation.is_cancelled():
            raise _cancelled()
        ref, offset = queue.popleft()
        if ref in pages:
            continue
        owners = dependents.get(ref)
        if owners is not None:
            for owner in owners:
                if owner not in failed:
                    failed[owner] = offset
                    queue.append((owner, offset))

    base = source.size()
    suffix = bytearray()
    omitted: list[OmittedPage] = []
    patched = PatchedSource(source, scan.patches)
    for index, row in enumerate(metadata.page_rows):
        ref = PdfRef(row.page_object_id, 0)
        scanned = next((s for s in scan.objects if s.object.reference == ref), None)
        if scanned is None:
            raise malformed(row.offset, "damaged page has no validated geometry").in_caj(
                index + 1
            )
        err_offset = failed.get(ref)
        if err_offset is None:
            continue
        replacement = blank_fragment_page(patched, scanned.object, limits, cancellation)
        new_range = append_replacement(suffix, base, replacement)
        scanned.object = FragmentObject(reference=scanned.object.reference, range=new_range)
        try:
            scanned.inspection = inspect_generated_object(replacement, limits)
            scanned.inspection_error = None
        except Caj2pdfError as exc:
            scanned.inspection = None
            scanned.inspection_error = exc
        omitted.append(OmittedPage(page_index=index, offset=err_offset))

    scan.objects = [
        s
        for s in scan.objects
        if s.object.reference in pages or s.object.reference not in failed
    ]
    return (bytes(suffix), omitted)


__all__ = [
    "DeferRecovery",
    "DiscardedRecovery",
    "EmbeddedRecovery",
    "FragmentPatch",
    "OrphanRecovery",
    "PatchedSource",
    "Recovery",
    "RepairedRecovery",
    "ResumeRecovery",
    "blank_fragment_page",
    "candidate_prefix_end",
    "damaged_page_anchor",
    "damaged_stream_end",
    "data_end_before",
    "find_endstream",
    "interrupted_syntax_prefix",
    "replay_end",
    "shared_prefix",
    "substitute_damaged_pages",
    "try_recover",
]
