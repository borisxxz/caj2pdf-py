"""Pull decoder for bounded ITU-T T.88 arithmetic text-region instances (§6.4.5).

Ported from caj2pdf-rust `crates/caj2pdf-core/src/jbig2/text_instances.rs`
(MIT licence).
"""

from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass, field
from enum import Enum, auto

from ..error import (
    U32_MAX,
    U64_MAX,
    Caj2pdfError,
    Jbig2Context,
    cancelled,
    invalid,
    limit,
)
from ..iosrc import NEVER_CANCEL, Cancellation, Payload
from ..limits import Limits
from .dictionary import (
    DictionaryMode,
    DictionaryReport,
    StoredSymbol,
    SymbolStore,
    coding_unit_contexts,
    symbol_code_length,
)
from .framing import SegmentHeader, Site, SymbolDescriptor
from .iaid import checked_symbol_index, decode_iaid
from .integer import IntegerProcedure, decode_integer
from .mq import CodedSpan, MqContextBank, MqDecoder, MqSnapshot
from .refinement import (
    RefinementDecoder,
    RefinementProgress,
    RefinementReference,
    RefinementRequest,
)
from .text import (
    ReferenceCorner,
    TextHeaderPolicy,
    TextRegionHeader,
    read_text_region_header_with_policy,
)

_I32_MIN = -(1 << 31)
_I32_MAX = (1 << 31) - 1
_I64_MIN = -(1 << 63)
_I64_MAX = (1 << 63) - 1


@dataclass(frozen=True)
class StoredTextBitmap:
    """Reference to an unrefined dictionary symbol (`TextBitmap::Stored`)."""

    stored: StoredSymbol


@dataclass(frozen=True)
class RefinedTextBitmap:
    """Reference to an instance-refined bitmap (`TextBitmap::Refined`)."""

    store_base: int
    symbol: SymbolDescriptor


TextBitmap = StoredTextBitmap | RefinedTextBitmap


@dataclass(frozen=True)
class TextInstance:
    """Checked top-left placement in region-local coordinates (`text_instances.rs:42-52`)."""

    index: int
    strip: int
    symbol_id: int
    ri: bool
    x: int
    y: int
    width: int
    height: int
    bitmap: TextBitmap


class TextDecision(Enum):
    """Next semantic decision inside `TextInstanceDecoder` (`text_instances.rs:55-71`)."""

    INITIAL_STRIP_T = auto()
    STRIP_DELTA_T = auto()
    FIRST_S = auto()
    DELTA_S = auto()
    WITHIN_STRIP_T = auto()
    SYMBOL_ID = auto()
    REFINEMENT_FLAG = auto()
    DELTA_WIDTH = auto()
    DELTA_HEIGHT = auto()
    DELTA_X = auto()
    DELTA_Y = auto()
    REFINEMENT_BITMAP = auto()
    TERMINAL = auto()
    COMPLETE = auto()


@dataclass
class TextInstanceProgress:
    """MQ/refinement counters and next semantic decision (`text_instances.rs:75-85`)."""

    completed_instances: int = 0
    ri_zero: int = 0
    ri_one: int = 0
    strips: int = 0
    total_instance_pixels: int = 0
    decision: TextDecision = TextDecision.INITIAL_STRIP_T
    header_bytes_fetched: int = 0
    refinement: RefinementProgress = field(default_factory=RefinementProgress)
    mq: MqSnapshot | None = None


def _validate_descriptor(
    site: Site,
    stored: StoredSymbol,
    expected_store: SymbolStore,
    expected_base: int,
    source_size: int,
) -> None:
    if stored.store is not expected_store or stored.store_base != expected_base:
        raise site.malformed("dictionary store identity or base")
    desc = stored.symbol
    if desc.width == 0 or desc.height == 0:
        raise site.malformed("zero dictionary symbol dimension")
    stride = (desc.width + 7) // 8
    byte_len = stride * desc.height
    if desc.row_stride != stride or desc.stored_bytes != byte_len:
        raise site.malformed("noncanonical dictionary symbol descriptor")
    rel_end = desc.relative_store_offset + byte_len
    if rel_end > U64_MAX:
        raise site.malformed("dictionary descriptor end overflow")
    abs_end = expected_base + rel_end
    if abs_end > U64_MAX:
        raise site.malformed("dictionary absolute store end overflow")
    if abs_end > source_size:
        raise site.malformed("dictionary bitmap outside its store")


def _cap_coordinate(value: int) -> int:
    if value < _I64_MIN or value > _I64_MAX:
        raise invalid("coordinate overflow")
    if value < _I32_MIN or value > _I32_MAX:
        raise invalid("text coordinate outside T.88 signed 32-bit range")
    return value


def _geometry(
    s: int,
    t: int,
    width: int,
    height: int,
    corner: ReferenceCorner,
    transposed: bool,
) -> tuple[int, int, int]:
    right = corner in (ReferenceCorner.TOP_RIGHT, ReferenceCorner.BOTTOM_RIGHT)
    bottom = corner in (ReferenceCorner.BOTTOM_LEFT, ReferenceCorner.BOTTOM_RIGHT)
    extent = (height if transposed else width) - 1
    pre = extent if (bottom if transposed else right) else 0
    post = extent if ((not bottom) if transposed else (not right)) else 0
    s = _cap_coordinate(s + pre)
    x, y = (t, s) if transposed else (s, t)
    if right:
        x = _cap_coordinate(x - (width - 1))
    if bottom:
        y = _cap_coordinate(y - (height - 1))
    next_s = _cap_coordinate(s + post)
    return (_cap_coordinate(x), _cap_coordinate(y), next_s)


def _refined_geometry(
    reference: SymbolDescriptor,
    rdw: int,
    rdh: int,
    rdx: int,
    rdy: int,
) -> tuple[int, int, int, int]:
    width = reference.width + rdw
    if width < _I64_MIN or width > _I64_MAX:
        raise invalid("refined width overflow")
    height = reference.height + rdh
    if height < _I64_MIN or height > _I64_MAX:
        raise invalid("refined height overflow")
    if width <= 0 or height <= 0 or width > U32_MAX or height > U32_MAX:
        raise invalid("nonpositive or oversized refined geometry")
    # Python `// 2` is mathematical floor, matching T.88 Table 12 & Rust `div_euclid(2)`.
    dx = (rdw // 2) + rdx
    if dx < _I32_MIN or dx > _I32_MAX:
        raise invalid("refinement X offset overflow")
    dy = (rdh // 2) + rdy
    if dy < _I32_MIN or dy > _I32_MAX:
        raise invalid("refinement Y offset overflow")
    return (width, height, dx, dy)


class TextInstanceDecoder:
    """Sequential pull decoder of T.88 §6.4.5 text-region symbol instances."""

    def __init__(
        self,
        payload: Payload,
        segment: SegmentHeader,
        parsed: TextRegionHeader,
        dictionary_segment: SegmentHeader,
        dictionary: DictionaryReport,
        imported: bytes | bytearray | memoryview,
        imported_store_base: int,
        new: bytes | bytearray | memoryview,
        new_store_base: int,
        refined: bytearray,
        refined_base: int,
        contexts: MqContextBank,
        limits: Limits | None = None,
        cancellation: Cancellation = NEVER_CANCEL,
        *,
        policy: TextHeaderPolicy = TextHeaderPolicy.STRICT,
        use_numba: bool = True,
    ) -> None:
        resolved = Limits() if limits is None else limits
        checked = read_text_region_header_with_policy(
            payload, segment, dictionary_segment, resolved, cancellation, policy
        )
        site = Site(segment.number, checked.body.offset)
        if checked != parsed:
            raise site.malformed("supplied text header differs from source")
        if parsed.flags.huffman or parsed.huffman_flags is not None:
            raise site.unsupported("Huffman text region")
        if parsed.flags.refine and (
            parsed.flags.refinement_template != 1 or parsed.refinement_at is not None
        ):
            raise site.unsupported("refinement template 0")

        dh = dictionary.header
        dict_end = dictionary_segment.data.offset + dictionary_segment.data.length
        if dict_end > U64_MAX:
            raise site.malformed("dictionary segment end overflow")
        body_end = dh.body.offset + dh.body.length
        if body_end > U64_MAX:
            raise site.malformed("dictionary body end overflow")
        expected_body = dictionary_segment.data.offset + dh.header_bytes
        if expected_body > U64_MAX:
            raise site.malformed("dictionary body start overflow")

        if (
            dh.mode is not DictionaryMode.ARITHMETIC_REFINEMENT_AGGREGATE
            or dh.flags != 0x1802
            or dh.body.offset != expected_body
            or body_end != dict_end
            or dh.new_symbols != len(dictionary.catalog.new_symbols)
            or dh.exported_symbols != len(dictionary.catalog.exported_symbols)
            or dictionary.progress.completed_symbols != dh.new_symbols
            or dictionary.progress.mq is None
        ):
            raise site.malformed("dictionary is not a complete ordered report")
        if parsed.instances != 0 and len(dictionary.catalog.exported_symbols) == 0:
            raise site.malformed("nonempty text region with no symbols")
        if len(refined) != refined_base:
            raise site.malformed("refined store base differs from the store length")
        if (
            imported_store_base < 0
            or imported_store_base > len(imported)
            or new_store_base < 0
            or new_store_base > len(new)
        ):
            raise site.malformed("dictionary store base outside its store")

        new_syms = dictionary.catalog.new_symbols
        last_cat_end = 0
        new_offsets: list[int] = []
        for desc in new_syms:
            if desc.relative_store_offset < last_cat_end:
                raise site.malformed("unordered or overlapping new symbols")
            _validate_descriptor(
                site,
                StoredSymbol(SymbolStore.NEW, new_store_base, desc),
                SymbolStore.NEW,
                new_store_base,
                len(new),
            )
            new_offsets.append(desc.relative_store_offset)
            last_cat_end = desc.relative_store_offset + desc.stored_bytes

        seen_new = False
        imported_end = 0
        new_end = 0
        for stored in dictionary.catalog.exported_symbols:
            if stored.store is SymbolStore.IMPORTED:
                if seen_new:
                    raise site.malformed("imported export follows new export")
                src_size, exp_base = len(imported), imported_store_base
            else:
                seen_new = True
                src_size, exp_base = len(new), new_store_base
            _validate_descriptor(site, stored, stored.store, exp_base, src_size)
            end = stored.symbol.relative_store_offset + stored.symbol.stored_bytes
            if stored.store is SymbolStore.IMPORTED:
                if stored.symbol.relative_store_offset < imported_end:
                    raise site.malformed("unordered or overlapping exported symbols")
                imported_end = end
            else:
                if stored.symbol.relative_store_offset < new_end:
                    raise site.malformed("unordered or overlapping exported symbols")
                new_end = end
                pos = bisect_left(new_offsets, stored.symbol.relative_store_offset)
                if (
                    pos >= len(new_offsets)
                    or new_offsets[pos] != stored.symbol.relative_store_offset
                ):
                    raise site.malformed("new export absent from new catalog")
                if new_syms[pos] != stored.symbol:
                    raise site.malformed("new export order differs from catalog")

        code_len = symbol_code_length(len(dictionary.catalog.exported_symbols))
        if coding_unit_contexts(code_len) != len(contexts):
            raise site.malformed("IAID width or GR context layout mismatch")
        contexts.reset()
        try:
            mq = MqDecoder(
                payload, CodedSpan(parsed.body.offset, parsed.body.length), contexts, resolved
            )
        except Caj2pdfError as error:
            raise site.locate(error) from None

        self._mq = mq
        self._imported = imported
        self._new = new
        self._refined = refined
        self._refined_base = refined_base
        self._dictionary = dictionary.catalog.exported_symbols
        self._header = parsed
        self._segment = segment.number
        self._code_len = code_len
        self._limits = resolved
        self._cancellation = cancellation
        self._use_numba = use_numba
        self._progress = TextInstanceProgress(header_bytes_fetched=checked.header_bytes)
        self._strip_t = 0
        self._first_s = 0
        self._current_s = 0
        self._initialized = False
        self._strip_open = False
        self._complete = False
        # Reused refinement host shares `self._mq` and `self._refined` directly.
        self._refinement_host: RefinementDecoder | None = (
            RefinementDecoder(mq, refined, resolved, cancellation, use_numba=use_numba)
            if parsed.flags.refine
            else None
        )

    def progress(self) -> TextInstanceProgress:
        self._progress.mq = self._mq.snapshot()
        return self._progress

    def refined_store(self) -> bytearray:
        return self._refined

    def header(self) -> TextRegionHeader:
        return self._header

    def segment(self) -> int:
        return self._segment

    def _error(self, error: Caj2pdfError) -> Caj2pdfError:
        return error.or_at(
            self._mq.snapshot().input_offset,
            Jbig2Context(segment=self._segment),
        )

    def _cap(self, resource: str, maximum: int, attempted: int) -> None:
        if attempted > maximum:
            raise self._error(limit(resource, maximum, attempted))

    def _coord(self, value: int) -> int:
        try:
            return _cap_coordinate(value)
        except Caj2pdfError as error:
            raise self._error(error) from None

    def _check_cancelled(self) -> None:
        if self._cancellation.is_cancelled():
            raise self._error(cancelled())

    def _signed(self, procedure: IntegerProcedure, decision: TextDecision) -> int:
        self._progress.decision = decision
        try:
            res = decode_integer(self._mq, procedure)
        except Caj2pdfError as error:
            raise self._error(error) from None
        if res.value is None:
            raise self._error(invalid("unexpected arithmetic OOB"))
        return res.value

    def _decode_refined(
        self, reference: StoredSymbol, request: RefinementRequest
    ) -> SymbolDescriptor:
        store = self._imported if reference.store is SymbolStore.IMPORTED else self._new
        if self._refinement_host is None:
            self._refinement_host = RefinementDecoder(
                self._mq,
                self._refined,
                self._limits,
                self._cancellation,
                previous=self._progress.refinement,
                use_numba=self._use_numba,
            )
        try:
            report = self._refinement_host.decode_bitmap(store, request)
        finally:
            self._progress.refinement = self._refinement_host.progress()
        return report.target

    def next_instance(self) -> TextInstance | None:
        """Decode the next symbol instance, or `None` after verifying `FF AC`."""
        if self._complete:
            return None
        self._check_cancelled()
        if not self._initialized:
            initial = self._signed(IntegerProcedure.IADT, TextDecision.INITIAL_STRIP_T)
            self._strip_t = self._coord(-initial)
            self._initialized = True

        strips_size = self._header.flags.strips()
        ds_offset = self._header.flags.ds_offset
        dict_len = len(self._dictionary)

        while True:
            if self._progress.completed_instances == self._header.instances:
                self._progress.decision = TextDecision.TERMINAL
                expected = self._mq.snapshot().symbols_decoded
                try:
                    snap = self._mq.finish(expected)
                except Caj2pdfError as error:
                    raise self._error(error) from None
                self._progress.mq = snap
                self._check_cancelled()
                self._complete = True
                self._progress.decision = TextDecision.COMPLETE
                return None

            if not self._strip_open:
                self._progress.strips += 1
                dt = self._signed(IntegerProcedure.IADT, TextDecision.STRIP_DELTA_T)
                self._strip_t = self._coord(self._strip_t + dt * strips_size)
                dfs = self._signed(IntegerProcedure.IAFS, TextDecision.FIRST_S)
                self._first_s = self._coord(self._first_s + dfs)
                self._current_s = self._first_s
                self._strip_open = True
            else:
                self._progress.decision = TextDecision.DELTA_S
                try:
                    delta_val = decode_integer(self._mq, IntegerProcedure.IADS)
                except Caj2pdfError as error:
                    raise self._error(error) from None
                if delta_val.value is None:
                    self._strip_open = False
                    continue
                self._current_s = self._coord(self._current_s + delta_val.value + ds_offset)

            if strips_size == 1:
                within = 0
            else:
                within = self._signed(IntegerProcedure.IAIT, TextDecision.WITHIN_STRIP_T)
                if within < 0 or within >= strips_size:
                    raise self._error(invalid("IAIT outside strip"))
            t = self._coord(self._strip_t + within)

            self._progress.decision = TextDecision.SYMBOL_ID
            try:
                raw_id = decode_iaid(self._mq, self._code_len)
            except Caj2pdfError as error:
                raise self._error(error) from None
            try:
                sym_id = checked_symbol_index(raw_id, dict_len, dict_len)
            except Caj2pdfError:
                raise self._error(invalid("IAID outside exported catalog")) from None

            reference = self._dictionary[sym_id]
            bitmap: TextBitmap = StoredTextBitmap(reference)
            width = reference.symbol.width
            height = reference.symbol.height
            ref_req: RefinementRequest | None = None

            ri = (
                self._signed(IntegerProcedure.IARI, TextDecision.REFINEMENT_FLAG)
                if self._header.flags.refine
                else 0
            )
            if ri not in (0, 1):
                raise self._error(invalid("IARI is not a bit"))
            if ri == 1:
                rdw = self._signed(IntegerProcedure.IARDW, TextDecision.DELTA_WIDTH)
                rdh = self._signed(IntegerProcedure.IARDH, TextDecision.DELTA_HEIGHT)
                rdx = self._signed(IntegerProcedure.IARDX, TextDecision.DELTA_X)
                rdy = self._signed(IntegerProcedure.IARDY, TextDecision.DELTA_Y)
                try:
                    width, height, ref_dx, ref_dy = _refined_geometry(
                        reference.symbol, rdw, rdh, rdx, rdy
                    )
                except Caj2pdfError as error:
                    raise self._error(error) from None
                ref_req = RefinementRequest(
                    width=width,
                    height=height,
                    template=1,
                    typical_prediction=False,
                    reference_dx=ref_dx,
                    reference_dy=ref_dy,
                    reference=RefinementReference(
                        store_base=reference.store_base,
                        symbol=reference.symbol,
                    ),
                )

            pixels = width * height
            self._cap("instance pixels", self._limits.max_image_pixels, pixels)
            total_pixels = min(U64_MAX, self._progress.total_instance_pixels + pixels)
            try:
                x, y, next_s = _geometry(
                    self._current_s,
                    t,
                    width,
                    height,
                    self._header.flags.reference_corner,
                    self._header.flags.transposed,
                )
            except Caj2pdfError as error:
                raise self._error(error) from None

            if ref_req is not None:
                self._progress.decision = TextDecision.REFINEMENT_BITMAP
                try:
                    desc = self._decode_refined(reference, ref_req)
                except Caj2pdfError as error:
                    raise self._error(error) from None
                bitmap = RefinedTextBitmap(self._refined_base, desc)

            self._current_s = next_s
            self._progress.completed_instances += 1
            self._progress.total_instance_pixels = total_pixels
            if ri == 0:
                self._progress.ri_zero += 1
            else:
                self._progress.ri_one += 1
            return TextInstance(
                index=self._progress.completed_instances - 1,
                strip=self._progress.strips - 1,
                symbol_id=sym_id,
                ri=(ri == 1),
                x=x,
                y=y,
                width=width,
                height=height,
                bitmap=bitmap,
            )
