"""Bounded HN/C8 Type-3 (JBIG2) image preflight, decoding, and PDF emission.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/hnc8/type3_image.rs`
(MIT licence).  Handles both observed embedded profiles inside the 48-byte DIB
wrapper:
- Five-segment full-page OR (page info, direct dict, refinement dict, text
  region, generic region).
- Two-segment generic-only full-page OR (page info, generic region).
"""

from __future__ import annotations

import copy
import struct
from dataclasses import dataclass, field
from typing import Protocol

from ..error import (
    Caj2pdfError,
    Hnc8Stage,
    Jbig2Context,
    Stage,
    Type3Stage,
    invalid,
    unsupported,
)
from ..iosrc import NEVER_CANCEL, ByteSink, Cancellation, Payload, RangedSource, read_exact_at
from ..jbig2 import (
    IAID_BASE,
    INVALID_CONTEXT,
    DictionaryStores,
    GenericRegionDecoder,
    GenericRegionHeader,
    GenericReport,
    ImportedDictionary,
    MqContextBank,
    PageInfo,
    PageOrSink,
    PageProfile,
    SegmentDirectory,
    SegmentHeader,
    SegmentSpan,
    SymbolDictionaryDecoder,
    TextComposer,
    TextComposeReport,
    TextHeaderAnomaly,
    TextHeaderPolicy,
    TextInstanceDecoder,
    coding_unit_contexts,
    read_dictionary_data_header,
    read_embedded_directory,
    read_generic_region_header,
    read_page_info,
    read_text_region_header_with_policy,
    symbol_code_length,
    validate_observed_page_profile,
)
from ..limits import Limits
from ..pdf import BilevelImageSpec, ImageObject, PdfDocument
from .container import ImageRecord

DIB_BYTES = 48
_WHITE_BLACK_PALETTE = bytes([255, 255, 255, 0, 0, 0, 0, 0])


class ErrorLocator(Protocol):
    """Subset of `compose._At` needed to anchor Type-3 errors."""

    def with_offset(self, offset: int) -> ErrorLocator: ...
    def locate(self, stage: Stage, error: Caj2pdfError) -> Caj2pdfError: ...


@dataclass
class Type3Stores:
    """Reusable in-memory symbol and text-region stores (`type3_image.rs:37-42`)."""

    first: bytearray = field(default_factory=bytearray)
    second: bytearray = field(default_factory=bytearray)
    refined: bytearray = field(default_factory=bytearray)
    text: bytearray = field(default_factory=bytearray)

    def clear(self) -> None:
        self.first.clear()
        self.second.clear()
        self.refined.clear()
        self.text.clear()


@dataclass(frozen=True)
class CheckedType3:
    """Checked Type-3 DIB and JBIG2 directory/profile metadata (`type3_image.rs:76-91`)."""

    image: ImageRecord
    directory: SegmentDirectory
    policy: TextHeaderPolicy
    text_profile: PageProfile | None = None
    generic_page: PageInfo | None = None
    generic_header: GenericRegionHeader | None = None

    def page(self) -> PageInfo:
        if self.text_profile is not None:
            return self.text_profile.page()
        assert self.generic_page is not None
        return self.generic_page


@dataclass
class PreparedType3:
    """Prepared metadata and optional text-layer report (`type3_image.rs:96-99`)."""

    checked: CheckedType3
    text_report: TextComposeReport | None


def _dib_error(at: ErrorLocator, reason: str) -> Caj2pdfError:
    return at.locate(Hnc8Stage.HEADERS, invalid(reason))


def _strip_offset(error: Caj2pdfError) -> Caj2pdfError:
    cloned = copy.copy(error)
    cloned.offset = None
    return cloned


def _validate_generic_only(
    directory: SegmentDirectory,
    page: PageInfo,
    generic: GenericRegionHeader,
) -> None:
    for seg, num, kind in ((directory.segments[0], 0, 48), (directory.segments[1], 1, 38)):
        if (
            seg.number != num
            or seg.segment_type != kind
            or seg.page_association != 1
            or len(seg.referred_to) != 0
        ):
            raise unsupported(seg.data.offset, "generic-only segment topology").within(
                Jbig2Context(segment=seg.number)
            )
    if page.flags_raw != 1 or page.striping_raw != 0:
        raise unsupported(page.data.offset, "page flags or striping").within(
            Jbig2Context(segment=0)
        )
    region = generic.info
    if (
        region.width != page.width
        or region.height != page.height
        or region.x != 0
        or region.y != 0
        or region.combination_operator != 0
    ):
        raise unsupported(generic.data.offset, "generic-only full-page OR region").within(
            Jbig2Context(segment=generic.segment)
        )


def preflight_type3(
    source: RangedSource,
    image: ImageRecord,
    image_at: ErrorLocator,
    policy: TextHeaderPolicy,
    limits: Limits,
    cancellation: Cancellation = NEVER_CANCEL,
) -> CheckedType3:
    """Validate Type-3 48-byte DIB wrapper and JBIG2 headers without decoding pixels."""
    at = image_at.with_offset(image.payload.offset)
    if image.payload.length <= DIB_BYTES:
        raise _dib_error(at, "type-3 DIB: record has no enclosed JBIG2 segments")
    try:
        dib = read_exact_at(source, image.payload.offset, DIB_BYTES, limits, cancellation)
    except Caj2pdfError as err:
        raise at.locate(Hnc8Stage.HEADERS, err) from None

    (hdr_size,) = struct.unpack_from("<I", dib, 0)
    if hdr_size != 40:
        raise _dib_error(at, "type-3 DIB: header size differs from 40 bytes")
    dib_width, dib_height = struct.unpack_from("<ii", dib, 4)
    if dib_width <= 0 or dib_height <= 0:
        raise _dib_error(
            at.with_offset(image.payload.offset + 4),
            "type-3 DIB: nonpositive dimensions",
        )
    planes, bpp, compression = struct.unpack_from("<HHI", dib, 12)
    if planes != 1 or bpp != 1 or compression != 0:
        raise _dib_error(
            at.with_offset(image.payload.offset + 12),
            "type-3 DIB: expected one plane, one bit, and uncompressed DIB",
        )
    if dib[40:48] != _WHITE_BLACK_PALETTE:
        raise _dib_error(
            at.with_offset(image.payload.offset + 40),
            "type-3 DIB: expected observed white/black palette",
        )

    embedded = SegmentSpan(image.payload.offset + DIB_BYTES, image.payload.length - DIB_BYTES)
    try:
        directory = read_embedded_directory(source, embedded, limits, cancellation)
    except Caj2pdfError as err:
        raise at.locate(Type3Stage.DIRECTORY, err) from None

    seg_count = len(directory.segments)
    if seg_count not in (2, 5):
        raise at.locate(
            Type3Stage.PROFILE,
            unsupported(embedded.offset, "segment count").within(Jbig2Context(segment=None)),
        )

    try:
        page = read_page_info(source, directory.segments[0], limits, cancellation)
    except Caj2pdfError as err:
        raise at.locate(Type3Stage.PAGE_INFO, err) from None

    if page.width != dib_width or page.height != dib_height:
        raise _dib_error(
            at.with_offset(image.payload.offset + 4),
            "type-3 DIB: DIB and JBIG2 page dimensions differ",
        )

    if seg_count == 2:
        try:
            generic = read_generic_region_header(
                source, directory.segments[1], limits, cancellation
            )
        except Caj2pdfError as err:
            raise at.locate(Type3Stage.GENERIC_HEADER, err) from None
        try:
            _validate_generic_only(directory, page, generic)
        except Caj2pdfError as err:
            raise at.locate(Type3Stage.PROFILE, err) from None
        return CheckedType3(
            image=image,
            directory=directory,
            policy=policy,
            generic_page=page,
            generic_header=generic,
        )

    try:
        text = read_text_region_header_with_policy(
            source,
            directory.segments[3],
            directory.segments[2],
            limits,
            cancellation,
            policy,
        )
    except Caj2pdfError as err:
        raise at.locate(Type3Stage.TEXT_HEADER, err) from None

    try:
        generic = read_generic_region_header(source, directory.segments[4], limits, cancellation)
    except Caj2pdfError as err:
        raise at.locate(Type3Stage.GENERIC_HEADER, err) from None

    try:
        profile = validate_observed_page_profile(directory, page, text, generic)
    except Caj2pdfError as err:
        seg_no = err.context.segment if isinstance(err.context, Jbig2Context) else None
        offset = embedded.offset
        if seg_no is not None:
            for cand in directory.segments:
                if cand.number == seg_no:
                    offset = cand.data.offset
                    break
        raise at.with_offset(offset).locate(Type3Stage.PROFILE, err) from None

    return CheckedType3(
        image=image,
        directory=directory,
        policy=policy,
        text_profile=profile,
    )


def _context_bank(code_len: int, limits: Limits) -> MqContextBank:
    count = coding_unit_contexts(code_len)
    if count is None:
        raise invalid(INVALID_CONTEXT)
    return MqContextBank(count, limits)


def prepare_type3_image(
    payload: Payload,
    stores: Type3Stores,
    checked: CheckedType3,
    image_at: ErrorLocator,
    limits: Limits,
    cancellation: Cancellation = NEVER_CANCEL,
) -> PreparedType3:
    """Decode symbol dictionaries & text layer before opening a PDF image stream."""
    profile = checked.text_profile
    if profile is None:
        return PreparedType3(checked=checked, text_report=None)

    policy = checked.policy
    directory = checked.directory
    text = profile.text_header()
    at = image_at.with_offset(checked.image.payload.offset)

    first_at = at.with_offset(directory.segments[1].data.offset)
    try:
        first_contexts = MqContextBank(IAID_BASE, limits)
    except Caj2pdfError as err:
        raise first_at.locate(Type3Stage.CONTEXTS, err) from None

    try:
        first_dec = SymbolDictionaryDecoder(
            payload,
            directory.segments[1],
            None,
            DictionaryStores(b"", 0, stores.first, 0),
            first_contexts,
            limits,
            cancellation,
        )
        first_report = first_dec.decode_hnc8()
    except Caj2pdfError as err:
        raise at.locate(Type3Stage.FIRST_DICTIONARY, err) from None

    imported_count = first_report.header.exported_symbols
    try:
        second_hdr = read_dictionary_data_header(
            payload, directory.segments[2], limits, cancellation
        )
    except Caj2pdfError as err:
        raise at.locate(Type3Stage.SECOND_DICTIONARY, err) from None

    second_at = at.with_offset(directory.segments[2].data.offset)
    try:
        second_contexts = _context_bank(
            symbol_code_length(imported_count + second_hdr.new_symbols), limits
        )
    except Caj2pdfError as err:
        raise second_at.locate(Type3Stage.CONTEXTS, err) from None

    try:
        second_dec = SymbolDictionaryDecoder(
            payload,
            directory.segments[2],
            ImportedDictionary(directory.segments[1], first_report),
            DictionaryStores(stores.first, 0, stores.second, 0),
            second_contexts,
            limits,
            cancellation,
        )
        second_report = second_dec.decode_hnc8()
    except Caj2pdfError as err:
        raise at.locate(Type3Stage.SECOND_DICTIONARY, err) from None

    text_at = at.with_offset(directory.segments[3].data.offset)
    try:
        text_contexts = _context_bank(
            symbol_code_length(len(second_report.catalog.exported_symbols)), limits
        )
    except Caj2pdfError as err:
        raise text_at.locate(Type3Stage.CONTEXTS, err) from None

    try:
        text_dec = TextInstanceDecoder(
            payload,
            directory.segments[3],
            text,
            directory.segments[2],
            second_report,
            stores.first,
            0,
            stores.second,
            0,
            stores.refined,
            0,
            text_contexts,
            limits,
            cancellation,
            policy=policy,
        )
    except Caj2pdfError as err:
        raise at.locate(Type3Stage.TEXT_INSTANCES, err) from None

    try:
        composer = TextComposer(
            directory.segments[3].number,
            text,
            second_report.catalog.exported_symbols,
            text_dec,
            stores.first,
            0,
            stores.second,
            0,
            0,
            stores.text,
            limits,
            cancellation,
        )
        text_report = composer.compose()
    except Caj2pdfError as err:
        raise at.locate(Type3Stage.TEXT_COMPOSE, err) from None

    return PreparedType3(checked=checked, text_report=text_report)


class _PaddedRows:
    """Thin adapter forwarding packed rows to `BilevelImageWriter` (`type3_image.rs:591-614`)."""

    __slots__ = ("_sink", "_stride", "_column", "_padding")

    def __init__(self, sink: ByteSink, stride: int, padding: int) -> None:
        self._sink = sink
        self._stride = stride
        self._column = 0
        self._padding = bytes(padding)

    def write(self, data: bytes | bytearray | memoryview, /) -> int:
        view = memoryview(data).cast("B")
        count = min(len(view), self._stride - self._column)
        written = self._sink.write(bytes(view[:count]))
        if written is None:
            raise OSError("bilevel image sink returned None")
        self._column += written
        if self._column == self._stride:
            if self._padding:
                self._sink.write(self._padding)
            self._column = 0
        return written

    def flush(self) -> None:
        flush = getattr(self._sink, "flush", None)
        if flush is not None:
            flush()


def _decode_generic(
    payload: Payload,
    segment: SegmentHeader,
    contexts: MqContextBank,
    page_sink: PageOrSink,
    profile: PageProfile,
    limits: Limits,
    cancellation: Cancellation,
) -> GenericReport:
    dec = GenericRegionDecoder(payload, segment, contexts, page_sink, limits, cancellation)
    dec.arm_page_output(profile.generic_header())
    while dec.decode_next_row():
        pass
    return dec.finish()


def _emit_generic_only(
    payload: Payload,
    document: PdfDocument,
    segment: SegmentHeader,
    expected: GenericRegionHeader,
    at: ErrorLocator,
    limits: Limits,
    cancellation: Cancellation,
) -> tuple[ImageObject, TextHeaderAnomaly | None]:
    try:
        rows = document.begin_bilevel_image(
            BilevelImageSpec(
                expected.info.width, expected.info.height, expected.info.row_stride
            )
        )
    except Caj2pdfError as err:
        raise at.locate(Hnc8Stage.PDF, err) from None

    try:
        contexts = MqContextBank(1024, limits)
    except Caj2pdfError as err:
        raise at.locate(Type3Stage.CONTEXTS, err) from None

    try:
        dec = GenericRegionDecoder(payload, segment, contexts, rows, limits, cancellation)
        if dec.checked_header() != expected:
            raise invalid("generic header differs from page preflight")
        while dec.decode_next_row():
            pass
        dec.finish()
    except Caj2pdfError as err:
        raise at.locate(Type3Stage.GENERIC_REGION, err) from None

    try:
        obj = rows.finish()
    except Caj2pdfError as err:
        raise at.locate(Hnc8Stage.PDF, err) from None
    return (obj, None)


def emit_type3_xobject(
    payload: Payload,
    document: PdfDocument,
    prepared: PreparedType3,
    text_bitmap: bytes | bytearray | memoryview,
    image_at: ErrorLocator,
    limits: Limits,
    cancellation: Cancellation = NEVER_CANCEL,
) -> tuple[ImageObject, TextHeaderAnomaly | None]:
    """Append one prepared Type-3 image as a Flate bilevel XObject (`type3_image.rs:416-515`)."""
    checked = prepared.checked
    at = image_at.with_offset(checked.image.payload.offset)
    profile = checked.text_profile
    if profile is None:
        assert checked.generic_header is not None
        return _emit_generic_only(
            payload,
            document,
            checked.directory.segments[1],
            checked.generic_header,
            at,
            limits,
            cancellation,
        )

    assert prepared.text_report is not None
    page = checked.page()
    display_stride = (page.width + 7) // 8
    try:
        rows = document.begin_bilevel_image(
            BilevelImageSpec(page.width, page.height, display_stride)
        )
    except Caj2pdfError as err:
        raise at.locate(Hnc8Stage.PDF, err) from None

    padded = _PaddedRows(rows, page.row_stride, display_stride - page.row_stride)
    try:
        page_sink = PageOrSink(
            profile, prepared.text_report, text_bitmap, padded, limits, cancellation
        )
    except Caj2pdfError as err:
        raise at.locate(Type3Stage.PAGE_COMPOSE, _strip_offset(err)) from None

    generic_seg = checked.directory.segments[4]
    generic_at = at.with_offset(generic_seg.data.offset)
    try:
        generic_contexts = MqContextBank(1024, limits)
    except Caj2pdfError as err:
        raise generic_at.locate(Type3Stage.CONTEXTS, err) from None

    try:
        generic_report = _decode_generic(
            payload, generic_seg, generic_contexts, page_sink, profile, limits, cancellation
        )
    except Caj2pdfError as err:
        failure = page_sink.take_failure()
        if failure is not None:
            raise at.locate(Type3Stage.PAGE_COMPOSE, _strip_offset(failure)) from None
        raise at.locate(Type3Stage.GENERIC_REGION, err) from None

    try:
        page_compose = page_sink.finish(generic_report)
    except Caj2pdfError as err:
        raise at.locate(Type3Stage.PAGE_COMPOSE, _strip_offset(err)) from None

    try:
        obj = rows.finish()
    except Caj2pdfError as err:
        raise at.locate(Hnc8Stage.PDF, err) from None
    return (obj, page_compose.text_header_anomaly)


def emit_type3(
    payload: Payload,
    document: PdfDocument,
    stores: Type3Stores,
    checked: CheckedType3,
    image_at: ErrorLocator,
    limits: Limits,
    cancellation: Cancellation = NEVER_CANCEL,
) -> tuple[ImageObject, TextHeaderAnomaly | None]:
    """Clear `stores`, prepare dictionaries/text layer, and stream XObject into `document`."""
    stores.clear()
    prepared = prepare_type3_image(payload, stores, checked, image_at, limits, cancellation)
    return emit_type3_xobject(
        payload, document, prepared, stores.text, image_at, limits, cancellation
    )
