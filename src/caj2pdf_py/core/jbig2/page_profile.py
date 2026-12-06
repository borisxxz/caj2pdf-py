"""Preflight validator for the observed five-segment HN/C8 JBIG2 page profile.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/jbig2/page_profile.rs`
(MIT licence).
"""

from __future__ import annotations

from dataclasses import dataclass

from ..error import U32_MAX, Caj2pdfError, Jbig2Context, UnsupportedFormatError, invalid
from .directory import SegmentDirectory
from .framing import SegmentSpan
from .generic import GenericRegionHeader
from .page_info import PageInfo
from .text import TextHeaderAnomaly, TextRegionHeader

_OBSERVED_SEGMENTS: tuple[tuple[int, int, tuple[int, ...]], ...] = (
    (0, 48, ()),
    (1, 0, ()),
    (2, 0, (1,)),
    (3, 6, (2,)),
    (4, 38, ()),
)


@dataclass(frozen=True)
class PageProfile:
    """Validated metadata of the 5-segment full-page OR HN/C8 profile."""

    _page: PageInfo
    _text_header: TextRegionHeader
    _generic_segment: int
    _generic_header: GenericRegionHeader

    def page(self) -> PageInfo:
        return self._page

    def text_segment(self) -> int:
        return self._text_header.segment

    def text_page_association(self) -> int:
        return self._text_header.page_association

    def text_dictionary_segment(self) -> int:
        return self._text_header.dictionary_segment

    def text_body(self) -> SegmentSpan:
        return self._text_header.body

    def text_header(self) -> TextRegionHeader:
        return self._text_header

    def generic_segment(self) -> int:
        return self._generic_segment

    def text_flags_raw(self) -> int:
        return self._text_header.flags.raw

    def text_header_anomaly(self) -> TextHeaderAnomaly | None:
        return self._text_header.anomaly

    def generic_header(self) -> GenericRegionHeader:
        return self._generic_header


def _malformed(segment: int | None, reason: str) -> Caj2pdfError:
    return invalid(reason).within(Jbig2Context(segment=segment))


def _unsupported(segment: int | None, feature: str) -> Caj2pdfError:
    return UnsupportedFormatError(reason=feature).within(Jbig2Context(segment=segment))


def validate_observed_page_profile(
    directory: SegmentDirectory,
    page: PageInfo,
    text: TextRegionHeader,
    generic: GenericRegionHeader,
) -> PageProfile:
    """Require the exact 5-segment full-page OR topology (`page_profile.rs:97-212`)."""
    segments = directory.segments
    if len(segments) != len(_OBSERVED_SEGMENTS):
        raise _unsupported(None, "segment count")

    for segment, (number, seg_type, refs) in zip(segments, _OBSERVED_SEGMENTS, strict=True):
        at = segment.number
        if segment.number != number:
            raise _unsupported(at, "segment number/order")
        if segment.segment_type != seg_type:
            raise _unsupported(at, "segment type/order")
        if segment.page_association != 1:
            raise _unsupported(at, "page association")
        if segment.referred_to != refs:
            raise _malformed(at, "unexpected segment references")

    text_data = segments[3].data
    generic_segment = segments[4]
    checks = (
        (
            0,
            page.data == segments[0].data and page.data.length == 19,
            "page information does not match segment data",
        ),
        (
            3,
            text.segment == 3 and text.page_association == 1 and text.dictionary_segment == 2,
            "text header does not match segment directory",
        ),
        (
            3,
            text_data.offset + text.header_bytes == text.body.offset
            and text_data.length - text.header_bytes == text.body.length,
            "text body does not match segment data",
        ),
        (
            4,
            generic.segment == 4
            and generic.page_association == 1
            and generic.reference_count == 0
            and generic.data == generic_segment.data
            and generic.data.offset + 20 == generic.mq_span.offset
            and generic.data.length - 20 == generic.mq_span.length,
            "generic header does not match segment directory",
        ),
    )
    for seg_no, ok, reason in checks:
        if not ok:
            raise _malformed(seg_no, reason)

    if page.width == 0 or page.height == 0:
        raise _malformed(0, "zero page dimension")
    if page.flags_raw != 0x01 or page.striping_raw != 0:
        raise _unsupported(0, "page flags or striping")
    if page.height == U32_MAX:
        raise _unsupported(0, "unknown page height")

    stride = (page.width + 7) // 8
    if page.row_stride != stride or page.packed_bytes != stride * page.height:
        raise _malformed(0, "page packed geometry differs")
    if generic.pixels != page.width * page.height:
        raise _malformed(4, "generic pixel count differs")

    region = text.region
    info = generic.info
    full_page_checks = (
        (3, "text region width", region.width, page.width),
        (3, "text region height", region.height, page.height),
        (3, "text region x", region.x, 0),
        (3, "text region y", region.y, 0),
        (3, "text external operator", region.combination.value, 0),
        (4, "generic region width", info.width, page.width),
        (4, "generic region height", info.height, page.height),
        (4, "generic region x", info.x, 0),
        (4, "generic region y", info.y, 0),
        (4, "generic row stride", info.row_stride, page.row_stride),
        (4, "generic external operator", info.combination_operator, 0),
    )
    for seg_no, feature, actual, expected in full_page_checks:
        if actual != expected:
            raise _unsupported(seg_no, feature)

    unsupported_text = text.unsupported_feature()
    if unsupported_text is not None:
        raise _unsupported(3, unsupported_text[0])

    return PageProfile(
        _page=page,
        _text_header=text,
        _generic_segment=4,
        _generic_header=generic,
    )
