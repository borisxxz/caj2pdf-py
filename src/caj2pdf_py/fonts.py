"""External OpenType font discovery, argument parsing, and safe handle management.

Zero font bytes are bundled with `caj2pdf-py`. This module locates and opens
caller-supplied font files, CAJViewer `Resource/cajfonts` directories, role-stem
directories (`cjk.ttf`, `latin.ttf`, ... matching `caj2pdf-cli --fonts DIR`),
or verified external `caj2pdf-fonts-v1.bin` packs, keeping open file handles so
the CLI can guard them against `--force` overwrite via `os.path.samestat`.

Intentional embedding default: `configure_bundled_fonts()` retains `FULL` to
match `caj2pdf-rust`, whereas directory/CLI/batch preset loaders default to
`FontEmbedding.SUBSET` (~300 KB vs ~22 MB per PDF) unless `--font-embedding full`
is explicitly passed.
"""

from __future__ import annotations

import errno
import os
import stat as statmod
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO

from .core.bundled_fonts import (
    PACK_SIZE,
    RESOURCE_SPECS,
    RESOURCES,
    configure_bundled_fonts,
    configure_cajviewer_fonts,
    verify_font_pack,
)
from .core.convert import Fonts
from .core.error import (
    U32_MAX,
    Caj2pdfError,
    ErrorKind,
    Hnc8Context,
    Hnc8Stage,
    invalid,
)
from .core.hnc8.native_glyphs import (
    MAX_NATIVE_FONT_GLYPHS,
    SIZE_OF_NATIVE_FONT_GLYPH_ALIAS,
    NativeFontGlyphAlias,
)
from .core.hnc8.native_page import (
    C8_DEFAULT_DECORATION_ALIAS,
    C8PageFonts,
    NativeDecorationGlyph,
    NativeSymbolGlyph,
    SymbolFontIdentity,
)
from .core.iosrc import NEVER_CANCEL, Cancellation, FileSource, RangedSource
from .core.limits import Limits
from .core.pdf import FontEmbedding, OpenTypeFont

FONT_ROLE_NAMES: tuple[str, ...] = (
    "cjk",
    "latin",
    "alternate-latin",
    "decoration",
    "symbols",
    "latin-state3",
    "latin-state28",
    "latin-state31",
    "cjk-sans",
    "cjk-kai",
    "cjk-system",
)
_FONT_EXTENSIONS: tuple[str, ...] = ("ttf", "otf", "ttc")
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")
_VALID_DECO_STRINGS = frozenset(("1", "2", "46", "117"))


class FontLoadError(Exception):
    """Raised when external font flags or files cannot be parsed or opened."""

    def __init__(self, message: str, *, is_usage: bool = False) -> None:
        super().__init__(message)
        self.message = message
        self.is_usage = is_usage


class _SubRangeSource:
    """Ranged slice over an existing `FileSource` (for external font packs)."""

    def __init__(self, inner: RangedSource, offset: int, size: int) -> None:
        self._inner = inner
        self._offset = offset
        self._size = size

    def size(self) -> int:
        return self._size

    def read_at(self, offset: int, length: int) -> bytes:
        if offset < 0 or offset > self._size:
            raise invalid("read starts beyond source size")
        count = min(length, self._size - offset)
        if count == 0:
            return b""
        return self._inner.read_at(self._offset + offset, count)


@dataclass
class OpenedFonts:
    """Open font handles paired with the core `Fonts` structure."""

    fonts: Fonts
    protected: list[tuple[str, BinaryIO]] = field(default_factory=list)
    _handles: list[BinaryIO] = field(default_factory=list)

    def close(self) -> None:
        for handle in self._handles:
            try:
                handle.close()
            except OSError:
                pass
        self._handles.clear()
        self.protected.clear()

    def __enter__(self) -> OpenedFonts:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


@dataclass(frozen=True)
class CliFontSpec:
    """Parsed native font flags from `caj2pdf convert`."""

    fonts_dir: str | None = None
    role_specs: tuple[tuple[str, str], ...] = ()
    embedding: FontEmbedding | None = None
    glyph_aliases: tuple[str, ...] = ()
    decoration_char: str | None = None
    decoration_glyphs: tuple[str, ...] = ()
    decoration_identity: str | None = None
    symbol_glyphs: tuple[str, ...] = ()
    symbol_identity: str | None = None
    no_system_fonts: bool = False

    def has_explicit_sources(self) -> bool:
        return self.fonts_dir is not None or bool(self.role_specs)

    def has_dependent_options(self) -> bool:
        return (
            self.embedding is FontEmbedding.FULL
            or bool(self.glyph_aliases)
            or self.decoration_char is not None
            or bool(self.decoration_glyphs)
            or self.decoration_identity is not None
            or bool(self.symbol_glyphs)
            or self.symbol_identity is not None
        )

    def is_preset_only(self) -> bool:
        """True when only `--fonts PATH` (plus optional embedding/no-system-fonts) is given."""
        return (
            self.fonts_dir is not None
            and not self.role_specs
            and not self.glyph_aliases
            and not self.decoration_glyphs
            and not self.symbol_glyphs
            and self.decoration_char is None
            and self.decoration_identity is None
            and self.symbol_identity is None
        )


def parse_bmp_char(raw: str, label: str, *, allow_escape: bool = True) -> str:
    """Parse one BMP scalar literal or exact uppercase `U+XXXX` escape (`command.rs:296-336`)."""
    if allow_escape and raw.startswith("U+"):
        hex_part = raw[2:]
        if len(hex_part) != 4 or not all(c in _HEX_DIGITS for c in hex_part):
            raise FontLoadError(f"invalid {label} Unicode code point '{raw}'", is_usage=True)
        cp = int(hex_part, 16)
        if 0xD800 <= cp <= 0xDFFF:
            raise FontLoadError(f"{label} must be a BMP scalar, got '{raw}'", is_usage=True)
        return chr(cp)
    if len(raw) != 1 or ord(raw) > 0xFFFF or 0xD800 <= ord(raw) <= 0xDFFF:
        expect = "one BMP character or U+XXXX" if allow_escape else "one BMP Unicode scalar"
        raise FontLoadError(f"{label} requires {expect}", is_usage=True)
    return raw


def parse_font_path_and_face(raw: str, flag: str) -> tuple[str, int]:
    """Split `FILE` or `FILE#N` collection face syntax (`hnc8.rs:265-286`).

    A literal file whose name ends in `#<digits>` is opened as face 0 without splitting.
    """
    if not raw or raw == "-":
        raise FontLoadError(
            f"{flag} requires a nonempty file path, not standard input", is_usage=True
        )
    try:
        literal_exists = Path(raw).exists()
    except OSError:
        literal_exists = False
    if not literal_exists:
        path_part, sep, face_part = raw.rpartition("#")
        if sep and path_part and face_part.isascii() and face_part.isdigit():
            face = int(face_part)
            if face > U32_MAX:
                raise FontLoadError(
                    f"{flag} face index overflows u32: '{face_part}'", is_usage=False
                )
            return path_part, face
    return raw, 0


def parse_font_identity(raw: str, flag: str) -> SymbolFontIdentity:
    """Parse `POSTSCRIPT_NAME:XXXXXXXX` (8 hex digits)."""
    name, sep, hex_csum = raw.rpartition(":")
    if (
        not sep
        or not SymbolFontIdentity.is_valid_postscript_name(name)
        or len(hex_csum) != 8
        or not all(c in _HEX_DIGITS for c in hex_csum)
    ):
        raise FontLoadError(
            f"{flag} requires NAME:XXXXXXXX (valid PostScript name and 8 hex digits)",
            is_usage=True,
        )
    return SymbolFontIdentity(checksum_adjustment=int(hex_csum, 16), postscript_name=name)


def _stat_path(path: Path) -> os.stat_result | None:
    try:
        return os.stat(path)
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            return None
        raise FontLoadError(f"cannot access font path '{path}': {exc}") from exc


def _find_windows_simsun() -> Path | None:
    if sys.platform != "win32":
        return None
    windir = os.environ.get("WINDIR") or os.environ.get("SystemRoot") or r"C:\Windows"
    for candidate in (Path(windir) / "Fonts" / "simsun.ttc", Path(windir) / "Fonts" / "SIMSUN.TTC"):
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


def _cajviewer_dir_state(directory: Path) -> tuple[bool, list[str]]:
    """Return `(has_any_required_file, missing_required_filenames)` for `directory`."""
    try:
        names = {p.name.lower() for p in directory.iterdir() if p.is_file()}
    except OSError as exc:
        raise FontLoadError(f"cannot list font directory '{directory}': {exc}") from exc
    required_specs = RESOURCE_SPECS[:10]
    has_any = any(spec.filename.lower() in names for spec in required_specs)
    missing = sorted(
        {spec.filename for spec in required_specs if spec.filename.lower() not in names}
    )
    return has_any, missing


def _has_role_stem_pair(directory: Path) -> bool:
    for role in ("cjk", "latin"):
        if not any((directory / f"{role}.{ext}").is_file() for ext in _FONT_EXTENSIONS):
            return False
    return True


def font_source_issue(path: Path) -> str | None:
    """Explain missing font resources without loading fonts or disclosing host paths."""
    try:
        st = _stat_path(path)
        if st is None:
            return "字体目录或字体包不存在。"
        if statmod.S_ISREG(st.st_mode):
            if st.st_size != PACK_SIZE:
                return (
                    "请选择完整的 caj2pdf-fonts-v1.bin 字体包。"
                    "使用单个字体文件时，请改选同时含 cjk.* 和 latin.* 的目录。"
                )
            return None
        if not statmod.S_ISDIR(st.st_mode):
            return "请指定字体目录或字体包。"
        has_any, missing = _cajviewer_dir_state(path)
        if has_any and not missing:
            return None
        roles = _scan_role_stem_dir(path)
        needed = [f"{role}.*" for role in ("cjk", "latin") if role not in roles]
        if not needed:
            return None
        if has_any:
            return "CAJViewer 字体目录缺少 " + "、".join(missing) + "。"
        return "自备字体目录缺少 " + " 和 ".join(needed) + "，支持 .ttf、.otf、.ttc。"
    except (FontLoadError, OSError, ValueError):
        return "无法读取所选字体，请检查路径、文件类型和读取权限。"


def unreadable_font(
    opened: OpenedFonts | None,
    error: Caj2pdfError,
    limits: Limits,
    cancellation: Cancellation,
) -> str | None:
    """Distinguish a failed OpenType read from a damaged document on preflight.

    The core assigns both to the document's preflight stage. Recheck only an
    ambiguous failure, using the same handles, limits and cancellation.
    """
    if (
        opened is None
        or opened.fonts.roles is None
        or not isinstance(error.context, Hnc8Context)
        or error.context.stage is not Hnc8Stage.PREFLIGHT
        or error.kind not in (
            ErrorKind.MALFORMED, ErrorKind.TRUNCATED, ErrorKind.UNSUPPORTED_FORMAT
        )
    ):
        return None
    for index, source in enumerate(opened.fonts.sources):
        try:
            OpenTypeFont.read(source.source, source.face, limits, cancellation)
        except Caj2pdfError as exc:
            if exc.kind != error.kind:
                return None
            if index == opened.fonts.roles.cjk:
                return "cjk"
            if index == opened.fonts.roles.latin:
                return "latin"
            return f"#{index + 1}"
    return None


def is_preset_font_source(path: Path) -> bool:
    """Return True if `path` is a font pack file or a complete CAJViewer directory."""
    st = _stat_path(path)
    if st is None:
        return False
    if statmod.S_ISREG(st.st_mode):
        return True
    if statmod.S_ISDIR(st.st_mode):
        has_any, missing = _cajviewer_dir_state(path)
        return has_any and not missing
    return False


def find_env_font_dir() -> str:
    """Locate the first usable font pack or font directory in `CAJ2PDF_FONT_DIRS`."""
    raw = os.environ.get("CAJ2PDF_FONT_DIRS", "")
    if not raw:
        return ""
    for item in raw.split(os.pathsep):
        cleaned = item.strip()
        if not cleaned:
            continue
        candidate = Path(cleaned)
        try:
            st = os.stat(candidate)
            if statmod.S_ISREG(st.st_mode) and st.st_size == PACK_SIZE:
                return str(candidate)
            if statmod.S_ISDIR(st.st_mode):
                names = {p.name.lower() for p in candidate.iterdir() if p.is_file()}
                required = {spec.filename.lower() for spec in RESOURCE_SPECS[:10]}
                if required.issubset(names) or _has_role_stem_pair(candidate):
                    return str(candidate)
        except OSError:
            continue
    return ""


def _open_file_handle(path: Path) -> BinaryIO:
    st = _stat_path(path)
    if st is not None and statmod.S_ISDIR(st.st_mode):
        raise FontLoadError(f"font path '{path}' is a directory")
    try:
        return open(path, "rb")
    except OSError as exc:
        raise FontLoadError(f"cannot read font '{path}': {exc}") from exc


def open_font_pack(
    pack_path: Path,
    mode: int,
    limits: Limits,
    cancellation: Cancellation = NEVER_CANCEL,
    *,
    embedding: FontEmbedding = FontEmbedding.FULL,
) -> OpenedFonts:
    """Open and SHA-256 verify an external `caj2pdf-fonts-v1.bin` pack file."""
    from .core.hnc8.compose_native import C8FontSource

    handle = _open_file_handle(pack_path)
    opened = OpenedFonts(
        fonts=Fonts(),
        protected=[(f"'{pack_path}'", handle)],
        _handles=[handle],
    )
    try:
        base_src = FileSource(handle)
        verify_font_pack(base_src, limits, cancellation)
        opened.fonts.sources = [
            C8FontSource(_SubRangeSource(base_src, off, size), 0) for off, size in RESOURCES
        ]
        configure_bundled_fonts(opened.fonts, mode, limits)
        opened.fonts.embedding = embedding
    except BaseException:
        opened.close()
        raise
    return opened


def open_cajviewer_font_dir(
    font_dir: Path,
    mode: int,
    limits: Limits,
    *,
    embedding: FontEmbedding = FontEmbedding.SUBSET,
    include_system_simsun: bool = True,
) -> OpenedFonts:
    """Open an installed CAJViewer `Resource/cajfonts` directory and apply measured presets."""
    from .core.hnc8.compose_native import C8FontSource

    st = _stat_path(font_dir)
    if st is None or not statmod.S_ISDIR(st.st_mode):
        raise FontLoadError(f"font directory '{font_dir}' does not exist")
    try:
        by_lower = {p.name.lower(): p for p in font_dir.iterdir() if p.is_file()}
    except OSError as exc:
        raise FontLoadError(f"cannot list font directory '{font_dir}': {exc}") from exc

    missing = sorted(
        {spec.filename for spec in RESOURCE_SPECS[:10] if spec.filename.lower() not in by_lower}
    )
    if missing:
        raise FontLoadError(
            f"font directory '{font_dir}' is missing required CAJViewer fonts: "
            + ", ".join(missing)
        )

    sys_path = by_lower.get("cjk-system.ttc") or by_lower.get("simsun.ttc")
    if sys_path is None and include_system_simsun:
        sys_path = _find_windows_simsun()

    opened = OpenedFonts(fonts=Fonts())
    open_by_path: dict[Path, FileSource] = {}
    try:
        sources: list[C8FontSource] = []
        for spec in RESOURCE_SPECS[:10]:
            fpath = by_lower[spec.filename.lower()]
            fsrc = open_by_path.get(fpath)
            if fsrc is None:
                fh = _open_file_handle(fpath)
                opened._handles.append(fh)
                opened.protected.append((f"'{fpath}'", fh))
                fsrc = FileSource(fh)
                open_by_path[fpath] = fsrc
            sources.append(C8FontSource(fsrc, 0))
        if sys_path is not None:
            sfh = _open_file_handle(sys_path)
            opened._handles.append(sfh)
            opened.protected.append((f"'{sys_path}'", sfh))
            sources.append(C8FontSource(FileSource(sfh), 0))
        opened.fonts.sources = sources
        if len(sources) == len(RESOURCES) and sources[10].source.size() == RESOURCES[10][1]:
            configure_bundled_fonts(opened.fonts, mode, limits)
            opened.fonts.embedding = embedding
        else:
            configure_cajviewer_fonts(opened.fonts, mode, limits, embedding=embedding)
    except BaseException:
        opened.close()
        raise
    return opened


def open_fonts_from_dir(
    font_dir: Path,
    mode: int | None,
    limits: Limits,
    cancellation: Cancellation = NEVER_CANCEL,
    *,
    embedding: FontEmbedding = FontEmbedding.SUBSET,
    include_system_simsun: bool = True,
    is_auto: bool = False,
) -> OpenedFonts:
    """Open either a `caj2pdf-fonts-v1.bin` file, a CAJViewer dir, or a role-stem dir."""
    st = _stat_path(font_dir)
    if st is None:
        raise FontLoadError(f"font directory '{font_dir}' does not exist")
    if statmod.S_ISREG(st.st_mode) and mode in (0, 2):
        assert mode is not None
        return open_font_pack(font_dir, mode, limits, cancellation, embedding=embedding)
    if statmod.S_ISDIR(st.st_mode) and mode in (0, 2):
        assert mode is not None
        has_any, missing = _cajviewer_dir_state(font_dir)
        if has_any and not missing:
            return open_cajviewer_font_dir(
                font_dir,
                mode,
                limits,
                embedding=embedding,
                include_system_simsun=include_system_simsun,
            )
        if has_any and missing and not _has_role_stem_pair(font_dir):
            raise FontLoadError(
                f"font directory '{font_dir}' is missing required CAJViewer fonts: "
                + ", ".join(missing)
            )
    spec = CliFontSpec(fonts_dir=str(font_dir), embedding=embedding)
    try:
        return open_cli_fonts(spec, mode, limits, cancellation)
    except FontLoadError as exc:
        if is_auto and exc.is_usage:
            raise FontLoadError(exc.message, is_usage=False) from exc
        raise


def _scan_role_stem_dir(directory: Path) -> dict[str, tuple[str, int]]:
    st_dir = _stat_path(directory)
    if st_dir is None or not statmod.S_ISDIR(st_dir.st_mode):
        raise FontLoadError(f"font directory '{directory}' does not exist")
    found: dict[str, tuple[str, int]] = {}
    for role in FONT_ROLE_NAMES:
        for ext in _FONT_EXTENSIONS:
            candidate = directory / f"{role}.{ext}"
            try:
                st = os.stat(candidate)
            except OSError as exc:
                if exc.errno in (errno.ENOENT, errno.ENOTDIR):
                    continue
                raise FontLoadError(f"cannot read font '{candidate}': {exc}") from exc
            if statmod.S_ISDIR(st.st_mode):
                raise FontLoadError(f"font path '{candidate}' is a directory")
            found[role] = (str(candidate), 0)
            break
    return found


def open_cli_fonts(
    spec: CliFontSpec,
    mode: int | None,
    limits: Limits,
    cancellation: Cancellation = NEVER_CANCEL,
) -> OpenedFonts:
    """Resolve and open explicit CLI font options (`hnc8.rs`)."""
    from .core.hnc8.compose_native import C8FontSource

    if not spec.has_explicit_sources():
        raise FontLoadError("no explicit font sources specified", is_usage=True)

    # Pure external pack or CAJViewer `Resource/cajfonts` directory without manual overrides.
    if spec.is_preset_only():
        assert spec.fonts_dir is not None
        dir_path = Path(spec.fonts_dir)
        st = _stat_path(dir_path)
        if st is None:
            raise FontLoadError(f"font directory '{dir_path}' does not exist")
        emb = FontEmbedding.SUBSET if spec.embedding is None else spec.embedding
        if statmod.S_ISREG(st.st_mode):
            if mode in (0, 2):
                assert mode is not None
                return open_font_pack(dir_path, mode, limits, cancellation, embedding=emb)
            # Still validate non-matching file when caller invokes `open_cli_fonts` directly.
            raise FontLoadError(f"font pack '{dir_path}' requires a native C8 or HN-B document")
        if statmod.S_ISDIR(st.st_mode) and mode in (0, 2):
            assert mode is not None
            has_any, missing = _cajviewer_dir_state(dir_path)
            if has_any and not missing:
                return open_cajviewer_font_dir(
                    dir_path,
                    mode,
                    limits,
                    embedding=emb,
                    include_system_simsun=not spec.no_system_fonts,
                )
            if has_any and missing and not _has_role_stem_pair(dir_path):
                raise FontLoadError(
                    f"font directory '{dir_path}' is missing required CAJViewer fonts: "
                    + ", ".join(missing)
                )

    role_map: dict[str, tuple[str, int]] = {}
    if spec.fonts_dir is not None:
        role_map.update(_scan_role_stem_dir(Path(spec.fonts_dir)))
    for role, raw in spec.role_specs:
        role_map[role] = parse_font_path_and_face(raw, f"--font-{role}")

    missing_is_usage = spec.fonts_dir is None
    if "cjk" not in role_map or "latin" not in role_map:
        raise FontLoadError(
            "native C8/HN-B fonts require --font-cjk and --font-latin, or --fonts DIR "
            "containing cjk.* and latin.*",
            is_usage=missing_is_usage,
        )

    if spec.decoration_char is not None and "decoration" not in role_map:
        raise FontLoadError(
            "--decoration-char requires a decoration font role", is_usage=missing_is_usage
        )
    deco_char = (
        C8_DEFAULT_DECORATION_ALIAS
        if spec.decoration_char is None
        else parse_bmp_char(spec.decoration_char, "--decoration-char", allow_escape=False)
    )

    if spec.decoration_glyphs and "decoration" not in role_map:
        raise FontLoadError(
            "--decoration-glyph requires a decoration font role", is_usage=missing_is_usage
        )
    if spec.decoration_identity is not None and not spec.decoration_glyphs:
        raise FontLoadError("--decoration-font-identity requires --decoration-glyph", is_usage=True)
    if len(spec.decoration_glyphs) > 4:
        raise FontLoadError("--decoration-glyph accepts at most four entries", is_usage=True)
    deco_glyphs: list[NativeDecorationGlyph] = []
    seen_deco: set[int] = set()
    for raw_d in spec.decoration_glyphs:
        val_str, sep, ch_str = raw_d.partition("=")
        if not sep or val_str not in _VALID_DECO_STRINGS:
            raise FontLoadError(
                "--decoration-glyph requires VALUE=CHAR: 1, 2, 46 or 117 and one BMP "
                f"character or U+XXXX, got '{raw_d}'",
                is_usage=True,
            )
        val = int(val_str)
        if val in seen_deco:
            raise FontLoadError(
                f"duplicate --decoration-glyph value '{val_str}'",
                is_usage=True,
            )
        seen_deco.add(val)
        deco_glyphs.append(NativeDecorationGlyph(val, parse_bmp_char(ch_str, "--decoration-glyph")))
    deco_id = (
        None
        if spec.decoration_identity is None
        else parse_font_identity(spec.decoration_identity, "--decoration-font-identity")
    )

    if spec.symbol_glyphs and "symbols" not in role_map:
        raise FontLoadError(
            "--symbol-glyph requires a symbols font role", is_usage=missing_is_usage
        )
    if spec.symbol_identity is not None and not spec.symbol_glyphs:
        raise FontLoadError("--symbol-font-identity requires --symbol-glyph", is_usage=True)
    # Match `command.rs:314-336`: check syntax only here; core validates code admission & dupes.
    sym_glyphs: list[NativeSymbolGlyph] = []
    for raw_s in spec.symbol_glyphs:
        code_str, sep, ch_str = raw_s.partition("=")
        if not sep or len(code_str) != 4 or not all(c in _HEX_DIGITS for c in code_str):
            raise FontLoadError(
                "--symbol-glyph requires CODE=CHAR: four hex digits and one BMP character "
                f"or U+XXXX, got '{raw_s}'",
                is_usage=True,
            )
        sym_glyphs.append(
            NativeSymbolGlyph(int(code_str, 16), parse_bmp_char(ch_str, "--symbol-glyph"))
        )
    sym_id = (
        None
        if spec.symbol_identity is None
        else parse_font_identity(spec.symbol_identity, "--symbol-font-identity")
    )

    if len(spec.glyph_aliases) > MAX_NATIVE_FONT_GLYPHS:
        raise FontLoadError(
            f"too many --font-glyph entries (maximum {MAX_NATIVE_FONT_GLYPHS})",
            is_usage=True,
        )
    if spec.glyph_aliases:
        limits.check_allocation(len(spec.glyph_aliases) * SIZE_OF_NATIVE_FONT_GLYPH_ALIAS)

    opened = OpenedFonts(fonts=Fonts())
    slot_by_key: dict[tuple[str, int], int] = {}
    file_src_by_path: dict[str, FileSource] = {}
    role_index: dict[str, int] = {}
    try:
        for role in FONT_ROLE_NAMES:
            entry = role_map.get(role)
            if entry is None:
                continue
            path_str, face = entry
            key = (path_str, face)
            slot = slot_by_key.get(key)
            if slot is None:
                fsrc = file_src_by_path.get(path_str)
                if fsrc is None:
                    fh = _open_file_handle(Path(path_str))
                    opened._handles.append(fh)
                    opened.protected.append((f"'{path_str}'", fh))
                    fsrc = FileSource(fh)
                    file_src_by_path[path_str] = fsrc
                slot = len(opened.fonts.sources)
                opened.fonts.sources.append(C8FontSource(fsrc, face))
                slot_by_key[key] = slot
            role_index[role] = slot

        parsed_aliases: list[NativeFontGlyphAlias] = []
        for raw_a in spec.glyph_aliases:
            role_part, sep1, rest = raw_a.partition(":")
            ch_part, sep2, gl_part = rest.partition("=")
            if not sep1 or not sep2 or role_part not in FONT_ROLE_NAMES:
                raise FontLoadError(
                    f"--font-glyph requires ROLE:CHAR=GLYPH, got '{raw_a}'", is_usage=True
                )
            if role_part not in role_index:
                raise FontLoadError(
                    f"--font-glyph references unconfigured role '{role_part}'",
                    is_usage=missing_is_usage,
                )
            parsed_aliases.append(
                NativeFontGlyphAlias(
                    font=role_index[role_part],
                    character=parse_bmp_char(ch_part, "--font-glyph character"),
                    glyph=parse_bmp_char(gl_part, "--font-glyph target"),
                )
            )
        parsed_aliases.sort(key=lambda a: (a.font, a.character))
        for i in range(1, len(parsed_aliases)):
            prev, curr = parsed_aliases[i - 1], parsed_aliases[i]
            if (prev.font, prev.character) == (curr.font, curr.character):
                raise FontLoadError(
                    f"duplicate --font-glyph entry for U+{ord(curr.character):04X}",
                    is_usage=True,
                )

        opened.fonts.roles = C8PageFonts(
            cjk=role_index["cjk"],
            latin=role_index["latin"],
            alternate_latin=role_index.get("alternate-latin"),
            decoration=(
                None if "decoration" not in role_index else (role_index["decoration"], deco_char)
            ),
            symbols=role_index.get("symbols"),
            latin_state3=role_index.get("latin-state3"),
            latin_state28=role_index.get("latin-state28"),
            latin_state31=role_index.get("latin-state31"),
            cjk_sans=role_index.get("cjk-sans"),
            cjk_kai=role_index.get("cjk-kai"),
            cjk_system=role_index.get("cjk-system"),
        )
        opened.fonts.embedding = (
            FontEmbedding.SUBSET if spec.embedding is None else spec.embedding
        )
        opened.fonts.glyph_aliases = parsed_aliases
        opened.fonts.symbol_glyphs = sym_glyphs
        opened.fonts.symbol_font = sym_id
        opened.fonts.decoration_glyphs = deco_glyphs
        opened.fonts.decoration_font = deco_id
    except BaseException:
        opened.close()
        raise
    return opened


__all__ = [
    "FONT_ROLE_NAMES",
    "CliFontSpec",
    "FontLoadError",
    "OpenedFonts",
    "find_env_font_dir",
    "is_preset_font_source",
    "open_cajviewer_font_dir",
    "open_cli_fonts",
    "open_font_pack",
    "open_fonts_from_dir",
    "parse_bmp_char",
    "parse_font_identity",
    "parse_font_path_and_face",
]
