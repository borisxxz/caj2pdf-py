"""Bounded composition of ITU-T T.88 arithmetic text-region instance bitmaps.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/jbig2/text_composer.rs`
(MIT licence).  Uses exact row-level big-endian bit-shift blits for speed while
preserving bit-for-bit parity across all four `SymbolCombination` operators and
trailing padding masks.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum, auto

from ..error import U64_MAX, Caj2pdfError, Jbig2Context, NoContext, cancelled, invalid, limit
from ..iosrc import NEVER_CANCEL, Cancellation
from ..limits import Limits
from .dictionary import StoredSymbol, SymbolStore
from .framing import SymbolDescriptor
from .text import SymbolCombination, TextHeaderAnomaly, TextRegionHeader
from .text_instances import (
    RefinedTextBitmap,
    StoredTextBitmap,
    TextInstance,
    TextInstanceDecoder,
)

_I32_MIN = -(1 << 31)
_I32_MAX = (1 << 31) - 1


class TextComposeStage(Enum):
    """Lifecycle stage of `TextComposer` (`text_composer.rs:17-23`)."""

    PREFLIGHT = auto()
    INITIALIZE = auto()
    INSTANCE = auto()
    COMPLETE = auto()


@dataclass
class TextComposeProgress:
    """Progress counters of `TextComposer` (`text_composer.rs:27-32`)."""

    stage: TextComposeStage = TextComposeStage.PREFLIGHT
    completed_instances: int = 0
    current_row: int = 0
    touched_pixels: int = 0


@dataclass(frozen=True)
class TextComposeReport:
    """Completed text-region composition summary (`text_composer.rs:35-48`)."""

    header: TextRegionHeader
    width: int
    height: int
    row_stride: int
    packed_bytes: int
    text_flags_raw: int
    header_anomaly: TextHeaderAnomaly | None
    progress: TextComposeProgress


class BitmapStore(Enum):
    """Which symbol bitmap store an instance references."""

    IMPORTED = auto()
    NEW = auto()
    REFINED = auto()


@dataclass(frozen=True)
class _CheckedEvent:
    store: BitmapStore
    start: int
    descriptor: SymbolDescriptor
    x0: int
    y0: int
    x1: int
    y1: int


def _locate(segment: int, error: Caj2pdfError) -> Caj2pdfError:
    if isinstance(error.context, NoContext):
        return error.within(Jbig2Context(segment=segment))
    return error


def _descriptor_bytes(descriptor: SymbolDescriptor) -> tuple[int, int]:
    if descriptor.width == 0 or descriptor.height == 0:
        raise invalid("zero bitmap dimension")
    stride = (descriptor.width + 7) // 8
    byte_len = stride * descriptor.height
    if descriptor.row_stride != stride or descriptor.stored_bytes != byte_len:
        raise invalid("noncanonical bitmap descriptor")
    return (stride, byte_len)


def padding_mask(width: int) -> int:
    """Mask keeping the valid leading bits of the final byte in a packed row."""
    used = width % 8
    return 0xFF if used == 0 else ((0xFF << (8 - used)) & 0xFF)


def _blit_span(
    bitmap: bytearray,
    t_row_start: int,
    source_store: bytes | bytearray | memoryview,
    s_row_start: int,
    x0: int,
    x1: int,
    sx0: int,
    sx1: int,
    operator: SymbolCombination,
) -> None:
    """Combine `source[sx0..sx1]` into `target[x0..x1]` using `operator`."""
    span_w = x1 - x0
    span_mask = (1 << span_w) - 1
    sb0 = sx0 >> 3
    sb1 = ((sx1 - 1) >> 3) + 1
    s_rshift = (sb1 << 3) - sx1
    raw_src = int.from_bytes(source_store[s_row_start + sb0 : s_row_start + sb1], "big")
    src_val = (raw_src >> s_rshift) & span_mask

    tb0 = x0 >> 3
    tb1 = ((x1 - 1) >> 3) + 1
    t_rshift = (tb1 << 3) - x1
    t_mask = span_mask << t_rshift
    t_slice_start = t_row_start + tb0
    t_slice_end = t_row_start + tb1
    dst_bits = int.from_bytes(bitmap[t_slice_start:t_slice_end], "big")
    aligned_src = src_val << t_rshift

    if operator is SymbolCombination.OR:
        new_bits = dst_bits | aligned_src
    elif operator is SymbolCombination.AND:
        new_bits = dst_bits & (aligned_src | ~t_mask)
    elif operator is SymbolCombination.XOR:
        new_bits = dst_bits ^ aligned_src
    else:  # XNOR
        new_bits = (dst_bits & ~t_mask) | (~(dst_bits ^ aligned_src) & t_mask)

    bitmap[t_slice_start:t_slice_end] = new_bits.to_bytes(tb1 - tb0, "big")


class TextComposer:
    """Composes one T.88 arithmetic text region into a caller-owned `bytearray`."""

    def __init__(
        self,
        segment: int,
        header: TextRegionHeader,
        catalog: Sequence[StoredSymbol],
        instances: TextInstanceDecoder,
        imported: bytes | bytearray | memoryview,
        imported_base: int,
        new: bytes | bytearray | memoryview,
        new_base: int,
        refined_base: int,
        bitmap: bytearray,
        limits: Limits | None = None,
        cancellation: Cancellation = NEVER_CANCEL,
    ) -> None:
        resolved = Limits() if limits is None else limits

        def bad(error: Caj2pdfError) -> Caj2pdfError:
            return _locate(segment, error)

        if instances.segment() != segment or instances.header() != header:
            raise bad(invalid("instance stream segment or header differs"))
        if header.segment != segment:
            raise bad(invalid("text header segment differs from composer"))
        if header.region.width == 0 or header.region.height == 0:
            raise bad(invalid("zero region dimension"))
        if header.flags.huffman or (header.flags.refinement_template != 1 and header.flags.refine):
            raise bad(invalid("unsupported text stream profile"))
        pixels = header.region.width * header.region.height
        if pixels > resolved.max_image_pixels:
            raise bad(limit("region pixels", resolved.max_image_pixels, pixels))
        stride = (header.region.width + 7) // 8
        packed_bytes = stride * header.region.height
        if packed_bytes > resolved.max_allocation_bytes:
            raise bad(limit("region bitmap bytes", resolved.max_allocation_bytes, packed_bytes))
        if header.instances > 0 and len(catalog) == 0:
            raise bad(invalid("nonempty text region with no symbols"))
        if (
            imported_base < 0
            or imported_base > len(imported)
            or new_base < 0
            or new_base > len(new)
            or refined_base < 0
            or refined_base > len(instances.refined_store())
        ):
            raise bad(invalid("bitmap store base beyond its store"))

        self._header = header
        self._segment = segment
        self._catalog = catalog
        self._instances = instances
        self._imported = imported
        self._imported_base = imported_base
        self._new = new
        self._new_base = new_base
        self._refined_base = refined_base
        self._bitmap = bitmap
        self._cancellation = cancellation
        self._row_stride = stride
        self._packed_bytes = packed_bytes
        self._allocation_limit = resolved.max_allocation_bytes
        self._progress = TextComposeProgress()

    def progress(self) -> TextComposeProgress:
        return self._progress

    def _error(self, error: Caj2pdfError) -> Caj2pdfError:
        return _locate(self._segment, error)

    def _check_cancelled(self) -> None:
        if self._cancellation.is_cancelled():
            raise self._error(cancelled())

    def _store(self, store: BitmapStore) -> bytes | bytearray | memoryview:
        if store is BitmapStore.IMPORTED:
            return self._imported
        if store is BitmapStore.NEW:
            return self._new
        return self._instances.refined_store()

    def _checked_event(self, instance: TextInstance) -> _CheckedEvent | None:
        if (
            instance.index != self._progress.completed_instances
            or instance.index >= self._header.instances
        ):
            raise self._error(invalid("instance order or count"))
        if not (_I32_MIN <= instance.x <= _I32_MAX and _I32_MIN <= instance.y <= _I32_MAX):
            raise self._error(invalid("placement outside signed 32-bit range"))
        if instance.symbol_id < 0 or instance.symbol_id >= len(self._catalog):
            raise self._error(invalid("symbol ID outside catalog"))
        reference = self._catalog[instance.symbol_id]

        bmp = instance.bitmap
        if isinstance(bmp, StoredTextBitmap) and not instance.ri and bmp.stored == reference:
            if bmp.stored.store is SymbolStore.IMPORTED:
                store, base = BitmapStore.IMPORTED, self._imported_base
            else:
                store, base = BitmapStore.NEW, self._new_base
            if bmp.stored.store_base != base:
                raise self._error(invalid("bitmap handle store base differs from view"))
            descriptor = bmp.stored.symbol
        elif (
            isinstance(bmp, RefinedTextBitmap)
            and instance.ri
            and bmp.store_base == self._refined_base
        ):
            store, base, descriptor = BitmapStore.REFINED, self._refined_base, bmp.symbol
        else:
            raise self._error(invalid("bitmap handle or RI differs from catalog/store"))

        if descriptor.width != instance.width or descriptor.height != instance.height:
            raise self._error(invalid("bitmap geometry differs from placement"))
        try:
            _, byte_len = _descriptor_bytes(descriptor)
        except Caj2pdfError as error:
            raise self._error(error) from None
        start = base + descriptor.relative_store_offset
        if start > U64_MAX:
            raise self._error(invalid("symbol start overflows"))
        end = start + byte_len
        if end > U64_MAX:
            raise self._error(invalid("symbol end overflows"))
        if end > len(self._store(store)):
            raise self._error(invalid("symbol outside bitmap store"))

        x0 = max(0, instance.x)
        y0 = max(0, instance.y)
        x1 = max(0, min(instance.x + instance.width, self._header.region.width))
        y1 = max(0, min(instance.y + instance.height, self._header.region.height))
        if x0 >= x1 or y0 >= y1:
            return None
        return _CheckedEvent(store, start, descriptor, x0, y0, x1, y1)

    def _compose_event(self, instance: TextInstance) -> None:
        self._progress.stage = TextComposeStage.INSTANCE
        event = self._checked_event(instance)
        if event is None:
            self._progress.completed_instances += 1
            return
        src_stride = event.descriptor.row_stride
        op = self._header.flags.combination
        pad = padding_mask(self._header.region.width)
        row_stride = self._row_stride
        src_store = self._store(event.store)
        bitmap = self._bitmap
        sx0 = event.x0 - instance.x
        sx1 = event.x1 - instance.x
        start = event.start
        inst_y = instance.y

        for y in range(event.y0, event.y1):
            self._progress.current_row = y
            s_row = start + (y - inst_y) * src_stride
            t_row = y * row_stride
            _blit_span(bitmap, t_row, src_store, s_row, event.x0, event.x1, sx0, sx1, op)
            bitmap[t_row + row_stride - 1] &= pad

        self._progress.touched_pixels += (event.x1 - event.x0) * (event.y1 - event.y0)
        self._progress.completed_instances += 1

    def compose(self) -> TextComposeReport:
        """Compose every instance into `bitmap` (`text_composer.rs:359-411`)."""
        self._progress.stage = TextComposeStage.INITIALIZE
        self._check_cancelled()
        fill = 0xFF if self._header.flags.default_pixel else 0x00
        pad = padding_mask(self._header.region.width)
        row_template = bytearray([fill]) * self._row_stride
        row_template[-1] &= pad
        try:
            self._bitmap[:] = bytes(row_template) * self._header.region.height
        except MemoryError:
            raise self._error(
                limit("region bitmap bytes", self._allocation_limit, self._packed_bytes)
            ) from None

        while True:
            self._progress.stage = TextComposeStage.INSTANCE
            self._check_cancelled()
            try:
                event = self._instances.next_instance()
            except Caj2pdfError as error:
                raise self._error(error) from None
            if event is not None:
                self._compose_event(event)
            elif self._progress.completed_instances == self._header.instances:
                break
            else:
                raise self._error(invalid("instance stream ended before declared count"))

        self._progress.stage = TextComposeStage.COMPLETE
        return TextComposeReport(
            header=self._header,
            width=self._header.region.width,
            height=self._header.region.height,
            row_stride=self._row_stride,
            packed_bytes=self._packed_bytes,
            text_flags_raw=self._header.flags.raw,
            header_anomaly=self._header.anomaly,
            progress=TextComposeProgress(
                stage=self._progress.stage,
                completed_instances=self._progress.completed_instances,
                current_row=self._progress.current_row,
                touched_pixels=self._progress.touched_pixels,
            ),
        )
