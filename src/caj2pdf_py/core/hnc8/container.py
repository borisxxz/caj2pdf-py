"""Bounded metadata traversal for the three measured HN/C8 container profiles.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/hnc8.rs` (MIT licence),
covering the container reader itself: variant recognition (`open_starting_at`),
the header fields, the page index, the page rows and the image descriptors.
Image payloads and text are never loaded here; type-0, JPEG and type-3
images are checked and emitted by the shared composition pipeline of a later
stage.  Outline reading, text structure and application info live in sibling
modules of the reference and are ported separately.

Python integers are unbounded, so every Rust width rule is reproduced as an
explicit check rather than by wrapping: header fields are decoded from fixed
byte widths (`signed32`, `signed16`, unsigned little-endian words), and the
`checked_span` debug assertion of hnc8.rs (offset and length below 2^42)
becomes an explicit assertion.

Errors come from `error.py` and carry an `Hnc8Context` with the variant,
the one-based page and image numbers and the source offset as the Rust
`Location` locates them.  Every resource bound comes from the `Limits`
object passed to `open` or `probe_at_page`.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum, auto, unique

from ..error import (
    Caj2pdfError,
    Hnc8Context,
    TruncatedError,
    VariantName,
    cancelled,
    invalid,
    limit,
    truncated,
    unsupported,
)
from ..iosrc import NEVER_CANCEL, Cancellation, RangedSource, read_exact_at
from ..jbig1 import Type0Span
from ..limits import Limits

PAGE_ROW_BYTES = 20
"""Bytes of one ordinary page-index row (hnc8.rs:61)."""

COMPACT_PAGE_ROW_BYTES = 12
"""Bytes of one row of the compact HN-B page index (hnc8.rs:549)."""

IMAGE_RECORD_BYTES = 12
"""Bytes of one image descriptor (hnc8.rs:62)."""

OUTLINE_RECORD_BYTES = 308
"""Bytes of one HN-A outline record that precedes the page index (hnc8.rs:63)."""

SPAN_BOUND = 1 << 42
"""Offset and length bound of every span the reader checks (hnc8.rs:273-277)."""

MAX_RECORD_TYPE = 3
"""Largest admitted image record type (hnc8.rs:736-738)."""


@unique
class Variant(Enum):
    """The three measured container layouts (hnc8.rs:66-80).

    This is not a complete HN standard: only the three measured profiles exist.
    """

    C8 = auto()
    HN_A = auto()
    HN_B = auto()

    def as_str(self) -> VariantName:
        """The display string of the Rust `Variant::as_str` (hnc8.rs:74-80)."""
        return _VARIANT_STRS[self]

    @classmethod
    def from_str(cls, name: VariantName) -> Variant:
        """The variant whose display string is `name`, as stored in an `Hnc8Context`."""
        try:
            return _VARIANTS_BY_NAME[name]
        except KeyError:
            raise ValueError(f"unknown HN/C8 variant {name!r}") from None


_VARIANT_STRS: dict[Variant, VariantName] = {
    Variant.C8: "C8",
    Variant.HN_A: "HN-A",
    Variant.HN_B: "HN-B",
}
_VARIANTS_BY_NAME: dict[VariantName, Variant] = {
    name: variant for variant, name in _VARIANT_STRS.items()
}


@dataclass(frozen=True)
class Span:
    """A checked absolute interval in the source; the end is exclusive (hnc8.rs:164-171)."""

    offset: int
    length: int

    def checked_end(self) -> int:
        """The exclusive end; Rust returns `Option` because the addition may overflow u64."""
        end = self.offset + self.length
        if end > (1 << 64) - 1:
            raise OverflowError("span end overflows u64")
        return end


@dataclass(frozen=True)
class Header:
    """The parsed container header (hnc8.rs:173-188)."""

    variant: Variant
    native_mode: int | None
    """Raw native mode at C8 offset 12 or HN-B offset 148; unknown (`None`) for HN-A."""

    native_origin: tuple[int, int] | None
    """Raw C8 origin at 28/30 or HN-B origin at 164/166; unknown for HN-A."""

    page_size: tuple[int, int] | None
    """Declared page extents in source units; always present in a parsed header."""

    page_count: int
    page_index: Span
    """The page index: `page_count` rows of `page_row_bytes` bytes each."""


@dataclass(frozen=True)
class PageRecord:
    """One page-index row (hnc8.rs:190-200)."""

    page_number: int
    """The one-based page number."""

    row_offset: int
    """The absolute source offset of the row."""

    text: Span
    """The text span the row declares."""

    image_count: int
    """The number of image descriptors that follow the text span."""

    unknown: bytes
    """Uninterpreted bytes at page-row offsets +10 through +19.

    For the compact HN-B profile only +10/+11 exist; the remaining eight
    bytes are padding, not source data, and read as zero.  Its admitted third
    word is zero.
    """


@dataclass(frozen=True)
class ImageRecord:
    """One image descriptor of a page (hnc8.rs:202-210)."""

    page_number: int
    image_number: int
    """The one-based image number within the page."""

    descriptor_offset: int
    """The absolute source offset of the 12-byte descriptor."""

    record_type: int
    """The signed descriptor field at +0, checked to be in the observed 0..=3 set."""

    payload: Span

    def type0_span(self) -> Type0Span | None:
        """Pass exactly the outer type-0 descriptor and absolute payload span to the bounded row
        decoder (hnc8.rs:212-222).  Other observed image types remain metadata, so `None`."""
        if self.record_type != 0:
            return None
        return Type0Span(self.record_type, self.payload.offset, self.payload.length)


@dataclass(frozen=True)
class Location:
    """Where the reader locates an error: variant, source offset and one-based page and image
    (hnc8.rs:224-271).

    Rust keeps this type private to the `hnc8` module tree, whose sibling modules
    use it directly; the port's sibling modules (`outline`, `structure`,
    `appinfo`, `jpeg`) import it from here, so it is public within the package.

    Like `Location::at`, a location keeps any offset: a header field that lies
    beyond a truncated source is reported at its own offset, past the end of
    the input, which tells a corrupt header from an incomplete download.
    """

    variant: Variant | None
    offset: int
    page: int | None
    image: int | None

    def at(self, offset: int) -> Location:
        return replace(self, offset=offset)

    def context(self) -> Hnc8Context:
        return Hnc8Context(
            variant=None if self.variant is None else self.variant.as_str(),
            page=self.page,
            image=self.image,
        )

    def locate(self, error: Caj2pdfError) -> Caj2pdfError:
        """Locate an unlocated error here (`Location::locate`, hnc8.rs:256-258)."""
        return error.or_at(self.offset, self.context())

    def malformed(self, reason: str) -> Caj2pdfError:
        return self.locate(invalid(reason))

    def unsupported(self, reason: str) -> Caj2pdfError:
        return self.locate(unsupported(self.offset, reason))

    def truncated(self, field: str, expected: int, available: int) -> Caj2pdfError:
        return self.locate(truncated(self.offset, expected, available).with_reason(field))

    def limit(self, resource: str, limit_value: int, attempted: int) -> Caj2pdfError:
        return self.locate(limit(resource, limit_value, attempted))

    def cancelled(self) -> Caj2pdfError:
        return self.locate(cancelled())


def signed32(data: bytes | bytearray | memoryview) -> int:
    """The little-endian i32 of exactly four bytes (hnc8.rs:293-296)."""
    if len(data) != 4:
        raise ValueError("fixed field width")
    return int.from_bytes(data, "little", signed=True)


def signed16(data: bytes | bytearray | memoryview) -> int:
    """The little-endian i16 of exactly two bytes (hnc8.rs:297-299)."""
    if len(data) != 2:
        raise ValueError("fixed field width")
    return int.from_bytes(data, "little", signed=True)


def nonnegative32(value: int, loc: Location, reason: str) -> int:
    """A Rust `u64::try_from(value)`; a negative value is a located Malformed error
    (hnc8.rs:301-304).  `reason` names the field and that it is negative."""
    if value < 0:
        raise loc.malformed(reason)
    return value


def checked_span(
    source_size: int, offset: int, length: int, loc: Location, field: str
) -> Span:
    """Check that `offset..offset+length` lies inside the source (hnc8.rs:278-291).

    A span outside it is a Truncated error at `loc`'s offset (not at the
    span's) whose reason is `field`.  Both arguments are below 2^42 by the
    argument of hnc8.rs:273-277; the Rust debug assertion is explicit here.
    """
    assert offset < SPAN_BOUND and length < SPAN_BOUND, "checked_span bound"
    end = offset + length
    if offset > source_size or end > source_size:
        raise loc.truncated(field, length, max(0, source_size - offset))
    return Span(offset, length)


def read_fixed(
    source: RangedSource,
    limits: Limits,
    cancellation: Cancellation,
    offset: int,
    count: int,
    loc: Location,
    field: str,
) -> bytes:
    """Read `count` bytes at `offset` in chunks of at most one I/O chunk (hnc8.rs:306-334).

    The span is checked first; an error of a read is located at the current
    chunk offset, and a Truncated one also gets `field` as its reason.
    """
    checked_span(source.size(), offset, count, loc, field)
    parts: list[bytes] = []
    done = 0
    while done < count:
        chunk = min(count - done, limits.io_chunk_bytes)
        current = offset + done
        try:
            parts.append(read_exact_at(source, current, chunk, limits, cancellation))
        except Caj2pdfError as error:
            located = error.with_reason(field) if isinstance(error, TruncatedError) else error
            raise loc.at(current).locate(located) from None
        done += chunk
    return b"".join(parts)


def overlaps_protected(span: Span, protected_end: int) -> bool:
    """Whether a nonempty span starts before `protected_end` (hnc8.rs:336-338)."""
    return span.length > 0 and span.offset < protected_end


@dataclass(frozen=True)
class CurrentPage:
    """The cursor state after a successful `next_page` (hnc8.rs:340-344)."""

    page: PageRecord
    next_image: int
    next_descriptor: int


class Hnc8Reader:
    """A one-page-at-a-time cursor over an HN/C8 container (hnc8.rs:346-357).

    A failed read leaves the cursor where it was; the caller abandons it.
    The source remains readable between records through `source`, so
    callers may read a page's text span or an image payload themselves.
    """

    def __init__(
        self,
        source: RangedSource,
        limits: Limits,
        cancellation: Cancellation,
        *,
        header: Header,
        page_row_bytes: int,
        next_page: int,
    ) -> None:
        self._source = source
        self._limits = limits
        self._cancellation = cancellation
        self._header = header
        self._page_row_bytes = page_row_bytes
        self._next_page = next_page
        self._current: CurrentPage | None = None

    @classmethod
    def open(
        cls,
        source: RangedSource,
        limits: Limits,
        cancellation: Cancellation = NEVER_CANCEL,
    ) -> Hnc8Reader:
        """Open a cursor at the first page (hnc8.rs:360-364).

        `limits` are validated here; each image payload is bounded by
        `limits.max_allocation_bytes`.
        """
        return cls.open_starting_at(source, limits, cancellation, 1)

    @classmethod
    def probe_at_page(
        cls,
        source: RangedSource,
        limits: Limits,
        cancellation: Cancellation = NEVER_CANCEL,
        start_page: int = 1,
    ) -> Hnc8Reader:
        """Open a fresh diagnostic cursor at one page-index row (hnc8.rs:366-378).

        This deliberately skips earlier pages so that malformed pages can be
        inspected independently.  Full-document conversion must use `open`.
        """
        return cls.open_starting_at(source, limits, cancellation, start_page)

    @classmethod
    def open_starting_at(
        cls,
        source: RangedSource,
        limits: Limits,
        cancellation: Cancellation,
        start_page: int,
    ) -> Hnc8Reader:
        """The checks of `open_starting_at` (hnc8.rs:380-586), in the Rust order."""
        source_size = source.size()
        base = Location(None, 0, None, None)
        try:
            limits.validate()
        except Caj2pdfError as error:
            raise base.locate(error) from None
        if cancellation.is_cancelled():
            raise base.cancelled()
        if source_size > limits.max_input_bytes:
            raise base.limit("source bytes", limits.max_input_bytes, source_size)
        magic = read_fixed(source, limits, cancellation, 0, 4, base, "signature")
        variant: Variant
        index_start: int
        if magic == b"\xc8\x00\x00\x00":
            variant, count_offset, index_start = Variant.C8, 0x08, 0x50
        elif magic == b"HN\x00\x00":
            marker = read_fixed(source, limits, cancellation, 4, 4, base.at(4), "HN marker")
            if marker == b"\x90\x01\x00\x00":
                variant, count_offset, index_start = Variant.HN_A, 0x90, 0x15C
            elif marker == b"\xc8\x00\x00\x00":
                variant, count_offset, index_start = Variant.HN_B, 0x90, 0xD8
            else:
                raise base.at(4).unsupported("HN marker")
        else:
            raise base.unsupported("signature")
        loc = Location(variant, 0, None, None)
        count = read_fixed(
            source, limits, cancellation, count_offset, 4, loc.at(count_offset), "page count"
        )
        signed_count = signed32(count)
        if signed_count <= 0:
            raise loc.at(count_offset).malformed("page count: must be positive")
        page_count = signed_count
        if page_count > limits.max_pages:
            raise loc.at(count_offset).limit("pages", limits.max_pages, page_count)
        native_mode: int | None = None
        native_origin: tuple[int, int] | None = None
        if variant is not Variant.HN_A:
            offset = count_offset + 4
            mode = read_fixed(
                source, limits, cancellation, offset, 4, loc.at(offset), "native mode"
            )
            native_mode = int.from_bytes(mode, "little")
            offset = count_offset + 20
            origin = read_fixed(
                source,
                limits,
                cancellation,
                offset,
                4,
                loc.at(offset),
                "native coordinate origin",
            )
            native_origin = (
                int.from_bytes(origin[0:2], "little"),
                int.from_bytes(origin[2:4], "little"),
            )
        offset = count_offset + 24
        size = read_fixed(
            source, limits, cancellation, offset, 4, loc.at(offset), "page dimensions"
        )
        page_size: tuple[int, int] | None = (
            int.from_bytes(size[0:2], "little"),
            int.from_bytes(size[2:4], "little"),
        )
        if variant is Variant.HN_A:
            outline = read_fixed(
                source, limits, cancellation, 0x158, 4, loc.at(0x158), "outline count"
            )
            outline_count = nonnegative32(
                signed32(outline), loc.at(0x158), "outline count: negative signed value"
            )
            # The count is below 2^31, so the index starts below 2^42.
            index_start = index_start + outline_count * OUTLINE_RECORD_BYTES
        if variant is Variant.HN_B:
            marker = read_fixed(
                source,
                limits,
                cancellation,
                0x88,
                4,
                loc.at(0x88),
                "HN-B page-index layout",
            )
            layout = int.from_bytes(marker, "little")
            if layout == 0:
                page_row_bytes = COMPACT_PAGE_ROW_BYTES
            elif layout == 0xC8:
                page_row_bytes = PAGE_ROW_BYTES
            else:
                raise loc.at(0x88).unsupported("HN-B page-index layout")
        else:
            page_row_bytes = PAGE_ROW_BYTES
        index_length = page_count * page_row_bytes
        page_index = checked_span(
            source.size(), index_start, index_length, loc.at(index_start), "page index"
        )
        # `start_page` is a u32 in Rust, so a negative or wider value cannot reach
        # this check; here every value outside 1..=page_count is the same error.
        if start_page < 1 or start_page > page_count:
            raise loc.at(index_start).malformed("page number: outside declared page index")
        header = Header(
            variant, native_mode, native_origin, page_size, page_count, page_index
        )
        return cls(
            source,
            limits,
            cancellation,
            header=header,
            page_row_bytes=page_row_bytes,
            next_page=start_page,
        )

    @property
    def source(self) -> RangedSource:
        """The underlying source, for callers that read payloads (`source_mut`, hnc8.rs:592-594)."""
        return self._source

    @property
    def header(self) -> Header:
        """The parsed header (hnc8.rs:588-590)."""
        return self._header

    @property
    def page_row_bytes(self) -> int:
        """Bytes of one page-index row: 20, or 12 for the compact HN-B layout.

        `page_row_bytes`, structure.rs:78-80.
        """
        return self._page_row_bytes

    @property
    def limits(self) -> Limits:
        """The limits the reader was opened with.

        Rust has no accessor: the sibling modules of `hnc8` read the private
        field directly.  The port's sibling modules use this property.
        """
        return self._limits

    @property
    def cancellation(self) -> Cancellation:
        """The cancellation signal the reader was opened with (see `limits`)."""
        return self._cancellation

    @property
    def current_page(self) -> CurrentPage | None:
        """The cursor state after the last successful `next_page`: the page, the next
        one-based image number and the offset of its descriptor; `None` before the
        first page (see `limits`)."""
        return self._current

    def next_page(self) -> PageRecord | None:
        """Read the row at the next page; `None` past the last page (hnc8.rs:596-686)."""
        loc = Location(
            self._header.variant,
            self._header.page_index.offset,
            self._next_page,
            None,
        )
        current = self._current
        if current is not None and current.next_image <= current.page.image_count:
            raise replace(
                loc,
                page=current.page.page_number,
                image=current.next_image,
                offset=current.next_descriptor,
            ).malformed("page has unread image records")
        if self._next_page > self._header.page_count:
            return None
        if self._cancellation.is_cancelled():
            raise loc.cancelled()
        page_number = self._next_page
        row_offset = self._header.page_index.offset + (page_number - 1) * self._page_row_bytes
        loc = loc.at(row_offset)
        # A 20-byte zeroed buffer: a compact row leaves +12..+20 as padding.
        row = bytearray(PAGE_ROW_BYTES)
        row[: self._page_row_bytes] = read_fixed(
            self._source,
            self._limits,
            self._cancellation,
            row_offset,
            self._page_row_bytes,
            loc,
            "page row",
        )
        text_offset = nonnegative32(signed32(row[0:4]), loc, "text offset: negative signed value")
        text_length = nonnegative32(
            signed32(row[4:8]),
            loc.at(row_offset + 4),
            "text length: negative signed value",
        )
        text = checked_span(
            self._source.size(), text_offset, text_length, loc.at(row_offset), "text span"
        )
        if self._page_row_bytes == COMPACT_PAGE_ROW_BYTES:
            if text.offset < self._header.page_index.checked_end():
                raise loc.malformed("text span: overlaps protected container index")
            if int.from_bytes(row[8:12], "little") != 0:
                raise loc.at(row_offset + 8).unsupported("compact HN-B third word")
        signed_images = signed16(bytes(row[8:10]))
        if signed_images < 0:
            raise loc.at(row_offset + 8).malformed("image count: negative signed value")
        image_count = signed_images
        unknown = bytes(row[10:20])
        page = PageRecord(page_number, row_offset, text, image_count, unknown)
        self._current = CurrentPage(page, 1, text.checked_end())
        self._next_page += 1
        return page

    def next_image(self) -> ImageRecord | None:
        """Read the next image descriptor of the current page; `None` when exhausted
        (hnc8.rs:688-797)."""
        current = self._current
        loc = Location(
            self._header.variant,
            self._header.page_index.offset,
            None if current is None else current.page.page_number,
            None if current is None else current.next_image,
        )
        if current is None:
            raise loc.malformed("no current page")
        if current.next_image > current.page.image_count:
            return None
        if self._cancellation.is_cancelled():
            raise loc.cancelled()
        descriptor_offset = current.next_descriptor
        loc = loc.at(descriptor_offset)
        descriptor = checked_span(
            self._source.size(),
            descriptor_offset,
            IMAGE_RECORD_BYTES,
            loc,
            "image descriptor",
        )
        if overlaps_protected(descriptor, self._header.page_index.checked_end()):
            raise loc.malformed("image descriptor: overlaps header or page index")
        record_bytes = read_fixed(
            self._source,
            self._limits,
            self._cancellation,
            descriptor_offset,
            IMAGE_RECORD_BYTES,
            loc,
            "image descriptor",
        )
        signed_type = signed32(record_bytes[0:4])
        if signed_type < 0:
            raise loc.malformed("image type: negative signed value")
        if signed_type > MAX_RECORD_TYPE:
            raise loc.unsupported("image type")
        payload_offset = nonnegative32(
            signed32(record_bytes[4:8]),
            loc.at(descriptor_offset + 4),
            "image offset: negative signed value",
        )
        payload_length = nonnegative32(
            signed32(record_bytes[8:12]),
            loc.at(descriptor_offset + 8),
            "image length: negative signed value",
        )
        if payload_length == 0:
            raise loc.at(descriptor_offset + 8).malformed("image length: zero-length payload")
        payload = checked_span(
            self._source.size(),
            payload_offset,
            payload_length,
            loc.at(descriptor_offset + 4),
            "image payload",
        )
        if payload_length > self._limits.max_allocation_bytes:
            raise loc.at(descriptor_offset + 8).limit(
                "image span bytes", self._limits.max_allocation_bytes, payload_length
            )
        if payload.offset < descriptor.checked_end():
            raise loc.at(descriptor_offset + 4).malformed(
                "image offset: payload overlaps descriptor or chain regresses"
            )
        # The payload starts at or after the descriptor's end, and the
        # descriptor was checked to start after the protected header and
        # page index (hnc8.rs:773-782).
        assert not overlaps_protected(payload, self._header.page_index.checked_end())
        record = ImageRecord(
            current.page.page_number,
            current.next_image,
            descriptor_offset,
            signed_type,
            payload,
        )
        self._current = CurrentPage(current.page, current.next_image + 1, payload.checked_end())
        return record


__all__ = [
    "COMPACT_PAGE_ROW_BYTES",
    "IMAGE_RECORD_BYTES",
    "MAX_RECORD_TYPE",
    "OUTLINE_RECORD_BYTES",
    "PAGE_ROW_BYTES",
    "SPAN_BOUND",
    "CurrentPage",
    "Header",
    "Hnc8Reader",
    "ImageRecord",
    "Location",
    "PageRecord",
    "Span",
    "Variant",
    "checked_span",
    "nonnegative32",
    "overlaps_protected",
    "read_fixed",
    "signed16",
    "signed32",
]
