"""Bounded discovery of installed fonts for native C8/HN-B text.

Face names, priority and bounds follow rwv/caj2pdf-rust 5d5b3e4,
crates/caj2pdf-cli/src/system_fonts.rs (MIT, see LICENSE).
"""

from __future__ import annotations

import os
import stat
import sys
from collections.abc import Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path

from .core.convert import Fonts
from .core.error import Caj2pdfError, OperationCancelledError
from .core.hnc8.compose_native import C8FontSource
from .core.hnc8.native_page import C8PageFonts
from .core.iosrc import Cancellation, FileSource, check_cancelled
from .core.limits import Limits
from .core.pdf import OpenTypeFont
from .fonts import OpenedFonts

MAX_ENTRIES = 20_000
MAX_DEPTH = 6
MAX_FACES = 64

# Listed filenames are only hints. The actual face must match the PostScript name.
_CJK = {
    "NotoSerifCJKsc-Regular": ("NotoSerifCJK-Regular.ttc", "NotoSerifCJKsc-Regular.otf"),
    "SourceHanSerifSC-Regular": ("SourceHanSerif-Regular.ttc", "SourceHanSerifSC-Regular.otf"),
    "SimSun": ("simsun.ttc",),
    "STSongti-SC-Regular": ("Songti.ttc",),
    "NotoSansCJKsc-Regular": ("NotoSansCJK-Regular.ttc", "NotoSansCJKsc-Regular.otf"),
    "SourceHanSansSC-Regular": ("SourceHanSans-Regular.ttc", "SourceHanSansSC-Regular.otf"),
    "MicrosoftYaHei": ("msyh.ttc", "msyh.ttf"),
    "PingFangSC-Regular": ("PingFang.ttc",),
    "WenQuanYiZenHei": ("wqy-zenhei.ttc",),
    "DroidSansFallback": ("DroidSansFallbackFull.ttf", "DroidSansFallback.ttf"),
}
_LATIN = {
    "FreeSerif": ("FreeSerif.ttf", "FreeSerif.otf"),
    "DejaVuSans": ("DejaVuSans.ttf",),
    "NimbusRoman-Regular": ("NimbusRoman-Regular.otf",),
    "DejaVuSerif": ("DejaVuSerif.ttf",),
    "LiberationSerif": ("LiberationSerif-Regular.ttf",),
    "TimesNewRomanPSMT": ("times.ttf", "Times New Roman.ttf"),
    "Times-Roman": ("Times.ttc",),
}
_BY_FILENAME = {
    filename.lower(): name for name, files in {**_CJK, **_LATIN}.items() for filename in files
}


def font_roots(platform: str, env: Mapping[str, str]) -> list[Path]:
    """System paths are replaced (including by an empty list) for repeatable discovery."""

    def absolute(key: str) -> Path | None:
        value = Path(env.get(key, ""))
        return value if value.is_absolute() else None

    roots: list[Path] = []
    home = absolute("HOME")
    if "CAJ2PDF_FONT_DIRS" in env:
        roots.extend(Path(s.strip()) for s in env["CAJ2PDF_FONT_DIRS"].split(os.pathsep))
    elif platform == "win32":
        if local := absolute("LOCALAPPDATA"):
            roots.append(local / "Microsoft/Windows/Fonts")
        windows = absolute("WINDIR") or absolute("SystemRoot") or Path(r"C:\Windows")
        roots.append(windows / "Fonts")
    elif platform == "darwin":
        if home:
            roots.append(home / "Library/Fonts")
        roots.extend([Path("/Library/Fonts"), Path("/System/Library/Fonts")])
    else:
        if data := absolute("XDG_DATA_HOME"):
            roots.append(data / "fonts")
        elif home:
            roots.append(home / ".local/share/fonts")
        if home:
            roots.append(home / ".fonts")
        dirs = env.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share"
        roots.extend(Path(s) / "fonts" for s in dirs.split(os.pathsep))
    return list(dict.fromkeys(p for p in roots if p.is_absolute()))


@dataclass
class FontSearchReport:
    """Diagnostics for one CLI search. Font handles stay with OpenedFonts."""

    choices: list[tuple[str, Path, int, str]] = field(default_factory=list)
    missing: str | None = None
    stopped_after: int | None = None


def _candidates(
    roots: Sequence[Path], cancellation: Cancellation, report: FontSearchReport | None = None
) -> dict[str, list[Path]]:
    found: dict[str, list[Path]] = {}
    visited: set[Path] = set()
    budget = MAX_ENTRIES
    stack = [(p, 0) for p in reversed(roots)]
    while stack:
        check_cancelled(cancellation)
        directory, depth = stack.pop()
        try:
            canonical = directory.resolve(strict=True)
            if canonical in visited:
                continue
            visited.add(canonical)
            entries = []
            with os.scandir(canonical) as stream:
                for entry in stream:
                    check_cancelled(cancellation)
                    if budget == 0:
                        # Skip an incomplete listing rather than choosing an arbitrary subset.
                        if report is not None:
                            report.stopped_after = MAX_ENTRIES
                        return found
                    budget -= 1
                    entries.append(entry)
        except (OSError, RuntimeError):
            continue
        children = []
        for entry in sorted(entries, key=lambda item: item.name):
            check_cancelled(cancellation)
            try:
                if entry.is_dir(follow_symlinks=False):
                    if depth < MAX_DEPTH and not (
                        getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0)
                        & stat.FILE_ATTRIBUTE_REPARSE_POINT
                    ):
                        children.append((Path(entry.path), depth + 1))
                elif (name := _BY_FILENAME.get(entry.name.lower())) and entry.is_file():
                    found.setdefault(name, []).append(Path(entry.path))
            except OSError:
                continue
        stack.extend(reversed(children))
    return found


def _match(source: FileSource, name: str, limits: Limits, cancel: Cancellation) -> int | None:
    count = OpenTypeFont.face_count(source, limits, cancel)
    for index in range(min(count, MAX_FACES)):
        check_cancelled(cancel)
        try:
            if OpenTypeFont.read(source, index, limits, cancel).postscript_name() == name:
                return index
        except OperationCancelledError:
            raise
        except Caj2pdfError:
            continue
    return None


def open_installed_fonts(
    limits: Limits, cancellation: Cancellation, *, report: FontSearchReport | None = None
) -> OpenedFonts | None:
    """Keep the exact validated handles for conversion and output overwrite protection."""
    check_cancelled(cancellation)
    files = _candidates(font_roots(sys.platform, os.environ), cancellation, report)
    opened = OpenedFonts(fonts=Fonts(roles=C8PageFonts(cjk=0, latin=1)))
    try:
        for label, role in (("CJK", _CJK), ("Latin", _LATIN)):
            for name, path in ((n, p) for n in role for p in files.get(n, ())):
                check_cancelled(cancellation)
                try:
                    with ExitStack() as pending:
                        handle = pending.enter_context(path.open("rb"))
                        source = FileSource(handle)
                        face = _match(source, name, limits, cancellation)
                        if face is None:
                            continue
                        opened._handles.append(handle)
                        opened.protected.append((f"'{path}'", handle))
                        opened.fonts.sources.append(C8FontSource(source, face))
                        if report is not None:
                            report.choices.append((label, path, face, name))
                        pending.pop_all()
                        break
                except OperationCancelledError:
                    raise
                except (OSError, Caj2pdfError):
                    continue
            else:
                if report is not None:
                    report.missing = label
                opened.close()
                return None
        return opened
    except BaseException:
        opened.close()
        raise
