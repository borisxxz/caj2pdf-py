"""Streaming PDF 1.7 document builder: images, 256-ary page tree, outlines and Info.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/pdf/document.rs` (MIT licence).
"""

from __future__ import annotations

import math
import re
import zlib
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import Enum, auto

from ..bookmarks import Bookmark, BookmarkVisitor
from ..error import U64_MAX, invalid, limit, truncated
from ..iosrc import (
    NEVER_CANCEL,
    ByteCounter,
    ByteSink,
    Cancellation,
    CountingSource,
    RangedSource,
    read_exact_at,
)
from ..limits import Limits
from .document_links import LinkAnnotation
from .document_text import (
    MAX_PAGE_FONTS,
    ContentPageWriter,
    Deflate,
    FontObject,
    PendingFont,
    embed_font_with_embedding,
    ensure_fonts_embedded,
    register_font,
)
from .font import FontEmbedding, OpenTypeFont
from .outline import BookmarkView, OutlineBuilder, write_utf16be_hex_string
from .types import MAX_PDF_INTEGER, ObjectId
from .writer import PdfWriter

PAGE_TREE_FANOUT = 256
MAX_TREE_PAGES = PAGE_TREE_FANOUT**3  # 16,777,216
MAX_PAGE_IMAGE_PLACEMENTS = 8192

DEFLATE_RESERVATION_BYTES = 512 * 1024
DEFLATE_CHUNK_BYTES = 16 * 1024

MIN_PAGE_POINTS = 0.000_001
MAX_PAGE_POINTS = 14_400.0

_PAGE_ID_SLOT_BYTES = 4
"""Rust `size_of::<ObjectId>()` in `page_ids: Vec<ObjectId>` (`document.rs:775-782`)."""

_INFO_KEY_RE = re.compile(r"[A-Za-z0-9_]+\Z")


@dataclass(frozen=True)
class PageSpec:
    """Page `/MediaBox` dimensions in PDF points (`document.rs:42-45`)."""

    width_points: float
    height_points: float


class ImageEncoding(Enum):
    """Pixel and filter encoding of an 8-bit image stream (`document.rs:52-57`)."""

    GRAY8 = auto()
    RGB8 = auto()
    JPEG_GRAY8 = auto()
    JPEG_RGB8 = auto()


@dataclass(frozen=True)
class ImageSpec:
    """Geometry and encoding of a raw or DCT-encoded image (`document.rs:61-65`)."""

    pixel_width: int
    pixel_height: int
    encoding: ImageEncoding

    def validate(self, byte_length: int) -> None:
        if self.pixel_width <= 0 or self.pixel_height <= 0:
            raise invalid("image width and height must be nonzero")
        if self.pixel_width > MAX_PDF_INTEGER:
            raise limit("PDF image width", MAX_PDF_INTEGER, self.pixel_width)
        if self.pixel_height > MAX_PDF_INTEGER:
            raise limit("PDF image height", MAX_PDF_INTEGER, self.pixel_height)
        if self.encoding in (ImageEncoding.GRAY8, ImageEncoding.RGB8):
            components = 1 if self.encoding is ImageEncoding.GRAY8 else 3
            expected = self.pixel_width * self.pixel_height * components
            if expected > U64_MAX:
                raise invalid("raw image byte count overflows")
            if byte_length != expected:
                raise invalid("raw image byte count does not match dimensions")
        else:
            if byte_length <= 0:
                raise invalid("JPEG image stream must not be empty")

    def dictionary_entries(self) -> bytes:
        color_space = (
            "DeviceGray"
            if self.encoding in (ImageEncoding.GRAY8, ImageEncoding.JPEG_GRAY8)
            else "DeviceRGB"
        )
        lines = [
            "/Type /XObject",
            "/Subtype /Image",
            f"/Width {self.pixel_width}",
            f"/Height {self.pixel_height}",
            f"/ColorSpace /{color_space}",
            "/BitsPerComponent 8",
        ]
        if self.encoding in (ImageEncoding.JPEG_GRAY8, ImageEncoding.JPEG_RGB8):
            lines.append("/Filter /DCTDecode")
            if self.encoding is ImageEncoding.JPEG_RGB8:
                lines.append("/DecodeParms << /ColorTransform 1 >>")
        return ("\n".join(lines) + "\n").encode("ascii")


@dataclass(frozen=True)
class BilevelImageSpec:
    """Geometry of a 1-bit row-streamed image (`document.rs:87-91`)."""

    pixel_width: int
    pixel_height: int
    row_stride: int

    def validate(self) -> tuple[int, int]:
        """Validate geometry and return `(visible_row_bytes, total_input_bytes)`."""
        if self.pixel_width <= 0 or self.pixel_height <= 0:
            raise invalid("image width and height must be nonzero")
        if self.pixel_width > MAX_PDF_INTEGER:
            raise limit("PDF image width", MAX_PDF_INTEGER, self.pixel_width)
        if self.pixel_height > MAX_PDF_INTEGER:
            raise limit("PDF image height", MAX_PDF_INTEGER, self.pixel_height)
        visible = (self.pixel_width + 7) // 8
        if self.row_stride < visible:
            raise invalid("bilevel row stride is shorter than the packed row")
        uncompressed = visible * self.pixel_height
        if uncompressed > MAX_PDF_INTEGER:
            raise limit("PDF image stream bytes", MAX_PDF_INTEGER, uncompressed)
        total_input = self.row_stride * self.pixel_height
        if total_input > U64_MAX:
            raise invalid("bilevel input byte count overflows")
        return visible, total_input


@dataclass(frozen=True)
class ImageObject:
    """Opaque handle to an emitted `/Image` XObject (`document.rs:99-102`)."""

    _object: ObjectId
    _bilevel: bool = False

    @property
    def object_id(self) -> ObjectId:
        return self._object

    @property
    def is_bilevel(self) -> bool:
        return self._bilevel


@dataclass(frozen=True)
class ImagePlacement:
    """One placed XObject draw with explicit 6-element PDF CTM (`document.rs:114-117`)."""

    image: ImageObject
    transform: tuple[float, float, float, float, float, float]


@dataclass
class PdfWriteSummary:
    """Byte, page and bookmark counts produced by `PdfDocument.finish*`."""

    input_bytes_read: int
    output_bytes_written: int
    pages_converted: int
    substituted_glyphs: int = 0
    bookmarks_written: int = 0


def format_page_dimension(value: float) -> str:
    """Validate and format a `/MediaBox` dimension (`pdf_page_number`, `document.rs:1086-1093`)."""
    if not math.isfinite(value) or not (MIN_PAGE_POINTS <= value <= MAX_PAGE_POINTS):
        raise invalid("page dimension must be finite and within 0.000001..=14400 points")
    return f"{value:.6f}"


def _expand_scientific_repr(raw: str) -> str:
    """Convert Python `repr(float)` scientific notation into an exact exponent-free decimal."""
    sign = ""
    body = raw
    if body.startswith("-"):
        sign = "-"
        body = body[1:]
    elif body.startswith("+"):
        body = body[1:]
    mantissa, _, exp_text = body.lower().partition("e")
    exp = int(exp_text)
    int_part, dot, frac_part = mantissa.partition(".")
    digits = int_part + frac_part
    decimal_pos = len(int_part) + exp
    if decimal_pos <= 0:
        return f"{sign}0.{'0' * (-decimal_pos)}{digits}"
    if decimal_pos >= len(digits):
        return f"{sign}{digits}{'0' * (decimal_pos - len(digits))}"
    return f"{sign}{digits[:decimal_pos]}.{digits[decimal_pos:]}"


def format_decimal(raw_val: float) -> str:
    """Format one PDF content/descriptor float without exponent or trailing `.0`."""
    val = float(raw_val)
    if val == 0.0:
        return "0"
    rep = repr(val)
    if "e" in rep or "E" in rep:
        return _expand_scientific_repr(rep)
    if rep.endswith(".0"):
        return rep[:-2]
    return rep


def format_decimals(values: Sequence[float]) -> str:
    """Validate and format space-separated PDF floats (`decimals`, `document.rs:1098-1112`)."""
    tokens: list[str] = []
    for raw_val in values:
        val = float(raw_val)
        if not math.isfinite(val) or abs(val) > float(MAX_PDF_INTEGER):
            raise invalid(
                "PDF matrix components must be finite with magnitude at most 2147483647"
            )
        tokens.append(format_decimal(val))
    return " ".join(tokens)


def format_matrix_decimals(
    matrix: tuple[float, float, float, float, float, float],
) -> str:
    """Format 6 affine CTM floats without exponents (`decimals`, `document.rs:1098-1112`)."""
    if len(matrix) != 6:
        raise invalid("PDF matrix must contain 6 components")
    return format_decimals(matrix)


class BilevelImageWriter:
    """Row-streaming Flate-compressed 1-bit `/Image` XObject writer (`document.rs:149-328`)."""

    def __init__(
        self,
        writer: PdfWriter,
        object_id: ObjectId,
        spec: BilevelImageSpec,
        visible_bytes: int,
        total_input: int,
    ) -> None:
        self._writer = writer
        self._object_id = object_id
        self._stride = spec.row_stride
        self._visible = visible_bytes
        self._remaining = total_input
        self._column = 0
        self._failed = False
        self._chunk_limit = max(1, min(writer.limits.io_chunk_bytes, DEFLATE_CHUNK_BYTES))
        self._compressor = zlib.compressobj(
            zlib.Z_DEFAULT_COMPRESSION, zlib.DEFLATED, zlib.MAX_WBITS
        )

    def write(self, data: bytes | bytearray | memoryview, /) -> int:
        view = memoryview(data).cast("B")
        total = len(view)
        if self._failed:
            raise invalid("bilevel image cannot continue after compression or output failure")
        if total > self._remaining:
            raise invalid("bilevel image rows exceed the declared height")
        if total == 0:
            return 0

        done = 0
        while done < total:
            row_left = self._stride - self._column
            count = min(row_left, total - done)
            kept = min(count, max(0, self._visible - self._column))
            # Even when `kept == 0` (DIB stride padding), `_encode` checks health & cancellation.
            self._encode(view[done : done + kept], finish=False)
            self._column = (self._column + count) % self._stride
            self._remaining -= count
            done += count
        return total

    def flush(self) -> None:
        return None

    def finish(self) -> ImageObject:
        if self._failed:
            raise invalid("bilevel image cannot continue after compression or output failure")
        if self._remaining != 0:
            self._failed = True
            raise invalid("bilevel image ended before its declared height")
        self._encode(b"", finish=True)
        self._writer.end_stream()
        return ImageObject(self._object_id, _bilevel=True)

    def _encode(self, data: bytes | memoryview, *, finish: bool) -> None:
        if self._failed:
            raise invalid("bilevel image cannot continue after compression or output failure")
        self._failed = True
        try:
            # Always probe stream health & cancellation (`Zlib::write`, `document.rs:197`).
            self._writer.write_stream_bytes(b"")
            view = memoryview(data).cast("B")
            for offset in range(0, len(view), DEFLATE_CHUNK_BYTES):
                piece = bytes(view[offset : offset + DEFLATE_CHUNK_BYTES])
                compressed = self._compressor.compress(piece)
                self._drain_compressed(compressed)
            if finish:
                flushed = self._compressor.flush(zlib.Z_FINISH)
                self._drain_compressed(flushed)
        except Exception:
            raise
        else:
            self._failed = False

    def _drain_compressed(self, compressed: bytes) -> None:
        if not compressed:
            return
        for offset in range(0, len(compressed), self._chunk_limit):
            self._writer.write_stream_bytes(compressed[offset : offset + self._chunk_limit])


@dataclass
class _PageTreeNode:
    obj_id: ObjectId
    parent_id: ObjectId
    children: list[ObjectId] = field(default_factory=list)
    page_count: int = 0


class PdfDocument(BookmarkVisitor):
    """High-level forward-only PDF 1.7 document writer (`document.rs:339-757`)."""

    def __init__(
        self,
        sink: ByteSink,
        limits: Limits | None = None,
        cancellation: Cancellation = NEVER_CANCEL,
    ) -> None:
        self._writer = PdfWriter(sink, limits, cancellation)
        self._catalog_id = self._writer.reserve_object()  # 1
        self._pages_root_id = self._writer.reserve_object()  # 2
        self._root_children: list[ObjectId] = []
        self._middle: _PageTreeNode | None = None
        self._leaf: _PageTreeNode | None = None
        self._page_ids: list[ObjectId] = []
        self._page_ids_capacity: int = 0
        self._pages_written: int = 0
        self._substituted_glyphs: int = 0
        self._outline = OutlineBuilder()
        self._input_bytes_read = ByteCounter(0)
        self._fonts: list[PendingFont] = []
        self._to_unicode: ObjectId | None = None
        self._deflate: Deflate | None = None
        self._image_page_failed = False

    @property
    def pages_written(self) -> int:
        return self._pages_written

    @property
    def input_bytes_read(self) -> int:
        return self._input_bytes_read.value

    def _ensure_intact(self) -> None:
        if self._image_page_failed:
            raise invalid("PDF document cannot continue after a failed image or page operation")

    # --- Image XObjects ---

    def add_image(
        self,
        source: RangedSource,
        offset: int,
        length: int,
        spec: ImageSpec,
    ) -> ImageObject:
        """Stream a raw or DCT/JPEG image from `source` (`document.rs:445-474`)."""
        self._ensure_intact()
        spec.validate(length)
        self._validate_image_range(source, offset, length)
        self._writer.limits.check_input_size(self._input_bytes_read.value + length)
        self._writer.ensure_idle()
        self._writer.prepare_objects(2)

        self._image_page_failed = True
        img_obj = self._emit_image_xobject(source, offset, length, spec)
        self._image_page_failed = False
        return img_obj

    def begin_bilevel_image(self, spec: BilevelImageSpec) -> BilevelImageWriter:
        """Open a streaming Flate-encoded 1-bit `/Image` XObject (`document.rs:483-508`)."""
        self._ensure_intact()
        visible, total_input = spec.validate()
        self._writer.ensure_idle()
        self._writer.limits.check_allocation(DEFLATE_RESERVATION_BYTES)
        self._writer.prepare_objects(2)

        image_id = self._writer.reserve_object()
        length_id = self._writer.reserve_object()
        entries = (
            f"/Type /XObject\n/Subtype /Image\n/Width {spec.pixel_width}\n"
            f"/Height {spec.pixel_height}\n/ColorSpace /DeviceGray\n"
            f"/BitsPerComponent 1\n/Decode [1 0]\n/Filter /FlateDecode\n"
        ).encode("ascii")
        self._writer.begin_stream(image_id, length_id, entries)
        return BilevelImageWriter(self._writer, image_id, spec, visible, total_input)

    # --- Pages ---

    def add_image_page(
        self,
        source: RangedSource,
        offset: int,
        length: int,
        page: PageSpec,
        image: ImageSpec,
    ) -> int:
        """Emit one image XObject and a full-page `/Page` drawing it (`document.rs:399-431`)."""
        self._ensure_intact()
        w_str = format_page_dimension(page.width_points)
        h_str = format_page_dimension(page.height_points)
        image.validate(length)
        self._validate_image_range(source, offset, length)
        self._writer.limits.check_input_size(self._input_bytes_read.value + length)
        self._check_next_page()
        self._reserve_page_index_slot()
        self._prepare_page_objects(extra_objects=2)

        self._image_page_failed = True
        self._ensure_leaf()
        img_obj = self._emit_image_xobject(source, offset, length, image)
        content = f"q\n{w_str} 0 0 {h_str} 0 0 cm\n/Im0 Do\nQ\n".encode("ascii")
        page_id = self._emit_page(w_str, h_str, [img_obj], content)
        index = self._register_page(page_id)
        self._image_page_failed = False
        return index

    def add_page(self, page: PageSpec, images: Sequence[ImageObject]) -> int:
        """Emit a `/Page` scaling every image in `images` across the full MediaBox."""
        self._ensure_intact()
        if not images:
            raise invalid("PDF page requires at least one image")
        if len(images) > MAX_PAGE_IMAGE_PLACEMENTS:
            raise limit("PDF image placements per page", MAX_PAGE_IMAGE_PLACEMENTS, len(images))
        w_str = format_page_dimension(page.width_points)
        h_str = format_page_dimension(page.height_points)
        self._check_next_page()
        self._reserve_page_index_slot()
        self._prepare_page_objects(extra_objects=0)

        self._image_page_failed = True
        self._ensure_leaf()
        lines = [
            f"q\n{w_str} 0 0 {h_str} 0 0 cm\n/Im{idx} Do\nQ\n"
            for idx in range(len(images))
        ]
        page_id = self._emit_page(w_str, h_str, images, "".join(lines).encode("ascii"))
        index = self._register_page(page_id)
        self._image_page_failed = False
        return index

    def add_placed_page(
        self, page: PageSpec, placements: Sequence[ImagePlacement]
    ) -> int:
        """Emit a `/Page` drawing `placements` with explicit affine CTMs (`document.rs:542-572`)."""
        self._ensure_intact()
        if not placements:
            raise invalid("PDF page requires at least one image")
        if len(placements) > MAX_PAGE_IMAGE_PLACEMENTS:
            raise limit(
                "PDF image placements per page",
                MAX_PAGE_IMAGE_PLACEMENTS,
                len(placements),
            )
        w_str = format_page_dimension(page.width_points)
        h_str = format_page_dimension(page.height_points)
        formatted_ctms = [format_matrix_decimals(p.transform) for p in placements]
        self._check_next_page()
        self._reserve_page_index_slot()
        self._prepare_page_objects(extra_objects=0)

        self._image_page_failed = True
        self._ensure_leaf()
        lines = [
            f"q\n{ctm} cm\n/Im{idx} Do\nQ\n"
            for idx, ctm in enumerate(formatted_ctms)
        ]
        images = [p.image for p in placements]
        page_id = self._emit_page(w_str, h_str, images, "".join(lines).encode("ascii"))
        index = self._register_page(page_id)
        self._image_page_failed = False
        return index

    def add_blank_page(self, page: PageSpec) -> int:
        """Emit a `/Page` with an empty content stream (used when a page has zero images)."""
        self._ensure_intact()
        w_str = format_page_dimension(page.width_points)
        h_str = format_page_dimension(page.height_points)
        self._check_next_page()
        self._reserve_page_index_slot()
        self._prepare_page_objects(extra_objects=0)

        self._image_page_failed = True
        self._ensure_leaf()
        page_id = self._emit_page(w_str, h_str, [], b"")
        index = self._register_page(page_id)
        self._image_page_failed = False
        return index

    # --- Fonts & Mixed Content Pages ---

    def add_font(self, font: OpenTypeFont) -> FontObject:
        """Register a BMP Unicode-CID OpenType font (`document/text.rs:168-170`)."""
        return register_font(self, font, mapped=False)

    def add_mapped_font(self, font: OpenTypeFont) -> FontObject:
        """Register an explicitly `(glyph, text)`-mapped font (`document/text.rs:179-184`)."""
        return register_font(self, font, mapped=True)

    def embed_font(self, handle: FontObject, font: OpenTypeFont) -> None:
        """Embed a subset of glyphs drawn with `handle` (`document/text.rs:273-279`)."""
        self.embed_font_with_embedding(handle, font, FontEmbedding.SUBSET)

    def embed_font_with_embedding(
        self,
        handle: FontObject,
        font: OpenTypeFont,
        embedding: FontEmbedding,
    ) -> None:
        """Embed `handle` as a subset or complete TrueType program."""
        embed_font_with_embedding(self, handle, font, embedding)

    def begin_content_page(
        self,
        page: PageSpec,
        fonts: Sequence[FontObject],
        images: Sequence[ImageObject],
    ) -> ContentPageWriter:
        """Open an incrementally drawn mixed-content page (`document/text.rs:486-528`)."""
        self._ensure_intact()
        self._writer.ensure_idle()
        w_str = format_page_dimension(page.width_points)
        h_str = format_page_dimension(page.height_points)
        if len(fonts) > MAX_PAGE_FONTS or len(images) > MAX_PAGE_IMAGE_PLACEMENTS:
            raise invalid("too many resources for a PDF content page")
        for font in fonts:
            if self._get_pending_font(font).embedded:
                raise invalid("PDF font subset is already embedded")
        self._check_next_page()
        deflate = self._take_deflate()
        self._reserve_page_index_slot()
        self._prepare_page_objects(extra_objects=0)
        self._image_page_failed = True
        self._ensure_leaf()
        content_id = self._writer.reserve_object()
        length_id = self._writer.reserve_object()
        page_id = self._writer.reserve_object()
        self._writer.begin_stream(content_id, length_id, b"/Filter /FlateDecode")
        return ContentPageWriter(
            self, fonts, images, w_str, h_str, content_id, page_id, deflate
        )

    def _get_pending_font(self, handle: FontObject) -> PendingFont:
        if handle.slot < 0 or handle.slot >= len(self._fonts):
            raise invalid("PDF font was not added to this document")
        pending = self._fonts[handle.slot]
        if pending.ids[4] != handle.object_id:
            raise invalid("PDF font was not added to this document")
        return pending

    def _take_deflate(self) -> Deflate:
        if self._deflate is not None:
            deflate = self._deflate
            self._deflate = None
            return deflate
        return Deflate(self._writer.limits)

    # --- Bookmarks ---

    def add_bookmark(self, bookmark: Bookmark) -> None:
        self.add_bookmark_with_view(bookmark, BookmarkView.FIT)

    def add_bookmark_with_view(self, bookmark: Bookmark, view: BookmarkView) -> None:
        self._ensure_intact()
        self._outline.ensure_intact()
        if bookmark.page_index < 0 or bookmark.page_index >= len(self._page_ids):
            raise invalid("bookmark destination page has not been emitted")
        self._writer.limits.check_bookmarks(self._outline.written + 1)
        page_id = self._page_ids[bookmark.page_index]
        self._outline.add(self._writer, bookmark, page_id, view)

    def visit(self, bookmark: Bookmark) -> None:
        self.add_bookmark(bookmark)

    # --- Finish ---

    def finish(self) -> PdfWriteSummary:
        return self.finish_with_info(())

    def finish_with_info(
        self, info: Sequence[tuple[str, str | None]]
    ) -> PdfWriteSummary:
        """Finalize `/Pages`, `/Outlines`, `/Catalog`, optional `/Info`, and `xref`."""
        for key, _ in info:
            if not key or _INFO_KEY_RE.fullmatch(key) is None:
                raise invalid("PDF Info key must be a plain ASCII name")
        self._ensure_intact()
        self._outline.ensure_intact()
        self._writer.ensure_idle()
        ensure_fonts_embedded(self._fonts)
        if self._pages_written == 0:
            raise invalid("PDF document requires at least one page")

        self._image_page_failed = True
        self._close_page_tree()
        outline_root = self._outline.finish(self._writer)

        if outline_root is None:
            catalog_body = (
                f"<< /Type /Catalog /Pages {self._pages_root_id.number} 0 R >>"
            ).encode("ascii")
        else:
            catalog_body = (
                f"<< /Type /Catalog /Pages {self._pages_root_id.number} 0 R "
                f"/Outlines {outline_root.number} 0 R /PageMode /UseOutlines >>"
            ).encode("ascii")
        self._writer.write_object(self._catalog_id, catalog_body)

        present_info = [(k, v) for k, v in info if v is not None]
        info_id: ObjectId | None = None
        if present_info:
            info_id = self._writer.reserve_object()
            self._writer.begin_object(info_id)
            self._writer.write_bytes(b"<<")
            for key, val in present_info:
                assert val is not None
                self._writer.write_bytes(f" /{key} ".encode("ascii"))
                write_utf16be_hex_string(self._writer, val)
            self._writer.write_bytes(b" >>")
            self._writer.end_object()

        total_bytes = self._writer.finish_with_info(self._catalog_id, info_id)
        self._image_page_failed = False
        return PdfWriteSummary(
            input_bytes_read=self._input_bytes_read.value,
            output_bytes_written=total_bytes,
            pages_converted=self._pages_written,
            substituted_glyphs=self._substituted_glyphs,
            bookmarks_written=self._outline.written,
        )

    # --- Internal Helpers ---

    def _validate_image_range(self, source: RangedSource, offset: int, length: int) -> None:
        size = source.size()
        self._writer.limits.check_input_size(size)
        if length < 0:
            raise invalid("image stream length must be non-negative")
        if length > MAX_PDF_INTEGER:
            raise limit("PDF image stream bytes", MAX_PDF_INTEGER, length)
        if offset < 0 or offset > size:
            raise invalid("image range starts beyond source size")
        if length > size - offset:
            raise truncated(offset, length, size - offset)
        if self._input_bytes_read.value + length > U64_MAX:
            raise invalid("image input byte count overflows")

    def _emit_image_xobject(
        self,
        source: RangedSource,
        offset: int,
        length: int,
        spec: ImageSpec,
    ) -> ImageObject:
        image_id = self._writer.reserve_object()
        length_id = self._writer.reserve_object()
        self._writer.begin_stream(image_id, length_id, spec.dictionary_entries())
        self._copy_resource(source, offset, length)
        self._writer.end_stream()
        return ImageObject(image_id, _bilevel=False)

    def _copy_resource(self, source: RangedSource, offset: int, length: int) -> None:
        if length == 0:
            return
        chunk_cap = min(length, self._writer.limits.io_chunk_bytes)
        self._writer.limits.check_allocation(chunk_cap)
        counted = CountingSource(source, self._input_bytes_read).rejecting_overread(
            "image source reported more bytes than requested"
        )
        done = 0
        while done < length:
            step = min(length - done, chunk_cap)
            chunk = read_exact_at(
                counted,
                offset + done,
                step,
                self._writer.limits,
                self._writer.cancellation,
            )
            self._writer.write_stream_bytes(chunk)
            done += step

    def _check_next_page(self) -> None:
        attempted = self._pages_written + 1
        self._writer.limits.check_pages(attempted)
        if attempted > MAX_TREE_PAGES:
            raise limit("PDF page-tree capacity", MAX_TREE_PAGES, attempted)

    def _reserve_page_index_slot(self) -> None:
        next_len = len(self._page_ids) + 1
        if next_len <= self._page_ids_capacity:
            return
        max_cap = min(
            self._writer.limits.max_pages,
            MAX_TREE_PAGES,
            self._writer.limits.max_allocation_bytes // _PAGE_ID_SLOT_BYTES,
        )
        grown = 4 if self._page_ids_capacity == 0 else self._page_ids_capacity * 2
        next_cap = max(min(grown, max_cap), next_len)
        self._writer.limits.check_allocation(next_cap * _PAGE_ID_SLOT_BYTES)
        self._page_ids_capacity = next_cap

    def _prepare_page_objects(self, *, extra_objects: int) -> None:
        self._writer.ensure_idle()
        new_leaf = self._leaf is None or len(self._leaf.children) == PAGE_TREE_FANOUT
        new_middle = new_leaf and (
            self._middle is None or len(self._middle.children) == PAGE_TREE_FANOUT
        )
        needed = 3 + extra_objects + (1 if new_leaf else 0) + (1 if new_middle else 0)
        self._writer.prepare_objects(needed)

    def _ensure_leaf(self) -> None:
        if self._leaf is not None and len(self._leaf.children) < PAGE_TREE_FANOUT:
            return
        if self._leaf is not None:
            old_leaf = self._leaf
            self._leaf = None
            self._emit_page_node(old_leaf)
        if self._middle is None or len(self._middle.children) == PAGE_TREE_FANOUT:
            if self._middle is not None:
                old_middle = self._middle
                self._middle = None
                self._emit_page_node(old_middle)
                self._root_children.append(old_middle.obj_id)
            mid_id = self._writer.reserve_object()
            self._middle = _PageTreeNode(obj_id=mid_id, parent_id=self._pages_root_id)
        leaf_id = self._writer.reserve_object()
        self._middle.children.append(leaf_id)
        self._leaf = _PageTreeNode(obj_id=leaf_id, parent_id=self._middle.obj_id)

    def _register_page(self, page_id: ObjectId) -> int:
        assert self._leaf is not None and self._middle is not None
        self._leaf.children.append(page_id)
        self._leaf.page_count += 1
        self._middle.page_count += 1
        idx = self._pages_written
        self._pages_written += 1
        self._page_ids.append(page_id)
        return idx

    def _emit_page(
        self,
        width_str: str,
        height_str: str,
        images: Sequence[ImageObject],
        content_bytes: bytes,
    ) -> ObjectId:
        assert self._leaf is not None
        content_id = self._writer.reserve_object()
        content_len_id = self._writer.reserve_object()
        page_id = self._writer.reserve_object()

        self._writer.begin_stream(content_id, content_len_id, b"")
        if content_bytes:
            self._writer.write_stream_bytes(content_bytes)
        self._writer.end_stream()

        if images:
            xobjects = "".join(
                f" /Im{idx} {img.object_id.number} 0 R"
                for idx, img in enumerate(images)
            )
            resources = f"/Resources << /XObject <<{xobjects} >> >>"
        else:
            resources = "/Resources << >>"

        body = (
            f"<< /Type /Page /Parent {self._leaf.obj_id.number} 0 R "
            f"/MediaBox [0 0 {width_str} {height_str}] {resources} "
            f"/Contents {content_id.number} 0 R >>"
        ).encode("ascii")
        self._writer.write_object(page_id, body)
        return page_id

    def _emit_page_node(self, node: _PageTreeNode) -> None:
        kids = " ".join(f"{child.number} 0 R" for child in node.children)
        kids_array = f"[ {kids} ]" if kids else "[]"
        body = (
            f"<< /Type /Pages /Parent {node.parent_id.number} 0 R "
            f"/Count {node.page_count} /Kids {kids_array} >>"
        ).encode("ascii")
        self._writer.write_object(node.obj_id, body)

    def _close_page_tree(self) -> None:
        if self._leaf is not None:
            old_leaf = self._leaf
            self._leaf = None
            self._emit_page_node(old_leaf)
        if self._middle is not None:
            old_middle = self._middle
            self._middle = None
            self._emit_page_node(old_middle)
            self._root_children.append(old_middle.obj_id)
        kids = " ".join(f"{child.number} 0 R" for child in self._root_children)
        kids_array = f"[ {kids} ]" if kids else "[]"
        body = (
            f"<< /Type /Pages /Count {self._pages_written} /Kids {kids_array} >>"
        ).encode("ascii")
        self._writer.write_object(self._pages_root_id, body)


__all__ = [
    "DEFLATE_CHUNK_BYTES",
    "DEFLATE_RESERVATION_BYTES",
    "MAX_PAGE_FONTS",
    "MAX_PAGE_IMAGE_PLACEMENTS",
    "MAX_TREE_PAGES",
    "PAGE_TREE_FANOUT",
    "BilevelImageSpec",
    "BilevelImageWriter",
    "ContentPageWriter",
    "FontObject",
    "ImageEncoding",
    "ImageObject",
    "ImagePlacement",
    "ImageSpec",
    "LinkAnnotation",
    "PageSpec",
    "PdfDocument",
    "PdfWriteSummary",
    "format_decimal",
    "format_decimals",
    "format_matrix_decimals",
    "format_page_dimension",
]
