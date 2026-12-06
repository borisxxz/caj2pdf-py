"""Ranged metadata access and embedding for static OpenType fonts and collections.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/pdf/font.rs` (MIT licence).
"""

from __future__ import annotations

import hashlib
import struct
from dataclasses import dataclass
from enum import Enum

from ...error import U32_MAX, invalid, limit
from ...iosrc import NEVER_CANCEL, Cancellation, RangedSource, read_exact_at
from ...limits import Limits
from .bands import detect_horizontal_bands, rectangles
from .cff import Cff, CffSubset, plan_cff
from .encoding import CharacterMap, Characters, GlyphCharacters, has_code, mark_code
from .full import FullFont, plan_full, write_full
from .subset import (
    FontProgram,
    Measure,
    SubsetOutput,
    SubsetPlan,
    plan_subset,
    write_subset,
)
from .tables import ParsedFace, Rect

MAX_TABLES = 128
MAX_FONT_METADATA_BYTES = 1024 * 1024
METADATA_TAGS: tuple[bytes, ...] = (
    b"head",
    b"hhea",
    b"maxp",
    b"cmap",
    b"hmtx",
    b"OS/2",
    b"post",
    b"name",
)
OUTLINE_TAGS: tuple[bytes, ...] = (
    b"glyf",
    b"loca",
    b"cvt ",
    b"fpgm",
    b"prep",
    b"CFF ",
)
_CFF_SLOT = 5
CHANGED = "font source changed after its metadata was read"
_PDF_DELIMITERS = frozenset(b"[](){}<>/%")
# Rust `size_of::<(u16, u16)>()` is 4 bytes.
_SIZE_OF_GLYPH_PAIR = 4


class FontEmbedding(Enum):
    """How used font programs are embedded into the emitted PDF."""

    SUBSET = "subset"
    FULL = "full"


@dataclass(frozen=True, slots=True)
class FontGlyph:
    """A Unicode glyph's ID and horizontal advance in font design units."""

    id: int
    advance: int


def permits_subset_embedding(version: int, fs_type: int) -> bool:
    """Whether an `OS/2` table permits subset embedding (`font.rs:70-73`)."""
    licensing = fs_type & 0xF
    return (licensing == 0 or (licensing & 0xC) != 0) and (
        version < 2 or (fs_type & 0x300) == 0
    )


def is_valid_postscript_name(name: str) -> bool:
    """1 to 63 printable ASCII bytes without PDF delimiters (`font.rs:403-408`)."""
    if not (1 <= len(name) <= 63):
        return False
    try:
        raw = name.encode("ascii")
    except UnicodeEncodeError:
        return False
    return all(33 <= b <= 126 and b not in _PDF_DELIMITERS for b in raw)


def _collection(header: bytes) -> tuple[int, int] | None:
    if header[:4] != b"ttcf":
        return None
    major = struct.unpack_from(">H", header, 4)[0]
    if major == 1:
        dsig = 0
    elif major == 2:
        dsig = 12
    else:
        raise invalid("unsupported TrueType collection version")
    faces = struct.unpack_from(">I", header, 8)[0]
    return (faces, dsig)


def _is_font_tag(header: bytes) -> bool:
    return header[:4] in (b"\x00\x01\x00\x00", b"true", b"OTTO")


def table_span(entry: bytes) -> tuple[int, int]:
    offset, length = struct.unpack_from(">II", entry, 8)
    return (offset, length)


def read_chunked(
    source: RangedSource,
    offset: int,
    length: int,
    limits: Limits,
    cancellation: Cancellation,
) -> bytes:
    """Read `length` bytes at `offset` in chunks of `limits.io_chunk_bytes`."""
    if length == 0:
        return b""
    chunk = limits.io_chunk_bytes
    if length <= chunk:
        return read_exact_at(source, offset, length, limits, cancellation)
    parts: list[bytes] = []
    done = 0
    while done < length:
        step = min(chunk, length - done)
        parts.append(read_exact_at(source, offset + done, step, limits, cancellation))
        done += step
    return b"".join(parts)


class OpenTypeFont:
    """Validated metadata and borrowed ranged source for one static OpenType face."""

    __slots__ = (
        "_cached_face",
        "_face_index",
        "cff",
        "collection",
        "directory",
        "face_base",
        "header",
        "outlines",
        "source",
        "subset_bytes_read",
        "tables",
    )

    def __init__(
        self,
        *,
        source: RangedSource,
        face_index: int,
        header: bytes,
        directory: list[bytes],
        face_base: int,
        collection: bool,
        tables: list[bytes],
        outlines: list[tuple[int, int] | None],
        cff: Cff | None,
    ) -> None:
        self.source = source
        self._face_index = face_index
        self.header = header
        self.directory = directory
        self.face_base = face_base
        self.collection = collection
        self.tables = tables
        self.outlines = outlines
        self.cff = cff
        self.subset_bytes_read = 0
        self._cached_face: ParsedFace | None = None

    @classmethod
    def read(
        cls,
        source: RangedSource,
        face: int,
        limits: Limits,
        cancellation: Cancellation = NEVER_CANCEL,
    ) -> OpenTypeFont:
        """Read face `face` of a standalone OpenType font or `ttcf` collection."""
        limits.validate()
        if face < 0 or face > U32_MAX:
            raise invalid("TrueType collection face index is out of range")
        source_size = source.size()
        limits.check_input_size(source_size)
        header = read_chunked(source, 0, 12, limits, cancellation)
        coll = _collection(header)
        if coll is not None:
            faces, dsig = coll
            if face >= faces:
                raise invalid("TrueType collection face index is out of range")
            off_raw = read_chunked(source, 12 + 4 * face, 4, limits, cancellation)
            base = struct.unpack(">I", off_raw)[0]
            header = read_chunked(source, base, 12, limits, cancellation)
            collection_end = 12 + 4 * faces + dsig
        elif face != 0:
            raise invalid("a standalone font has only face 0")
        else:
            base = 0
            collection_end = 0

        if not _is_font_tag(header):
            raise invalid("font must be an OpenType font or collection face")
        count = struct.unpack_from(">H", header, 4)[0]
        if count == 0 or count > MAX_TABLES:
            raise invalid("unsupported TrueType table count")

        directory_end = base + 12 + 16 * count
        directory: list[bytes] = []
        metadata_bytes = 0
        outlines: list[tuple[int, int] | None] = [None] * len(OUTLINE_TAGS)
        for i in range(count):
            entry = read_chunked(source, base + 12 + 16 * i, 16, limits, cancellation)
            tag = entry[:4]
            if i != 0 and directory[i - 1][:4] >= tag:
                raise invalid("TrueType table tags must be unique and sorted")
            if tag in (b"fvar", b"CFF2"):
                raise invalid("variable fonts are not supported")
            offset, length = table_span(entry)
            if (
                (offset < directory_end and base < offset + max(length, 1))
                or offset < collection_end
                or offset + length > source_size
            ):
                raise invalid("TrueType table range is outside the source")
            for prev in directory:
                start, prev_len = table_span(prev)
                if (
                    length != 0
                    and prev_len != 0
                    and offset < start + prev_len
                    and start < offset + length
                ):
                    raise invalid("TrueType table ranges overlap")
            if tag in OUTLINE_TAGS:
                outlines[OUTLINE_TAGS.index(tag)] = (offset, length)
            if tag in METADATA_TAGS:
                metadata_bytes += length
            directory.append(entry)

        is_truetype = outlines[0] is not None and outlines[1] is not None
        has_cff = outlines[_CFF_SLOT] is not None
        if is_truetype == has_cff:
            raise invalid("font needs either glyf and loca or CFF outlines")
        if metadata_bytes > MAX_FONT_METADATA_BYTES:
            raise limit("font metadata bytes", MAX_FONT_METADATA_BYTES, metadata_bytes)
        limits.check_allocation(metadata_bytes)

        by_tag = {entry[:4]: entry for entry in directory}
        tables: list[bytes] = []
        for tag in METADATA_TAGS:
            entry_opt = by_tag.get(tag)
            if entry_opt is None:
                raise invalid("required TrueType metadata table is missing")
            offset, length = table_span(entry_opt)
            tables.append(read_chunked(source, offset, length, limits, cancellation))

        font = cls(
            source=source,
            face_index=face,
            header=header,
            directory=directory,
            face_base=base,
            collection=(collection_end != 0),
            tables=tables,
            outlines=outlines,
            cff=None,
        )
        parsed = font.face()
        if (
            parsed.cmap is None
            or parsed.hmtx is None
            or parsed.os2 is None
            or parsed.post is None
        ):
            raise invalid("invalid required TrueType metadata table")
        if parsed.cmap.subtable_count > 16:
            raise limit("font character maps", 16, parsed.cmap.subtable_count)
        os2_raw = font.tables[5]
        permitted = len(os2_raw) >= 10 and permits_subset_embedding(
            struct.unpack_from(">H", os2_raw, 0)[0],
            struct.unpack_from(">H", os2_raw, 8)[0],
        )
        if not permitted:
            raise invalid("font metadata does not permit subset embedding")
        cff_span = font.outlines[_CFF_SLOT]
        if cff_span is not None:
            font.cff = Cff.read(source, cff_span, parsed.number_of_glyphs, limits, cancellation)
        return font

    @classmethod
    def face_count(
        cls,
        source: RangedSource,
        limits: Limits,
        cancellation: Cancellation = NEVER_CANCEL,
    ) -> int:
        """Declared face count of a collection, or 1 for a standalone font."""
        limits.validate()
        limits.check_input_size(source.size())
        header = read_chunked(source, 0, 12, limits, cancellation)
        coll = _collection(header)
        if coll is not None:
            return coll[0]
        if _is_font_tag(header):
            return 1
        raise invalid("font must be an OpenType font or collection face")

    def face(self) -> ParsedFace:
        """Parse (and cache) the eight retained metadata tables."""
        if self._cached_face is None:
            self._cached_face = ParsedFace.from_raw_tables(self.tables)
        return self._cached_face

    def invalidate_cache(self) -> None:
        """Clear cached parsed face after mutating `tables` in tests."""
        self._cached_face = None

    def units_per_em(self) -> int:
        return self.face().units_per_em

    def glyph(self, character: str) -> FontGlyph:
        """Look up `character`, refusing `.notdef` and missing metrics."""
        parsed = self.face()
        gid = parsed.glyph_index(character)
        if gid is None or gid == 0 or gid >= parsed.number_of_glyphs:
            raise invalid("font has no glyph for the requested character")
        advance = parsed.glyph_hor_advance(gid)
        if advance is None:
            raise invalid("font glyph has no horizontal advance")
        return FontGlyph(id=gid, advance=advance)

    def checksum_adjustment(self) -> int:
        head = self.tables[0]
        if len(head) < 12:
            raise invalid("invalid required TrueType face metadata")
        return int(struct.unpack_from(">I", head, 8)[0])

    def is_cff(self) -> bool:
        return self.cff is not None

    def outline_span(self, slot: int) -> tuple[int, int]:
        span = self.outlines[slot]
        return span if span is not None else (0, 0)

    def fetch(
        self,
        offset: int,
        length: int,
        limits: Limits,
        cancellation: Cancellation,
    ) -> bytes:
        data = read_chunked(self.source, offset, length, limits, cancellation)
        self.subset_bytes_read += length
        return data

    def fingerprint(self) -> bytes:
        """SHA-256 digest of face directory, retained metadata, and outline ranges."""
        digest = hashlib.sha256()
        digest.update(struct.pack(">I", self._face_index))
        digest.update(self.header)
        for entry in self.directory:
            digest.update(entry)
        for table in self.tables:
            digest.update(struct.pack(">Q", len(table)))
            digest.update(table)
        for span in self.outlines:
            if span is not None:
                digest.update(struct.pack(">QQ", span[0], span[1]))
        return digest.digest()

    def used_glyphs(self, used: Characters, limits: Limits) -> list[tuple[int, int]]:
        """Return `(glyph_id, cid)` for each used character in ascending CID order."""
        parsed = self.face()
        count = parsed.number_of_glyphs
        length = used.count()
        limits.check_allocation(length * _SIZE_OF_GLYPH_PAIR)
        glyphs: list[tuple[int, int]] = []
        for code in used.codes():
            ch = used.glyph(code)
            gid = parsed.glyph_index(ch) if ch is not None else None
            if gid is None or gid == 0 or gid >= count:
                raise invalid(CHANGED)
            glyphs.append((gid, code))
        return glyphs

    def postscript_name(self) -> str:
        """Validated Unicode PostScript name (name ID 6), 1..=63 PDF-safe ASCII bytes."""
        parsed = self.face()
        record = next((r for r in parsed.names if r.name_id == 6 and r.is_unicode()), None)
        if record is None:
            raise invalid("font requires a Unicode PostScript name")
        if len(record.raw) == 0 or len(record.raw) > 126 or len(record.raw) % 2 != 0:
            raise invalid("font PostScript name must have 1 to 63 ASCII characters")
        name = record.decode_utf16()
        if name is None:
            raise invalid("font PostScript name is invalid UTF-16")
        if not is_valid_postscript_name(name):
            raise invalid("font PostScript name contains invalid characters")
        return name

    def horizontal_bands(
        self,
        character: str,
        limits: Limits,
        cancellation: Cancellation = NEVER_CANCEL,
    ) -> bool:
        return detect_horizontal_bands(self, character, limits, cancellation)

    def subset(
        self,
        used: Characters,
        max_length: int,
        limits: Limits,
        cancellation: Cancellation = NEVER_CANCEL,
    ) -> FontProgram:
        if self.cff is not None:
            return FontProgram.from_cff(
                plan_cff(self, self.cff, used, max_length, limits, cancellation)
            )
        return FontProgram.from_truetype(
            plan_subset(self, used, max_length, limits, cancellation)
        )

    def plan_full(
        self,
        max_length: int,
        limits: Limits,
        cancellation: Cancellation = NEVER_CANCEL,
    ) -> FullFont:
        return plan_full(self, max_length, limits, cancellation)

    def write(
        self,
        program: FontProgram,
        output: SubsetOutput,
        limits: Limits,
        cancellation: Cancellation = NEVER_CANCEL,
    ) -> None:
        if program.truetype is not None:
            write_subset(self, program.truetype, output, limits, cancellation)
        elif program.full is not None:
            write_full(self, program.full, output, limits, cancellation)
        else:
            assert program.cff is not None
            for part in program.cff.parts():
                output.put(part)


__all__ = [
    "CHANGED",
    "MAX_FONT_METADATA_BYTES",
    "MAX_TABLES",
    "METADATA_TAGS",
    "OUTLINE_TAGS",
    "Cff",
    "CffSubset",
    "CharacterMap",
    "Characters",
    "FontEmbedding",
    "FontGlyph",
    "FontProgram",
    "FullFont",
    "GlyphCharacters",
    "Measure",
    "OpenTypeFont",
    "ParsedFace",
    "Rect",
    "SubsetOutput",
    "SubsetPlan",
    "has_code",
    "is_valid_postscript_name",
    "mark_code",
    "permits_subset_embedding",
    "plan_cff",
    "plan_full",
    "plan_subset",
    "read_chunked",
    "rectangles",
    "table_span",
    "write_full",
    "write_subset",
]
