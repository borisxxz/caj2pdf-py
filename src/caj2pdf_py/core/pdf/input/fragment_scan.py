"""Bounded object scanning for headerless CAJ PDF fragments.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/pdf/input/fragment_scan.rs`
(MIT licence).

Each pass parses and inspects indirect objects in order.  A stream ends at its
declared `/Length` when `endstream` follows it.  Otherwise, and for an
indirect length that is not yet known, the scanner searches forward for
`endstream` and keeps the first candidate that the later-resolved `/Length`
confirms.  Damaged-input rules live in `recovery`.
"""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import Enum, auto
from typing import TYPE_CHECKING, TypeVar

from ...error import (
    U64_MAX,
    Caj2pdfError,
    ErrorKind,
    LimitExceededError,
    invalid,
    limit,
    malformed,
)
from ...error import cancelled as _cancelled
from ...iosrc import Cancellation, RangedSource
from ...limits import Limits
from ..fragment import FragmentObject
from ..types import MAX_PDF_OBJECTS, PdfRange, PdfRef, ambiguous_repair, is_malformed_pdf
from . import catalog_recovery, orphan, pattern_matrix, source_path, stream_substitution
from .fragment_inspect import FragmentInspection, inspect_head
from .index import Reader
from .parser import EndObjectTail, exact_name, exact_reference, exact_unsigned

if TYPE_CHECKING:
    from ...caj.metadata import CajPageRow
    from .recovery import FragmentPatch
    from .source_path import SourcePathRepair
    from .stream_substitution import Candidate as StreamSubstitution

_MAX_FRAGMENT_TAIL_EXTENSION = 64 * 1024
_MAX_EXTENT_RETRIES = 16
_MAX_SOURCE_PATH_REPAIRS = 64

# 64-bit Rust `size_of` values used in allocation limit accounting.
_FRAGMENT_PATCH_BYTES = 56  # u64 + 2 * Vec<u8>
_EXTENT_HINT_BYTES = 24  # (u64, Extent)
_PREFIX_PAIR_BYTES = 56  # (FragmentObject, Option<FragmentObject>)
_FRAGMENT_OBJECT_BYTES = 24
_RESOLVED_LENGTH_BYTES = 16  # (u64, u64)

_T = TypeVar("_T")


@dataclass(slots=True)
class ScannedObject:
    """One indexed object and its single structural inspection (`fragment_scan.rs:34-37`)."""

    object: FragmentObject
    inspection: FragmentInspection | None
    inspection_error: Caj2pdfError | None

    def unwrap_inspection(self) -> FragmentInspection:
        if self.inspection_error is not None:
            raise self.inspection_error
        assert self.inspection is not None
        return self.inspection


@dataclass(slots=True)
class FragmentScan:
    """Validated object boundaries within a headerless PDF fragment (`L41-48`)."""

    objects: list[ScannedObject]
    page_labels: PdfRef | None
    patches: list[FragmentPatch]
    source_paths: list[SourcePathRepair]
    substitutions: list[StreamSubstitution]
    damaged: list[tuple[PdfRef | None, int]]


@dataclass(slots=True)
class FragmentCandidate:
    """Independently framed object; `used` requires confirmation by the full scan (`L52-55`)."""

    object: FragmentObject
    used: bool = False


class _ScanMode(Enum):
    COMPLETE = auto()
    CANDIDATES = auto()
    DAMAGED = auto()


@dataclass(slots=True)
class StreamFailure:
    """A parsed stream whose `/Length` does not reach `endstream` (`L143-153`)."""

    reference: PdfRef
    data_start: int
    length: int | None
    direct: tuple[int, bytes] | None
    inspection: FragmentInspection | None
    inspection_error: Caj2pdfError | None
    simple_flate: bool


@dataclass(slots=True)
class SyntaxFailure:
    error: Caj2pdfError


@dataclass(slots=True)
class StreamObjFailure:
    error: Caj2pdfError
    stream: StreamFailure


@dataclass(slots=True)
class OtherFailure:
    error: Caj2pdfError


Failure = SyntaxFailure | StreamObjFailure | OtherFailure


@dataclass(frozen=True, slots=True)
class PendingLength:
    """An indirect stream `/Length`, checked against its integer object (`L158-166`)."""

    target: PdfRef
    length: int
    start: int
    data_at: int
    end: int
    marker: int | None


@dataclass(frozen=True, slots=True)
class _ExtentLength:
    length: int


@dataclass(frozen=True, slots=True)
class _ExtentAfter:
    offset: int


_Extent = _ExtentLength | _ExtentAfter


@dataclass(slots=True)
class Pass:
    """The indexes of one forward pass (`L178-199`)."""

    candidates: list[FragmentCandidate]
    rows: Sequence[CajPageRow] | None
    retries: bool
    objects: list[ScannedObject] = field(default_factory=list)
    lengths: dict[PdfRef, int] = field(default_factory=dict)
    conflicting_lengths: bool = False
    pending_lengths: list[PendingLength] = field(default_factory=list)
    pending_prefixes: list[tuple[FragmentObject, FragmentObject | None]] = field(
        default_factory=list
    )
    pending_orphans: list[FragmentObject] = field(default_factory=list)
    patches: list[FragmentPatch] = field(default_factory=list)
    source_paths: list[SourcePathRepair] = field(default_factory=list)
    substitutions: list[StreamSubstitution] = field(default_factory=list)
    damaged: list[tuple[PdfRef | None, int]] = field(default_factory=list)
    source_path_bytes: int = 0
    patch_bytes: int = 0
    substitution_bytes: int = 0

    def push_substitution(self, item: StreamSubstitution, limits: Limits) -> None:
        count = len(self.substitutions) + 1
        if count > stream_substitution.MAX_CANDIDATES:
            raise limit(
                "CAJ stream substitution candidates",
                stream_substitution.MAX_CANDIDATES,
                count,
            )
        retained = self.substitution_bytes + item.retained_bytes()
        if retained > U64_MAX:
            raise invalid("CAJ substitution budget overflows")
        limits.check_allocation(retained)
        _push_counted(self.substitutions, item, "CAJ stream substitution candidates")
        self.substitution_bytes = retained

    def push_patch(self, patch: FragmentPatch, limits: Limits) -> None:
        retained = (
            self.patch_bytes
            + _FRAGMENT_PATCH_BYTES
            + len(patch.original)
            + len(patch.replacement)
        )
        if retained > U64_MAX:
            raise invalid("fragment patch budget overflows")
        limits.check_allocation(retained)
        _push_counted(self.patches, patch, "CAJ fragment patches")
        self.patch_bytes = retained

    def push_damaged(self, reference: PdfRef | None, offset: int) -> None:
        _push_counted(self.damaged, (reference, offset), "damaged PDF objects")

    def length_of(self, target: PdfRef) -> int | None:
        return self.lengths.get(target)


@dataclass(slots=True)
class _Framed:
    object: ScannedObject
    end: int
    integer: int | None
    pending: PendingLength | None


@dataclass(slots=True)
class _RetryOne:
    start: int
    extent: _Extent
    error: Caj2pdfError


@dataclass(slots=True)
class _RetryLengths:
    resolved: list[tuple[int, int]]
    error: Caj2pdfError


_Retry = _RetryOne | _RetryLengths


@dataclass(slots=True)
class _OutcomeDone:
    end: int
    final_repaired: bool


def collect_fragment_candidates(
    source: RangedSource,
    start: int,
    end: int,
    limits: Limits,
    cancellation: Cancellation,
    candidates: list[FragmentCandidate],
) -> list[FragmentObject]:
    """Collect locally framed candidates from an anchored row (`L61-82`)."""
    scan = _scan_fragment(
        source, start, end, limits, cancellation, _ScanMode.CANDIDATES, candidates, None
    )
    if not scan.patches and not scan.source_paths:
        return [item.object for item in scan.objects]
    return []


def scan_fragment_with_candidates(
    source: RangedSource,
    body_start: int,
    minimum_end: int,
    limits: Limits,
    cancellation: Cancellation,
    candidates: list[FragmentCandidate],
) -> FragmentScan:
    """Scan a whole fragment using `candidates` from later page-table rows (`L86-96`)."""
    return _scan_fragment(
        source,
        body_start,
        minimum_end,
        limits,
        cancellation,
        _ScanMode.COMPLETE,
        candidates,
        None,
    )


def scan_damaged_fragment(
    source: RangedSource,
    rows: Sequence[CajPageRow],
    end: int,
    limits: Limits,
    cancellation: Cancellation,
    candidates: list[FragmentCandidate],
) -> FragmentScan:
    """Resume only at container page anchors after malformed object syntax (`L100-110`)."""
    return _scan_fragment(
        source,
        rows[0].offset,
        end,
        limits,
        cancellation,
        _ScanMode.DAMAGED,
        candidates,
        rows,
    )


def _scan_fragment(
    source: RangedSource,
    body_start: int,
    minimum_end: int,
    limits: Limits,
    cancellation: Cancellation,
    mode: _ScanMode,
    candidates: list[FragmentCandidate],
    rows: Sequence[CajPageRow] | None,
) -> FragmentScan:
    limits.validate()
    source_size = source.size()
    if body_start >= minimum_end or minimum_end > source_size:
        raise malformed(body_start, "CAJ PDF fragment body range is invalid").in_caj(None)
    minimum_relative = minimum_end - body_start
    try:
        limits.check_input_size(minimum_relative)
    except Caj2pdfError as exc:
        raise exc.with_offset(body_start).in_caj(None) from None
    scan_end = min(minimum_end + _MAX_FRAGMENT_TAIL_EXTENSION, source_size)
    pdf_span = PdfRange(offset=body_start, length=scan_end - body_start)
    reader = Reader(source, pdf_span, limits, cancellation)
    verify = mode is not _ScanMode.CANDIDATES
    hints: list[tuple[int, _Extent]] = []
    hint_keys: list[int] = []
    first_error: Caj2pdfError | None = None
    for _ in range(_MAX_EXTENT_RETRIES + 1):
        if verify:
            for cand in candidates:
                cand.used = False
        scan_pass = Pass(
            candidates=candidates,
            rows=rows,
            retries=verify and rows is None,
        )
        outcome = _run_pass(reader, scan_pass, minimum_relative, hints, hint_keys)
        retry_val: _Retry
        if isinstance(outcome, _OutcomeDone):
            finished = _finish(
                reader, scan_pass, outcome.end, outcome.final_repaired, verify
            )
            if isinstance(finished, FragmentScan):
                return finished
            retry_val = finished
        else:
            retry_val = outcome
        if isinstance(retry_val, _RetryOne):
            if first_error is None:
                first_error = retry_val.error
            _insert_hint(hints, hint_keys, retry_val.start, retry_val.extent, limits)
        else:
            if first_error is None:
                first_error = retry_val.error
            for h_start, h_len in retry_val.resolved:
                if cancellation.is_cancelled():
                    raise _cancelled()
                _insert_hint(hints, hint_keys, h_start, _ExtentLength(h_len), limits)
    assert first_error is not None
    raise first_error


def _insert_hint(
    hints: list[tuple[int, _Extent]],
    hint_keys: list[int],
    start: int,
    extent: _Extent,
    limits: Limits,
) -> None:
    idx = bisect_left(hint_keys, start)
    if idx < len(hint_keys) and hint_keys[idx] == start:
        hints[idx] = (start, extent)
        return
    count = len(hints) + 1
    if count > MAX_PDF_OBJECTS:
        raise limit("fragment extent hints", MAX_PDF_OBJECTS, count)
    needed = count * _EXTENT_HINT_BYTES
    limits.check_allocation(needed)
    hints.insert(idx, (start, extent))
    hint_keys.insert(idx, start)


def _run_pass(
    reader: Reader,
    scan_pass: Pass,
    minimum_relative: int,
    hints: list[tuple[int, _Extent]],
    hint_keys: list[int],
) -> _OutcomeDone | _Retry:
    from . import recovery

    cursor = 0
    final_repaired = False
    while True:
        cursor = reader.skip_space(cursor)
        if cursor >= minimum_relative:
            return _OutcomeDone(end=cursor, final_repaired=final_repaired)
        start = cursor
        framed_or_fail = _frame_object(reader, scan_pass, start, hints, hint_keys)
        if isinstance(framed_or_fail, _Framed):
            cursor = _index_object(scan_pass, framed_or_fail)
            final_repaired = False
            if cursor >= minimum_relative:
                return _OutcomeDone(end=cursor, final_repaired=final_repaired)
            continue
        failure = framed_or_fail
        try:
            recovered = recovery.try_recover(reader, scan_pass, start, failure)
        except Caj2pdfError as exc:
            return _retry(reader, scan_pass, exc)
        if recovered is None:
            return _retry(reader, scan_pass, failure.error)
        if isinstance(recovered, recovery.EmbeddedRecovery):
            assert isinstance(failure, StreamObjFailure)
            st = failure.stream
            cursor = _index_object(
                scan_pass,
                _Framed(
                    object=ScannedObject(
                        object=recovered.object,
                        inspection=st.inspection,
                        inspection_error=st.inspection_error,
                    ),
                    end=recovered.end,
                    integer=None,
                    pending=None,
                ),
            )
            final_repaired = False
        elif isinstance(recovered, recovery.ResumeRecovery):
            cursor = recovered.resume
        elif isinstance(recovered, recovery.DeferRecovery):
            reader.limits.check_allocation(
                (len(scan_pass.pending_prefixes) + 1) * _PREFIX_PAIR_BYTES
            )
            _push_counted(
                scan_pass.pending_prefixes,
                (recovered.prefix, recovered.counterpart),
                "CAJ interrupted prefixes",
            )
            cursor = recovered.resume
        elif isinstance(recovered, recovery.OrphanRecovery):
            if len(scan_pass.pending_orphans) == 64:
                raise limit("CAJ unused interruptions", 64, 65)
            reader.limits.check_allocation(
                (len(scan_pass.pending_orphans) + 1) * _FRAGMENT_OBJECT_BYTES
            )
            _push_counted(
                scan_pass.pending_orphans,
                recovered.prefix,
                "CAJ unused interruptions",
            )
            cursor = recovered.resume
        elif isinstance(recovered, recovery.RepairedRecovery):
            assert isinstance(failure, StreamObjFailure)
            st = failure.stream
            scan_pass.push_patch(recovered.patch, reader.limits)
            obj = ScannedObject(
                object=_object_at(reader, st.reference, start, recovered.end),
                inspection=st.inspection,
                inspection_error=st.inspection_error,
            )
            cursor = _index_object(
                scan_pass,
                _Framed(object=obj, end=recovered.end, integer=None, pending=None),
            )
            final_repaired = True
            if cursor >= minimum_relative:
                return _OutcomeDone(end=cursor, final_repaired=final_repaired)
        else:
            # DiscardedRecovery
            final_repaired = False
            if recovered.resume is None:
                return _OutcomeDone(end=minimum_relative, final_repaired=final_repaired)
            cursor = recovered.resume


def _index_object(scan_pass: Pass, framed: _Framed) -> int:
    reference = framed.object.object.reference
    if framed.integer is not None:
        count = len(scan_pass.lengths)
        if count >= MAX_PDF_OBJECTS:
            raise limit("fragment Length index", MAX_PDF_OBJECTS, count + 1)
        existing = scan_pass.lengths.get(reference)
        if existing is None:
            scan_pass.lengths[reference] = framed.integer
        elif existing != framed.integer:
            scan_pass.conflicting_lengths = True
    if framed.pending is not None:
        _push_counted(scan_pass.pending_lengths, framed.pending, "fragment Length index")
    _push_counted(scan_pass.objects, framed.object, "PDF fragment objects")
    return framed.end


def _retry(reader: Reader, scan_pass: Pass, error: Caj2pdfError) -> _Retry:
    if not scan_pass.retries or not is_malformed_pdf(error):
        raise error
    for pending in reversed(scan_pass.pending_lengths):
        if pending.marker is None:
            continue
        if _confirms(reader, pending, scan_pass.length_of(pending.target)) is not True:
            return _RetryOne(
                start=pending.start,
                extent=_ExtentAfter(pending.marker + 1),
                error=error,
            )
    raise error


def _confirms(reader: Reader, pending: PendingLength, length: int | None) -> bool | None:
    if length is None:
        return None
    if length == pending.length:
        return True
    after = pending.data_at + length
    if after > U64_MAX:
        return False
    try:
        end = reader.check_stream_tail(after, None)
    except Caj2pdfError as exc:
        if is_malformed_pdf(exc):
            return False
        raise
    return end == pending.end


def _object_at(reader: Reader, reference: PdfRef, start: int, end: int) -> FragmentObject:
    return FragmentObject(
        reference=reference,
        range=PdfRange(offset=reader.range.offset + start, length=end - start),
    )


def _frame_object(
    reader: Reader,
    scan_pass: Pass,
    start: int,
    hints: list[tuple[int, _Extent]],
    hint_keys: list[int],
) -> _Framed | Failure:
    try:
        head = reader.load_head(start, None)
    except Caj2pdfError as exc:
        is_malf = is_malformed_pdf(exc)
        is_nesting = isinstance(exc, LimitExceededError) and exc.resource == "PDF string nesting"
        if not (is_malf or is_nesting):
            raise
        sp = source_path.candidate(reader, start)
        if sp is not None:
            repair, sp_inspection = sp
            if len(scan_pass.source_paths) == _MAX_SOURCE_PATH_REPAIRS:
                raise limit(
                    "CAJ source path repairs",
                    _MAX_SOURCE_PATH_REPAIRS,
                    _MAX_SOURCE_PATH_REPAIRS + 1,
                ) from None
            retained = scan_pass.source_path_bytes + repair.retained_bytes()
            if retained > U64_MAX:
                raise invalid("source path repair budget overflows") from None
            reader.limits.check_allocation(retained)
            obj = repair.object
            end = start + obj.range.length
            _push_counted(scan_pass.source_paths, repair, "CAJ source path repairs")
            scan_pass.source_path_bytes = retained
            return _Framed(
                object=ScannedObject(object=obj, inspection=sp_inspection, inspection_error=None),
                end=end,
                integer=None,
                pending=None,
            )
        if is_malf:
            pm = pattern_matrix.candidate(reader, start)
            if pm is not None:
                scanned_obj, patch = pm
                end = (
                    scanned_obj.object.range.offset
                    - reader.range.offset
                    + scanned_obj.object.range.length
                )
                scan_pass.push_patch(patch, reader.limits)
                return _Framed(object=scanned_obj, end=end, integer=None, pending=None)
            return SyntaxFailure(exc)
        raise

    reference = head.reference
    if reference.generation != 0:
        raise reader.problem(
            start,
            reference,
            ErrorKind.UNSUPPORTED_FORMAT,
            "CAJ PDF fragment has a nonzero object generation",
        )
    inspection: FragmentInspection | None = None
    inspection_error: Caj2pdfError | None = None
    try:
        inspection = inspect_head(head, reader.range, start, reader.limits)
    except Caj2pdfError as exc:
        inspection_error = exc

    if isinstance(head.tail, EndObjectTail):
        end = start + head.tail.end
        integer: int | None = None
        if head.scalar is not None:
            s0, s1 = head.scalar
            integer = exact_unsigned(head.bytes[s0:s1])
        return _Framed(
            object=ScannedObject(
                object=_object_at(reader, reference, start, end),
                inspection=inspection,
                inspection_error=inspection_error,
            ),
            end=end,
            integer=integer,
            pending=None,
        )

    data_start = head.tail.data_start
    dictionary = head.dictionary
    if dictionary is None:
        return OtherFailure(reader.malformed(start, reference, "stream has no dictionary"))
    entry = dictionary.entry(b"Length")
    if entry is None:
        return OtherFailure(reader.malformed(start, reference, "stream lacks Length"))
    value = entry.value(dictionary.raw)
    data_at = start + data_start

    hint_idx = bisect_left(hint_keys, start)
    hint: _Extent | None = (
        hints[hint_idx][1] if hint_idx < len(hint_keys) and hint_keys[hint_idx] == start else None
    )

    length: int | None
    target: PdfRef | None
    direct: tuple[int, bytes] | None
    direct_len = exact_unsigned(value)
    if direct_len is not None:
        if head.dictionary_start is None:
            return OtherFailure(
                reader.malformed(start, reference, "stream dictionary offset is missing")
            )
        offset = reader.range.offset + start + head.dictionary_start + entry.value_start
        length = direct_len
        target = None
        direct = (offset, value)
    else:
        target_ref = exact_reference(value)
        if target_ref is None:
            return OtherFailure(
                reader.malformed(
                    start,
                    reference,
                    "stream Length is neither an integer nor a reference",
                )
            )
        if isinstance(hint, _ExtentLength):
            length = hint.length
        elif isinstance(hint, _ExtentAfter):
            length = None
        else:
            length = scan_pass.length_of(target_ref)
        target = target_ref
        direct = None

    def _make_stream_fail(err: Caj2pdfError, st_len: int | None) -> StreamObjFailure:
        flt_raw = dictionary.value(b"Filter")
        simple_flate = (
            flt_raw is not None
            and exact_name(flt_raw) == b"FlateDecode"
            and dictionary.value(b"DecodeParms") is None
            and dictionary.value(b"F") is None
            and dictionary.value(b"FFilter") is None
            and dictionary.value(b"FDecodeParms") is None
        )
        return StreamObjFailure(
            error=err,
            stream=StreamFailure(
                reference=reference,
                data_start=data_start,
                length=st_len,
                direct=direct,
                inspection=inspection,
                inspection_error=inspection_error,
                simple_flate=simple_flate,
            ),
        )

    marker: int | None
    if length is not None:
        after = data_at + length
        if after > U64_MAX:
            return OtherFailure(reader.malformed(data_at, reference, "stream extent overflows"))
        try:
            end = reader.check_stream_tail(after, reference)
        except Caj2pdfError as exc:
            if is_malformed_pdf(exc):
                return _make_stream_fail(exc, length)
            raise
        marker = None
    else:
        search_from = hint.offset if isinstance(hint, _ExtentAfter) else data_at
        found = _next_stream_end(reader, data_at, search_from, reference)
        if found is None:
            err = reader.malformed(data_at, reference, "stream has no endstream")
            return _make_stream_fail(err, None)
        data_end, end, marker = found
        length = data_end - data_at

    pending = (
        PendingLength(
            target=target,
            length=length,
            start=start,
            data_at=data_at,
            end=end,
            marker=marker,
        )
        if target is not None
        else None
    )
    return _Framed(
        object=ScannedObject(
            object=_object_at(reader, reference, start, end),
            inspection=inspection,
            inspection_error=inspection_error,
        ),
        end=end,
        integer=None,
        pending=pending,
    )


def _next_stream_end(
    reader: Reader,
    data_at: int,
    search_from: int,
    reference: PdfRef,
) -> tuple[int, int, int] | None:
    from . import recovery

    cur = search_from
    while True:
        marker = recovery.find_endstream(reader, cur, reader.range.length)
        if marker is None:
            return None
        cur = marker + 1
        data_end = recovery.data_end_before(reader, marker)
        if data_end < data_at:
            continue
        try:
            end = reader.check_stream_tail(data_end, reference)
        except Caj2pdfError as exc:
            if is_malformed_pdf(exc):
                continue
            raise
        return (data_end, end, marker)


def _finish(
    reader: Reader,
    scan_pass: Pass,
    logical_end: int,
    final_repaired: bool,
    verify: bool,
) -> FragmentScan | _Retry:
    from . import recovery

    body_start = reader.range.offset
    if not scan_pass.objects:
        raise reader.malformed(0, None, "CAJ PDF fragment has no indirect objects")
    if final_repaired:
        after = reader.skip_space(logical_end)
        marker = recovery.find_endstream(reader, after, reader.range.length)
        if marker is not None:
            tail_ok = False
            try:
                reader.check_stream_tail(marker, None)
                tail_ok = True
            except Caj2pdfError:
                tail_ok = False
            if tail_ok:
                raise ambiguous_repair(
                    reader.problem(
                        marker,
                        None,
                        ErrorKind.MALFORMED,
                        "repaired final stream has a later stream terminator",
                    )
                )
    try:
        reader.limits.check_input_size(logical_end)
    except Caj2pdfError as exc:
        raise reader.locate_limit(logical_end, None, exc) from None

    if scan_pass.conflicting_lengths:
        err = reader.malformed(0, None, "conflicting fragment integer objects")
        return _retry(reader, scan_pass, err)

    if scan_pass.retries:
        resolved_list: list[tuple[int, int]] = []
        first_err: Caj2pdfError | None = None
        for pending in scan_pass.pending_lengths:
            if reader.cancellation.is_cancelled():
                raise _cancelled()
            length = scan_pass.length_of(pending.target)
            if length is None:
                continue
            if pending.marker is None or _confirms(reader, pending, length) is True:
                continue
            needed = (len(resolved_list) + 1) * _RESOLVED_LENGTH_BYTES
            reader.limits.check_allocation(needed)
            _push_counted(resolved_list, (pending.start, length), "fragment resolved Lengths")
            if first_err is None:
                first_err = reader.malformed(
                    0,
                    pending.target,
                    "indirect stream Length does not match its integer object",
                )
        if first_err is not None:
            return _RetryLengths(resolved=resolved_list, error=first_err)

    if verify:
        offsets = [item.object.range.offset for item in scan_pass.objects]
        to_confirm: list[FragmentObject] = [
            cand.object for cand in scan_pass.candidates if cand.used
        ]
        to_confirm.extend(cp for _, cp in scan_pass.pending_prefixes if cp is not None)
        for obj in to_confirm:
            if reader.cancellation.is_cancelled():
                raise _cancelled()
            idx = bisect_left(offsets, obj.range.offset)
            confirmed = idx < len(offsets) and scan_pass.objects[idx].object == obj
            if not confirmed:
                raise ambiguous_repair(
                    reader.problem(
                        max(0, obj.range.offset - body_start),
                        obj.reference,
                        ErrorKind.MALFORMED,
                        "recovery candidate is not a complete fragment object",
                    )
                )

    _compact_replays(reader, scan_pass.objects)
    catalog = (
        catalog_recovery.inspect(
            reader,
            scan_pass.objects,
            scan_pass.pending_prefixes,
            scan_pass.pending_orphans,
        )
        if verify and scan_pass.rows is None
        else None
    )
    if catalog is not None:
        scan_pass.objects = [
            s
            for s in scan_pass.objects
            if s.object.reference != catalog.catalog and s.object.reference != catalog.root
        ]

    pending_parents: list[FragmentObject] = []
    if verify:
        obj_refs = [s.object.reference for s in scan_pass.objects]
        prefixes = scan_pass.pending_prefixes
        scan_pass.pending_prefixes = []
        for prefix, _ in prefixes:
            proved = _proves_prefix(reader, scan_pass.objects, obj_refs, prefix)
            if proved is True:
                continue
            if proved is None and catalog is not None and catalog.metadata == prefix.reference:
                continue
            if proved is None and orphan.parent_opener(reader, scan_pass.objects, prefix):
                reader.limits.check_allocation(
                    (len(pending_parents) + 1) * _FRAGMENT_OBJECT_BYTES
                )
                push_capped(pending_parents, prefix, 64, "CAJ interrupted parents")
                continue
            if proved is None and scan_pass.rows is not None:
                scan_pass.push_damaged(prefix.reference, prefix.range.offset)
                continue
            raise reader.malformed(
                prefix.range.offset - body_start,
                prefix.reference,
                "interrupted prefix has no exact complete counterpart",
            )

    scan_pass.objects.sort(key=lambda s: s.object.range.offset)

    if verify:
        pendings = scan_pass.pending_lengths
        scan_pass.pending_lengths = []
        for pending in pendings:
            resolved = scan_pass.length_of(pending.target)
            if _confirms(reader, pending, resolved) is True:
                continue
            if scan_pass.rows is not None:
                offset = body_start
                for item in scan_pass.objects:
                    if item.object.reference == pending.target:
                        offset = item.object.range.offset
                        break
                scan_pass.push_damaged(pending.target, offset)
                scan_pass.objects = [
                    s for s in scan_pass.objects if s.object.reference != pending.target
                ]
                continue
            err = reader.malformed(
                0,
                pending.target,
                "indirect stream Length does not match its integer object",
            )
            if resolved is not None and pending.marker is not None:
                return _RetryOne(
                    start=pending.start, extent=_ExtentLength(resolved), error=err
                )
            raise err

    if verify and (scan_pass.pending_orphans or pending_parents or catalog is not None):
        if scan_pass.damaged:
            raise reader.malformed(
                0, None, "unused interruption requires a complete object graph"
            )
        for item in scan_pass.objects:
            if item.inspection_error is not None:
                raise item.inspection_error
        for item in scan_pass.objects:
            assert item.inspection is not None
            if not item.inspection.is_stream:
                continue
            at = item.object.range.offset - body_start
            head = reader.load_head(at, item.object.reference)
            if head.dictionary is not None:
                type_val = head.dictionary.value(b"Type")
                if type_val is not None:
                    name = exact_name(type_val)
                    if name is None or name in (b"ObjStm", b"XRef"):
                        raise reader.malformed(
                            at,
                            item.object.reference,
                            "unused interruption has an opaque metadata stream",
                        )
        checks: list[tuple[FragmentObject, bool]] = [
            (o, False) for o in scan_pass.pending_orphans
        ]
        checks.extend((o, True) for o in pending_parents)
        for orph, is_parent in checks:
            incoming = False
            for item in scan_pass.objects:
                if reader.cancellation.is_cancelled():
                    raise _cancelled()
                insp = item.inspection
                assert insp is not None
                referenced = orph.reference in insp.references
                incoming = incoming or referenced
                if item.object.reference == orph.reference or (
                    referenced
                    and (
                        not is_parent
                        or not orphan.independent_child(
                            reader, scan_pass.objects, item, orph.reference
                        )
                    )
                ):
                    reason = (
                        "interrupted parent is live or has a dependent incoming reference"
                        if is_parent
                        else "interrupted orphan has a complete object or incoming reference"
                    )
                    raise reader.malformed(
                        orph.range.offset - body_start, orph.reference, reason
                    )
            if is_parent and not incoming:
                raise reader.malformed(
                    orph.range.offset - body_start,
                    orph.reference,
                    "interrupted parent has no child page",
                )

    return FragmentScan(
        objects=scan_pass.objects,
        page_labels=None if catalog is None else catalog.labels,
        patches=scan_pass.patches,
        source_paths=scan_pass.source_paths,
        substitutions=scan_pass.substitutions,
        damaged=scan_pass.damaged,
    )


def _proves_prefix(
    reader: Reader,
    objects: Sequence[ScannedObject],
    obj_refs: Sequence[PdfRef],
    prefix: FragmentObject,
) -> bool | None:
    from . import recovery

    body_start = reader.range.offset
    idx = bisect_left(obj_refs, prefix.reference)
    if idx >= len(obj_refs) or obj_refs[idx] != prefix.reference:
        return None
    original = objects[idx].object
    if prefix.range.length >= original.range.length:
        return False
    matched = recovery.shared_prefix(
        reader,
        prefix.range.offset - body_start,
        original.range.offset - body_start,
        prefix.range.length,
    )
    return matched == prefix.range.length


def _compact_replays(reader: Reader, objects: list[ScannedObject]) -> None:
    body_start = reader.range.offset
    objects.sort(key=lambda s: (s.object.reference, s.object.range.offset))
    kept = 0
    for index in range(len(objects)):
        obj = objects[index].object
        if kept > 0 and objects[kept - 1].object.reference == obj.reference:
            prior = objects[kept - 1].object
            equal = prior.range.length == obj.range.length
            compared = 0
            while equal and compared < obj.range.length:
                amount = min(obj.range.length - compared, 4096, reader.limits.io_chunk_bytes)
                orig = reader.read_bytes(prior.range.offset - body_start + compared, amount)
                replay = reader.read_bytes(obj.range.offset - body_start + compared, amount)
                equal = orig == replay
                compared += amount
            if not equal:
                raise ambiguous_repair(
                    reader.problem(
                        obj.range.offset - body_start,
                        obj.reference,
                        ErrorKind.MALFORMED,
                        "duplicate indirect object differs from original",
                    )
                )
        else:
            if kept != index:
                objects[kept], objects[index] = objects[index], objects[kept]
            kept += 1
    del objects[kept:]


def _push_counted(items: list[_T], item: _T, resource: str) -> None:
    push_capped(items, item, MAX_PDF_OBJECTS, resource)


def push_capped(items: list[_T], item: _T, cap: int, resource: str) -> None:
    attempted = len(items) + 1
    if attempted > cap:
        raise limit(resource, cap, attempted)
    try:
        items.append(item)
    except MemoryError as exc:
        raise limit(resource, cap, attempted) from exc


__all__ = [
    "Failure",
    "FragmentCandidate",
    "FragmentScan",
    "OtherFailure",
    "Pass",
    "PendingLength",
    "ScannedObject",
    "StreamFailure",
    "StreamObjFailure",
    "SyntaxFailure",
    "collect_fragment_candidates",
    "push_capped",
    "scan_damaged_fragment",
    "scan_fragment_with_candidates",
]
