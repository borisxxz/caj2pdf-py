"""Bounded ITU-T T.88 text-region segment data header parser (§§7.4.1, 7.4.3.1).

Ported from caj2pdf-rust `crates/caj2pdf-core/src/jbig2/text.rs` (MIT licence).
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from enum import Enum, auto

from ..error import (
    U64_MAX,
    Caj2pdfError,
    Jbig2Context,
    UnsupportedFormatError,
    cancelled,
    invalid,
    limit,
    truncated,
)
from ..iosrc import NEVER_CANCEL, Cancellation, RangedSource
from ..limits import Limits
from .cursor import FieldCursor, FieldFault
from .framing import SegmentHeader, SegmentSpan

IMMEDIATE_TEXT_REGION = 6
_INTERMEDIATE_TEXT_REGION = 4
_IMMEDIATE_LOSSLESS_TEXT_REGION = 7
_REGION_INFO_BYTES = 17
_FLAGS_BYTES = 2
_PREFIX_BYTES = _REGION_INFO_BYTES + _FLAGS_BYTES


def _unsupported(reason: str) -> UnsupportedFormatError:
    return UnsupportedFormatError(reason=reason)


class RegionCombination(Enum):
    """External combination operator of a region with its page (§7.4.1.5)."""

    OR = 0
    AND = 1
    XOR = 2
    XNOR = 3
    REPLACE = 4


@dataclass(frozen=True)
class RegionInfo:
    """Region segment information field (§7.4.1)."""

    width: int
    height: int
    x: int
    y: int
    combination: RegionCombination


class ReferenceCorner(Enum):
    """Symbol instance reference corner (`REFCORNER`)."""

    BOTTOM_LEFT = 0
    TOP_LEFT = 1
    BOTTOM_RIGHT = 2
    TOP_RIGHT = 3


class SymbolCombination(Enum):
    """Symbol combination operator inside the region (`SBCOMBOP`)."""

    OR = 0
    AND = 1
    XOR = 2
    XNOR = 3


@dataclass(frozen=True)
class TextRegionFlags:
    """Decoded Figure 36 text-region flags (`text.rs:62-79`)."""

    raw: int
    huffman: bool
    refine: bool
    log_strips: int
    reference_corner: ReferenceCorner
    transposed: bool
    combination: SymbolCombination
    default_pixel: bool
    ds_offset: int
    refinement_template: int

    def strips(self) -> int:
        return 1 << self.log_strips


class TextHeaderPolicy(Enum):
    """Caller-selected validation policy for the HN/C8 `SBRTEMPLATE` defect."""

    STRICT = auto()
    HNC8_UNUSED_REFINEMENT_TEMPLATE = auto()


class TextHeaderAnomaly(Enum):
    """A nonconforming text-region header accepted under an explicit policy."""

    UNUSED_REFINEMENT_TEMPLATE = auto()


@dataclass(frozen=True)
class TextRegionHeader:
    """Parsed text-region segment-data header (`text.rs:109-127`)."""

    segment: int
    page_association: int
    dictionary_segment: int
    region: RegionInfo
    flags: TextRegionFlags
    anomaly: TextHeaderAnomaly | None
    huffman_flags: int | None
    refinement_at: tuple[tuple[int, int], tuple[int, int]] | None
    instances: int
    header_bytes: int
    body: SegmentSpan

    def unsupported_feature(self) -> tuple[str, int] | None:
        if self.huffman_flags is not None:
            return ("Huffman text region", self.huffman_flags)
        if self.refinement_at is not None:
            return ("refinement template 0 with adaptive pixels", 0)
        return None


class _Cursor:
    __slots__ = ("source", "cancellation", "segment", "fields")

    def __init__(
        self,
        source: RangedSource,
        cancellation: Cancellation,
        segment: int,
        start: int,
        end: int,
        request_bytes: int,
    ) -> None:
        self.source = source
        self.cancellation = cancellation
        self.segment = segment
        self.fields = FieldCursor(start, end, request_bytes)

    def error_at(self, offset: int, error: Caj2pdfError) -> Caj2pdfError:
        return error.or_at(offset, Jbig2Context(segment=self.segment))

    def error(self, error: Caj2pdfError) -> Caj2pdfError:
        return self.error_at(self.fields.at, error)

    def read(self, count: int, field: str) -> bytes:
        try:
            return self.fields.read_exact(self.source, self.cancellation, count)
        except FieldFault as fault:
            at = self.fields.at
            if fault.kind == "overflow":
                err: Caj2pdfError = truncated(
                    at, fault.expected, max(0, self.fields.end - at)
                ).with_reason(field)
            else:
                err = fault.to_error(at, field)
            raise self.error(err) from None


def _parse_region(raw: bytes, cursor: _Cursor, limits: Limits) -> RegionInfo:
    start = cursor.fields.start
    width, height, x, y, flags_byte = struct.unpack_from(">IIIIB", raw, 0)
    flags_offset = start + 16
    if (flags_byte & 0xF8) != 0:
        raise cursor.error_at(flags_offset, invalid("reserved region segment flags"))
    op_code = flags_byte & 7
    if op_code > 4:
        raise cursor.error_at(flags_offset, invalid("region combination operator"))
    combination = RegionCombination(op_code)
    for dim, off in ((width, start), (height, start + 4)):
        if dim == 0:
            raise cursor.error_at(off, _unsupported("empty text region"))
    pixels = width * height
    if pixels > limits.max_image_pixels:
        raise cursor.error_at(start, limit("text region pixels", limits.max_image_pixels, pixels))
    return RegionInfo(width=width, height=height, x=x, y=y, combination=combination)


def _parse_flags(
    raw: int, policy: TextHeaderPolicy
) -> tuple[TextRegionFlags, TextHeaderAnomaly | None]:
    refine = (raw & 2) != 0
    refinement_template = (raw >> 15) & 1
    anomaly: TextHeaderAnomaly | None = None
    if not refine and refinement_template != 0:
        if (
            policy is TextHeaderPolicy.HNC8_UNUSED_REFINEMENT_TEMPLATE
            and (raw & (~0x7C00 & 0xFFFF)) == 0x800C
        ):
            anomaly = TextHeaderAnomaly.UNUSED_REFINEMENT_TEMPLATE
        else:
            raise invalid("SBRTEMPLATE without SBREFINE")
    raw_ds = (raw >> 10) & 0x1F
    ds_offset = raw_ds - 32 if raw_ds >= 16 else raw_ds
    flags = TextRegionFlags(
        raw=raw,
        huffman=(raw & 1) != 0,
        refine=refine,
        log_strips=(raw >> 2) & 3,
        reference_corner=ReferenceCorner((raw >> 4) & 3),
        transposed=(raw & 0x40) != 0,
        combination=SymbolCombination((raw >> 7) & 3),
        default_pixel=(raw & 0x200) != 0,
        ds_offset=ds_offset,
        refinement_template=refinement_template,
    )
    return flags, anomaly


def _check_huffman_flags(raw: int, refine: bool) -> None:
    if (raw & 0x8000) != 0:
        raise invalid("reserved Huffman flag")
    if any(((raw >> shift) & 3) == 2 for shift in (0, 6, 8, 10, 12)):
        raise invalid("reserved Huffman table selector")
    if not refine and (raw & 0x7FC0) != 0:
        raise invalid("refinement Huffman tables without SBREFINE")


def read_text_region_header(
    source: RangedSource,
    header: SegmentHeader,
    dictionary: SegmentHeader,
    limits: Limits | None = None,
    cancellation: Cancellation = NEVER_CANCEL,
) -> TextRegionHeader:
    """Parse one text-region data header with strict T.88 validation (`text.rs:195-210`)."""
    return read_text_region_header_with_policy(
        source, header, dictionary, limits, cancellation, TextHeaderPolicy.STRICT
    )


def read_text_region_header_with_policy(
    source: RangedSource,
    header: SegmentHeader,
    dictionary: SegmentHeader,
    limits: Limits | None = None,
    cancellation: Cancellation = NEVER_CANCEL,
    policy: TextHeaderPolicy = TextHeaderPolicy.STRICT,
) -> TextRegionHeader:
    """Parse a text-region header under an explicit policy (`text.rs:215-353`)."""
    resolved = Limits() if limits is None else limits

    def fail(error: Caj2pdfError) -> Caj2pdfError:
        return error.or_at(header.data.offset, Jbig2Context(segment=header.number))

    if cancellation.is_cancelled():
        raise fail(cancelled())
    if header.segment_type in (_INTERMEDIATE_TEXT_REGION, _IMMEDIATE_LOSSLESS_TEXT_REGION):
        raise fail(_unsupported("text region segment type"))
    if header.segment_type != IMMEDIATE_TEXT_REGION:
        raise fail(invalid("segment type is not a text region"))
    if header.page_association == 0:
        raise fail(invalid("immediate region without a page"))
    if len(header.referred_to) != 1:
        raise fail(_unsupported("text region reference count"))
    if header.referred_to[0] != dictionary.number:
        raise fail(invalid("reference differs from the supplied dictionary"))
    if dictionary.segment_type != 0:
        raise fail(invalid("referred segment is not a symbol dictionary"))
    if dictionary.number >= header.number:
        raise fail(invalid("dictionary does not precede region"))
    if dictionary.page_association != 0 and dictionary.page_association != header.page_association:
        raise fail(invalid("dictionary page association differs"))
    if header.data.length > resolved.max_input_bytes:
        raise fail(
            limit("text region data bytes", resolved.max_input_bytes, header.data.length)
        )
    if header.header_length > header.data.offset:
        raise fail(invalid("segment header start underflow"))
    end = header.data.offset + header.data.length
    if end > U64_MAX:
        raise fail(invalid("data end overflow"))
    if end > source.size():
        raise fail(invalid("data outside source"))

    start = header.data.offset
    cursor = _Cursor(
        source, cancellation, header.number, start, end, max(1, resolved.io_chunk_bytes)
    )
    prefix = cursor.read(_PREFIX_BYTES, "text region header")
    region = _parse_region(prefix, cursor, resolved)
    (raw_flags,) = struct.unpack_from(">H", prefix, _REGION_INFO_BYTES)
    try:
        flags, anomaly = _parse_flags(raw_flags, policy)
    except Caj2pdfError as error:
        raise cursor.error_at(start + _REGION_INFO_BYTES, error) from None

    huffman_flags: int | None = None
    if flags.huffman:
        hf_offset = cursor.fields.at
        (raw_hf,) = struct.unpack(">H", cursor.read(2, "text region Huffman flags"))
        try:
            _check_huffman_flags(raw_hf, flags.refine)
        except Caj2pdfError as error:
            raise cursor.error_at(hf_offset, error) from None
        huffman_flags = raw_hf

    refinement_at: tuple[tuple[int, int], tuple[int, int]] | None = None
    if flags.refine and flags.refinement_template == 0:
        x1, y1, x2, y2 = struct.unpack("bbbb", cursor.read(4, "text region refinement AT"))
        refinement_at = ((x1, y1), (x2, y2))

    instances_offset = cursor.fields.at
    (instances,) = struct.unpack(">I", cursor.read(4, "SBNUMINSTANCES"))
    if instances > resolved.max_image_pixels:
        raise cursor.error_at(
            instances_offset,
            limit("text region symbol instances", resolved.max_image_pixels, instances),
        )
    body_length = end - cursor.fields.at
    if not flags.huffman and body_length < 2:
        raise cursor.error(
            truncated(cursor.fields.at, 2, body_length).with_reason("MQ body terminal pair")
        )
    return TextRegionHeader(
        segment=header.number,
        page_association=header.page_association,
        dictionary_segment=header.referred_to[0],
        region=region,
        flags=flags,
        anomaly=anomaly,
        huffman_flags=huffman_flags,
        refinement_at=refinement_at,
        instances=instances,
        header_bytes=cursor.fields.at - start,
        body=SegmentSpan(offset=cursor.fields.at, length=body_length),
    )
