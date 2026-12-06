"""Native C8/HN-B document composition and image/native routing.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/hnc8/compose/native.rs` and
`crates/caj2pdf-core/src/hnc8/compose/route.rs` (MIT licence).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from ..error import U64_MAX, Caj2pdfError, Hnc8Stage, invalid
from ..iosrc import (
    NEVER_CANCEL,
    ByteCounter,
    ByteSink,
    Cancellation,
    CountingSource,
    RangedSource,
    read_payload,
)
from ..jbig1 import Type0Decoder, Type0Span, read_type0_info
from ..limits import Limits
from ..pdf import (
    BilevelImageSpec,
    FontEmbedding,
    FontObject,
    ImageEncoding,
    ImageObject,
    ImageSpec,
    OpenTypeFont,
    PdfDocument,
    PdfWriteSummary,
)
from ..qm import CONTEXT_COUNT, ContextBank
from .appinfo_links import application_info_with_links
from .compose import (
    ComposeOptions,
    ComposeReport,
    ComposeVisitor,
    _admit_page_images,
    _At,
    _unsupported_unlocated,
    convert_source_pages_pdf,
    uses_native_text,
)
from .container import Hnc8Reader, Variant
from .jpeg import JpegColor, read_type2_jpeg_info
from .native_glyphs import (
    C8_MAX_FONTS,
    SIZE_OF_NATIVE_FONT_GLYPH_ALIAS,
    NativeFontGlyphAlias,
    aliases_for_font,
    validate_aliases,
)
from .native_page import (
    C8PageFonts,
    NativeDecorationGlyph,
    NativeSymbolGlyph,
    SymbolFontIdentity,
    is_mode_zero_symbol,
    validate_decoration_glyphs,
    write_c8_native_page,
)
from .type3_image import Type3Stores, emit_type3, preflight_type3

# Rust 64-bit `size_of` values: ImageObject (8), bool (1), FontObject (56).
_SIZE_OF_IMAGE_OBJECT = 8
_SIZE_OF_BOOL = 1
_SIZE_OF_FONT_OBJECT = 56


@dataclass
class C8FontSource:
    """One ranged font resource and its collection face index (`compose/native.rs:43-46`)."""

    source: RangedSource
    face: int = 0


@dataclass
class C8FontSources:
    """Explicit ranged font resources and optional measured alias/symbol tables."""

    sources: Sequence[C8FontSource]
    roles: C8PageFonts
    embedding: FontEmbedding = FontEmbedding.SUBSET
    glyph_aliases: Sequence[NativeFontGlyphAlias] = field(default_factory=tuple)
    symbol_glyphs: Sequence[NativeSymbolGlyph] = field(default_factory=tuple)
    symbol_font: SymbolFontIdentity | None = None
    decoration_glyphs: Sequence[NativeDecorationGlyph] = field(default_factory=tuple)
    decoration_font: SymbolFontIdentity | None = None


def _role_indices(roles: C8PageFonts) -> tuple[int, ...]:
    items = [roles.cjk, roles.latin]
    if roles.alternate_latin is not None:
        items.append(roles.alternate_latin)
    if roles.decoration is not None:
        items.append(roles.decoration[0])
    if roles.symbols is not None:
        items.append(roles.symbols)
    if roles.latin_state3 is not None:
        items.append(roles.latin_state3)
    if roles.latin_state28 is not None:
        items.append(roles.latin_state28)
    if roles.latin_state31 is not None:
        items.append(roles.latin_state31)
    if roles.cjk_sans is not None:
        items.append(roles.cjk_sans)
    if roles.cjk_kai is not None:
        items.append(roles.cjk_kai)
    if roles.cjk_system is not None:
        items.append(roles.cjk_system)
    return tuple(items)


def convert_c8_native_pdf(
    source: RangedSource,
    sink: ByteSink,
    fonts: C8FontSources,
    options: ComposeOptions | None = None,
    limits: Limits | None = None,
    cancellation: Cancellation = NEVER_CANCEL,
    require_qm_table: bool = False,
) -> ComposeReport:
    """Convert an admitted C8/HN-B native text document (`compose/native.rs:56-392`)."""
    resolved_limits = Limits() if limits is None else limits
    resolved_options = ComposeOptions() if options is None else options
    none_at = _At()
    try:
        resolved_limits.validate()
    except Caj2pdfError as err:
        raise none_at.locate(Hnc8Stage.PREFLIGHT, err) from None

    roles = fonts.roles
    count = len(fonts.sources)
    if not (1 <= count <= C8_MAX_FONTS) or any(
        idx < 0 or idx >= count for idx in _role_indices(roles)
    ):
        raise none_at.locate(
            Hnc8Stage.PREFLIGHT,
            invalid("C8 font roles require 1..=11 explicit resources with valid indices"),
        )
    try:
        validate_aliases(fonts.glyph_aliases, count, resolved_limits)
    except Caj2pdfError as err:
        raise none_at.locate(Hnc8Stage.PREFLIGHT, err) from None

    symbol_glyphs = fonts.symbol_glyphs
    if not symbol_glyphs:
        mapped_symbols: int | None = None
    elif roles.symbols is None:
        raise none_at.locate(
            Hnc8Stage.PREFLIGHT,
            invalid("native symbol glyphs require a symbols font role"),
        )
    else:
        mapped_symbols = roles.symbols
    if fonts.symbol_font is not None and mapped_symbols is None:
        raise none_at.locate(
            Hnc8Stage.PREFLIGHT,
            invalid("symbol font identity requires native symbol glyphs"),
        )
    seen_sym: set[int] = set()
    for sym in symbol_glyphs:
        if not is_mode_zero_symbol(sym.code):
            raise none_at.locate(
                Hnc8Stage.PREFLIGHT,
                invalid("native symbol glyph code is not an HN-B mode-0 symbol"),
            )
        if sym.code in seen_sym:
            raise none_at.locate(
                Hnc8Stage.PREFLIGHT,
                invalid("native symbol glyph code is mapped more than once"),
            )
        seen_sym.add(sym.code)

    decoration_glyphs = fonts.decoration_glyphs
    try:
        validate_decoration_glyphs(decoration_glyphs, roles)
    except Caj2pdfError as err:
        raise none_at.locate(Hnc8Stage.PREFLIGHT, err) from None
    decoration_source = (
        None
        if not decoration_glyphs or roles.decoration is None
        else roles.decoration[0]
    )
    if fonts.decoration_font is not None and decoration_source is None:
        raise none_at.locate(
            Hnc8Stage.PREFLIGHT,
            invalid("decoration font identity requires decoration glyphs"),
        )

    input_bytes = ByteCounter(0)
    counted = CountingSource(source, input_bytes)
    try:
        reader = Hnc8Reader.open(counted, resolved_limits, cancellation)
    except Caj2pdfError as err:
        raise none_at.locate(Hnc8Stage.CONTAINER, err) from None

    header = reader.header
    doc_at = _At(variant=header.variant, offset=0)
    if header.variant not in (Variant.C8, Variant.HN_B):
        raise doc_at.locate(
            Hnc8Stage.PREFLIGHT,
            _unsupported_unlocated("native composition requires C8 or HN-B"),
        )
    if mapped_symbols is not None and (header.variant, header.native_mode) != (Variant.HN_B, 0):
        raise doc_at.locate(
            Hnc8Stage.PREFLIGHT,
            invalid("native symbol glyphs apply only to HN-B mode-0 text"),
        )
    if decoration_source is not None and header.native_mode != 2:
        raise doc_at.locate(
            Hnc8Stage.PREFLIGHT,
            invalid("decoration glyphs require native mode 2"),
        )

    try:
        app_report, links = application_info_with_links(reader)
    except Caj2pdfError as err:
        raise doc_at.locate(Hnc8Stage.CONTAINER, err) from None

    try:
        document = PdfDocument(sink, resolved_limits, cancellation)
    except Caj2pdfError as err:
        raise doc_at.locate(Hnc8Stage.PDF, err) from None

    try:
        resolved_limits.check_allocation(count * _SIZE_OF_FONT_OBJECT)
    except Caj2pdfError as err:
        raise doc_at.locate(Hnc8Stage.PREFLIGHT, err) from None

    handles: list[FontObject] = []
    font_bytes = ByteCounter(0)
    for index, f_src in enumerate(fonts.sources):
        counted_font = CountingSource(f_src.source, font_bytes)
        try:
            ot_font = OpenTypeFont.read(counted_font, f_src.face, resolved_limits, cancellation)
        except Caj2pdfError as err:
            raise doc_at.locate(Hnc8Stage.PREFLIGHT, err) from None
        is_mapped_sym = mapped_symbols == index
        for enabled, identity, msg in (
            (is_mapped_sym, fonts.symbol_font, "symbols font does not match the expected identity"),
            (
                decoration_source == index,
                fonts.decoration_font,
                "decoration font does not match the expected identity",
            ),
        ):
            if enabled and identity is not None:
                try:
                    csum = ot_font.checksum_adjustment()
                    ps_name = ot_font.postscript_name()
                except Caj2pdfError as err:
                    raise doc_at.locate(Hnc8Stage.PREFLIGHT, err) from None
                if csum != identity.checksum_adjustment or ps_name != identity.postscript_name:
                    raise doc_at.locate(Hnc8Stage.PREFLIGHT, invalid(msg))

        role_aliases = aliases_for_font(fonts.glyph_aliases, index)
        try:
            handle = (
                document.add_mapped_font(ot_font)
                if (is_mapped_sym or role_aliases)
                else document.add_font(ot_font)
            )
        except Caj2pdfError as err:
            raise doc_at.locate(Hnc8Stage.PDF, err) from None

        if not all(handle.supports(entry.glyph) for entry in role_aliases):
            raise doc_at.locate(
                Hnc8Stage.PREFLIGHT,
                invalid("font does not map an explicit native glyph alias"),
            )
        if is_mapped_sym and not all(handle.supports(entry.glyph) for entry in symbol_glyphs):
            raise doc_at.locate(
                Hnc8Stage.PREFLIGHT,
                invalid("symbols font does not map a native symbol glyph"),
            )
        if decoration_source == index and not all(
            handle.supports(entry.glyph) for entry in decoration_glyphs
        ):
            raise doc_at.locate(
                Hnc8Stage.PREFLIGHT,
                invalid("decoration font does not map an explicit ornament glyph"),
            )
        if decoration_source == index:
            assert roles.decoration is not None
            default_alias = roles.decoration[1]
            candidates = [default_alias, *(entry.glyph for entry in decoration_glyphs)]
            try:
                handle.detect_horizontal_bands(ot_font, candidates, resolved_limits, cancellation)
            except Caj2pdfError as err:
                raise doc_at.locate(Hnc8Stage.PREFLIGHT, err) from None
        handles.append(handle)

    source_indices = (
        roles.cjk,
        roles.latin,
        roles.cjk if roles.alternate_latin is None else roles.alternate_latin,
        roles.cjk if roles.decoration is None else roles.decoration[0],
        roles.cjk if roles.symbols is None else roles.symbols,
        roles.cjk if roles.latin_state3 is None else roles.latin_state3,
        roles.cjk if roles.latin_state28 is None else roles.latin_state28,
        roles.cjk if roles.latin_state31 is None else roles.latin_state31,
        roles.cjk if roles.cjk_sans is None else roles.cjk_sans,
        roles.cjk if roles.cjk_kai is None else roles.cjk_kai,
        roles.cjk if roles.cjk_system is None else roles.cjk_system,
    )
    if roles.cjk_system is not None:
        ref_count = 11
    elif roles.cjk_kai is not None:
        ref_count = 10
    elif roles.cjk_sans is not None:
        ref_count = 9
    else:
        ref_count = 8

    references = [handles[idx] for idx in source_indices[:ref_count]]
    alias_count = sum(
        len(aliases_for_font(fonts.glyph_aliases, src_idx))
        for src_idx in source_indices[:ref_count]
    )
    try:
        resolved_limits.check_allocation(alias_count * SIZE_OF_NATIVE_FONT_GLYPH_ALIAS)
    except Caj2pdfError as err:
        raise doc_at.locate(Hnc8Stage.PREFLIGHT, err) from None
    page_aliases: list[NativeFontGlyphAlias] = []
    for slot, src_idx in enumerate(source_indices[:ref_count]):
        for entry in aliases_for_font(fonts.glyph_aliases, src_idx):
            page_aliases.append(NativeFontGlyphAlias(slot, entry.character, entry.glyph))

    page_roles = C8PageFonts(
        cjk=0,
        latin=1,
        alternate_latin=None if roles.alternate_latin is None else 2,
        decoration=None if roles.decoration is None else (3, roles.decoration[1]),
        symbols=None if roles.symbols is None else 4,
        latin_state3=None if roles.latin_state3 is None else 5,
        latin_state28=None if roles.latin_state28 is None else 6,
        latin_state31=None if roles.latin_state31 is None else 7,
        cjk_sans=None if roles.cjk_sans is None else 8,
        cjk_kai=None if roles.cjk_kai is None else 9,
        cjk_system=None if roles.cjk_system is None else 10,
    )

    report = ComposeReport(
        summary=PdfWriteSummary(0, 0, 0),
        source_variant=header.variant,
        source_pages=header.page_count,
    )
    report.outline.unverified = resolved_options.include_bookmarks
    shared_contexts: ContextBank | None = None
    type3_stores = Type3Stores()

    while True:
        try:
            page = reader.next_page()
        except Caj2pdfError as err:
            raise doc_at.locate(Hnc8Stage.CONTAINER, err) from None
        if page is None:
            break
        page_at = _At.for_page(header, page)
        img_count = _admit_page_images(
            page,
            (_SIZE_OF_IMAGE_OBJECT, _SIZE_OF_BOOL),
            page_at,
            resolved_limits,
        )
        images: list[ImageObject] = []
        top_first: list[bool] = []
        while True:
            try:
                rec = reader.next_image()
            except Caj2pdfError as err:
                raise page_at.locate(Hnc8Stage.CONTAINER, err) from None
            if rec is None:
                break
            image_at = page_at.for_image(rec)
            payload_at = image_at.with_offset(rec.payload.offset)
            top_first.append(rec.record_type != 2)
            if rec.record_type == 0 and header.variant is not Variant.HN_B:
                if require_qm_table:
                    raise image_at.locate(
                        Hnc8Stage.HEADERS,
                        invalid("type-0 image requires a caller QM table"),
                    )
                t0_span = Type0Span(0, rec.payload.offset, rec.payload.length)
                try:
                    t0 = read_type0_info(counted, t0_span, resolved_limits, cancellation)
                except Caj2pdfError as err:
                    raise image_at.locate(Hnc8Stage.HEADERS, err) from None
                if shared_contexts is None:
                    try:
                        shared_contexts = ContextBank(CONTEXT_COUNT, limits=resolved_limits)
                    except Caj2pdfError as err:
                        raise image_at.locate(Hnc8Stage.DECODE, err) from None
                try:
                    payload = read_payload(
                        counted,
                        rec.payload.offset,
                        rec.payload.length,
                        resolved_limits,
                        cancellation,
                    )
                except Caj2pdfError as err:
                    raise payload_at.locate(Hnc8Stage.DECODE, err) from None
                try:
                    bw = document.begin_bilevel_image(
                        BilevelImageSpec(t0.width, t0.height, t0.dib_stride)
                    )
                except Caj2pdfError as err:
                    raise image_at.locate(Hnc8Stage.PDF, err) from None
                try:
                    dec = Type0Decoder(
                        payload,
                        t0_span,
                        bw,
                        contexts=shared_contexts,
                        limits=resolved_limits,
                        cancellation=cancellation,
                    )
                    while dec.decode_next_row():
                        pass
                    dec.finish()
                except Caj2pdfError as err:
                    raise image_at.locate(Hnc8Stage.DECODE, err) from None
                try:
                    images.append(bw.finish())
                except Caj2pdfError as err:
                    raise image_at.locate(Hnc8Stage.PDF, err) from None
                report.type0_images += 1
            elif rec.record_type == 3:
                checked_t3 = preflight_type3(
                    counted,
                    rec,
                    image_at,
                    resolved_options.text_header_policy,
                    resolved_limits,
                    cancellation,
                )
                try:
                    payload = read_payload(
                        counted,
                        rec.payload.offset,
                        rec.payload.length,
                        resolved_limits,
                        cancellation,
                    )
                except Caj2pdfError as err:
                    raise payload_at.locate(Hnc8Stage.DECODE, err) from None
                img_obj, _anomaly = emit_type3(
                    payload,
                    document,
                    type3_stores,
                    checked_t3,
                    image_at,
                    resolved_limits,
                    cancellation,
                )
                images.append(img_obj)
                report.type3_images += 1
            elif rec.record_type in (1, 2) and (
                rec.record_type == 2 or header.variant is not Variant.HN_B
            ):
                try:
                    jpeg_info = read_type2_jpeg_info(counted, rec, resolved_limits, cancellation)
                except Caj2pdfError as err:
                    raise image_at.locate(Hnc8Stage.HEADERS, err) from None
                encoding = (
                    ImageEncoding.JPEG_GRAY8
                    if jpeg_info.color is JpegColor.GRAY
                    else ImageEncoding.JPEG_RGB8
                )
                try:
                    images.append(
                        document.add_image(
                            counted,
                            rec.payload.offset,
                            rec.payload.length,
                            ImageSpec(jpeg_info.width, jpeg_info.height, encoding),
                        )
                    )
                except Caj2pdfError as err:
                    raise payload_at.locate(Hnc8Stage.PDF, err) from None
                report.jpeg_images += 1
            else:
                raise image_at.locate(
                    Hnc8Stage.HEADERS,
                    _unsupported_unlocated("image record type"),
                )

        try:
            page_idx = write_c8_native_page(
                reader,
                document,
                references,
                page_roles,
                symbol_glyphs,
                decoration_glyphs,
                page_aliases,
                images,
                top_first,
                links,
            )
        except Caj2pdfError as err:
            raise page_at.locate(Hnc8Stage.TEXT, err) from None
        report.output_pages = page_idx + 1
        if img_count == 0:
            report.no_image_pages += 1

    # Second pass: re-read metadata and stream subsets or full TrueType programs.
    for handle, f_src in zip(handles, fonts.sources, strict=True):
        counted_font = CountingSource(f_src.source, font_bytes)
        try:
            ot_font = OpenTypeFont.read(counted_font, f_src.face, resolved_limits, cancellation)
            document.embed_font_with_embedding(handle, ot_font, fonts.embedding)
        except Caj2pdfError as err:
            raise doc_at.locate(Hnc8Stage.PDF, err) from None

    report.application_info = app_report
    pkg = app_report.info
    info_entries: list[tuple[str, str | None]] = [
        ("CNKI_DOI", None if pkg is None else pkg.doi),
        ("CNKI_URL", None if pkg is None else pkg.url),
    ]
    try:
        summary = document.finish_with_info(info_entries)
    except Caj2pdfError as err:
        raise doc_at.locate(Hnc8Stage.PDF, err) from None

    summary.input_bytes_read = min(U64_MAX, input_bytes.value + font_bytes.value)
    report.summary = summary
    return report


def convert_document_pdf(
    source: RangedSource,
    sink: ByteSink,
    *,
    fonts: C8FontSources | None = None,
    options: ComposeOptions | None = None,
    limits: Limits | None = None,
    cancellation: Cancellation = NEVER_CANCEL,
    visitor: ComposeVisitor | None = None,
    require_qm_table: bool = False,
) -> ComposeReport:
    """Route an HN/C8 document between native and image composition (`compose/route.rs:88-121`)."""
    routing_bytes = ByteCounter(0)
    use_native = False
    if fonts is not None:
        routed_src = CountingSource(source, routing_bytes)
        use_native = uses_native_text(routed_src, limits, cancellation)
    if use_native and fonts is not None:
        report = convert_c8_native_pdf(
            source,
            sink,
            fonts,
            options=options,
            limits=limits,
            cancellation=cancellation,
            require_qm_table=require_qm_table,
        )
    else:
        report = convert_source_pages_pdf(
            source,
            sink,
            options=options,
            limits=limits,
            cancellation=cancellation,
            visitor=visitor,
            require_qm_table=require_qm_table,
        )
    report.summary.input_bytes_read = min(
        U64_MAX, report.summary.input_bytes_read + routing_bytes.value
    )
    return report


__all__ = [
    "C8FontSource",
    "C8FontSources",
    "convert_c8_native_pdf",
    "convert_document_pdf",
]
