"""The command line of this build: `convert`, `add-bookmarks`, `inspect`, `gui`, and `web`.

Ports the argument rules, input opening, diagnostics, warning flow, and
cooperative cancellation of `caj2pdf-rust` (`crates/caj2pdf-cli/src/`, MIT
licence).  This build converts PDF, CAJ, KDH, HN (HN-A/HN-B), and C8 documents
(`convert`, including native-text pages with external fonts and C8 URI links),
inspects recognized document metadata (`inspect`), and launches the desktop
(`gui`) or browser (`web`) NiceGUI batch workspace.

Exit status: 0 on success (and for `--help` and `--version`), 3 when
`--allow-damaged` replaced one or more CAJ pages with blanks, 1 for an I/O
failure, an unsupported/malformed/unrecognized input, or a failed standard
output, 2 for invalid arguments.  Diagnostics go to standard error as
`caj2pdf: error: MESSAGE`; inspect reports are written as UTF-8 bytes to
standard output, so redirected output does not depend on the console code page.
"""

from __future__ import annotations

import io
import os
import signal
import stat
import sys
import tempfile
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, cast

from .batch.models import resolve_font_dir
from .batch.naming import commit_temp_file, remove_temp_file
from .batch.store import QueueInUseError
from .core.convert import (
    FONTS_REQUIRE_HNC8,
    ConvertOptions,
    convert,
    convert_with_ttkn_response,
    native_font_mode,
)
from .core.detect import InputFormat, Progress, detect_source
from .core.error import Caj2pdfError, ErrorKind, invalid
from .core.hnc8 import ImageRecord, PageRecord, TextStructure
from .core.hnc8.native_glyphs import MAX_NATIVE_FONT_GLYPHS
from .core.inspect import (
    DocumentInfo,
    InspectOptions,
    Pages,
    PageVisitor,
    index_pdf,
    inspect,
    inspect_pages,
    read_outline,
    write_json,
    write_text,
    write_warnings,
)
from .core.iosrc import ByteSink, Cancellation, FileSource
from .core.limits import Limits
from .core.pdf import FontEmbedding, PdfOutlineAppender, TtknResponse
from .fonts import (
    FONT_ROLE_NAMES,
    CliFontSpec,
    FontLoadError,
    OpenedFonts,
    is_preset_font_source,
    open_cli_fonts,
    open_fonts_from_dir,
    unreadable_font,
)
from .system_fonts import FontSearchReport, open_installed_fonts
from .version import app_version

__all__ = [
    "EXIT_CANCELLED",
    "EXIT_FAILURE",
    "EXIT_PARTIAL",
    "EXIT_SUCCESS",
    "EXIT_USAGE",
    "AddBookmarksCommand",
    "ConvertCommand",
    "GuiCommand",
    "Help",
    "InspectCommand",
    "UsageError",
    "Version",
    "WebCommand",
    "main",
    "parse",
    "run",
]

PROGRAM = "caj2pdf"
"""The name the diagnostics use, as the reference's do."""

EXIT_SUCCESS = 0
EXIT_FAILURE = 1
EXIT_USAGE = 2
EXIT_PARTIAL = 3
"""Exit status when `--allow-damaged` replaces one or more CAJ pages with blanks."""
EXIT_CANCELLED = 130
"""The status of a repeated termination signal (signals.rs:92-100)."""

COPY_CHUNK = 64 * 1024
"""Bytes read from standard input at a time while spooling it (files.rs:21)."""

TOP_USAGE = (
    "usage: caj2pdf convert INPUT -o OUTPUT [--no-bookmarks] [--allow-damaged]"
    " [-f|--force] [--fonts DIR] [--font-embedding subset|full]"
    " [--ttkn-response-file FILE]\n"
    "       caj2pdf INPUT [-o OUTPUT] [OPTIONS]\n"
    "       caj2pdf add-bookmarks SOURCE_CAJ INPUT_PDF -o OUTPUT_PDF [--force]\n"
    "       caj2pdf inspect INPUT [--json] [--bookmarks] [--pages]\n"
    "       caj2pdf gui [--data-dir DIR]\n"
    "       caj2pdf web [--host HOST] [--port PORT] [--no-open] [--data-dir DIR] [--password PWD]"
)

ABOUT = """Convert and inspect CNKI CAJ-family documents via CLI, desktop window or web UI.

This build converts PDF (including measured TTKN response-auth files), CAJ, KDH,
and HN/C8 (image and native text pages with external OpenType fonts) documents
to PDF, recognizes CAJ, KDH, PDF, HN, C8, NH, TEB and CAA inputs, and reads the
metadata of PDF, CAJ, KDH, HN and C8 documents and the outline of CAJ and HN-A
documents.

Exit status: 0 on success, 3 when --allow-damaged replaces pages,
2 for invalid arguments, 1 for other failures."""

CONVERT_HELP = """Convert a supported document to PDF

Usage: caj2pdf convert INPUT -o OUTPUT [OPTIONS]

Arguments:
  INPUT   Source document (- for standard input)

Options:
  -o, --output FILE                        Output PDF path (- for binary stdout)
  -q, --quiet                              Hide terminal progress and installed font choices
      --no-bundled-fonts                   Compatibility flag (always external fonts)
      --no-bookmarks                       Omit document bookmarks
      --allow-damaged                      Replace damaged CAJ pages with blanks; exit 3 if any
      --ttkn-response-file FILE            Read case-sensitive 32-hex TTKN response from FILE
      --fonts DIR                          External font directory (CAJViewer or role stems)
      --font-cjk FILE[#N]                  Required CJK font when specifying individual roles
      --font-latin FILE[#N]                Required Latin font when specifying individual roles
      --font-<role> FILE[#N]               Optional role (alternate-latin, decoration, symbols,
                                           latin-state3/28/31, cjk-sans, cjk-kai, cjk-system)
      --font-embedding <subset|full>       Font embedding mode (default: subset)
      --font-glyph ROLE:CHAR=GLYPH         Explicit BMP glyph alias (repeatable)
      --decoration-char CHAR               Horizontal ornament alias (default: ►)
      --decoration-glyph VALUE=CHAR        Explicit 8010 ornament alias (1, 2, 46, 117)
      --decoration-font-identity NAME:HEX  Expected decoration font name and 8-hex checksum
      --symbol-glyph CODE=CHAR             Explicit HN-B mode-0 symbol alias (4-hex code)
      --symbol-font-identity NAME:HEX      Expected symbols font name and 8-hex checksum
      --no-system-fonts                    Disable CAJ2PDF_FONT_DIRS and local font discovery
  -f, --force                              Overwrite an existing output file
  -h, --help                               Print help
  -V, --version                            Print version"""

GUI_HELP = """Launch the desktop window (pywebview + NiceGUI)

Usage: caj2pdf gui [--data-dir DIR]

Options:
      --data-dir DIR  Directory for queue.db and runtime state
  -h, --help          Print help
  -V, --version       Print version"""

WEB_HELP = """Launch the browser workspace server (NiceGUI)

Usage: caj2pdf web [--host HOST] [--port PORT] [--no-open] [--data-dir DIR] [--password PWD]

Options:
      --host HOST     Bind address (default: 127.0.0.1)
      --port PORT     Bind TCP port (default: 8765)
      --no-open       Do not open a browser tab automatically
      --data-dir DIR  Directory for queue.db, uploads and outputs
      --password PWD  Set or update the LAN access password
  -h, --help          Print help
  -V, --version       Print version"""

INSPECT_USAGE = "usage: caj2pdf inspect INPUT [--json] [--bookmarks] [--pages]"

INSPECT_HELP = """Print document metadata

Usage: caj2pdf inspect INPUT [--json] [--bookmarks] [--pages]

Arguments:
  INPUT  Document to inspect (- for standard input)

Options:
      --json       Print one JSON object (schema_version 1) instead of text
      --bookmarks  Include the bookmark hierarchy and page destinations
      --pages      Add a structure-only report; it never contains document text, titles or pixels
  -h, --help       Print help
  -V, --version    Print version"""


class UsageError(Exception):
    """An invalid command line: exit status 2 with the documented message."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class InputFailure(Exception):
    """An input that could not be opened or spooled: exit status 1."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


@dataclass(frozen=True)
class InspectCommand:
    """`caj2pdf inspect INPUT [--json] [--bookmarks] [--pages]` (command.rs:231-248)."""

    input: str
    """The path to inspect, or `-` for standard input."""

    json: bool = False
    bookmarks: bool = False
    pages: bool = False


@dataclass(frozen=True)
class ConvertCommand:
    """`caj2pdf convert INPUT -o OUTPUT [OPTIONS]`."""

    input: str
    output: str
    bookmarks: bool = True
    allow_damaged: bool = False
    force: bool = False
    ttkn_response_file: str | None = None
    font_spec: CliFontSpec = CliFontSpec()
    quiet: bool = False


@dataclass(frozen=True)
class AddBookmarksCommand:
    source: str
    pdf: str
    output: str
    force: bool = False


@dataclass(frozen=True)
class GuiCommand:
    """`caj2pdf gui [--data-dir DIR]`."""

    data_dir: str | None = None


@dataclass(frozen=True)
class WebCommand:
    """`caj2pdf web [--host HOST] [--port PORT] [--no-open] [--data-dir DIR] [--password PWD]`."""

    host: str = "127.0.0.1"
    port: int = 8765
    open_browser: bool = True
    data_dir: str | None = None
    password: str | None = None


@dataclass(frozen=True)
class Help:
    """Help text rendered for the command or the subcommand; exit status 0."""

    text: str


@dataclass(frozen=True)
class Version:
    """The version line; exit status 0."""


Command = (
    InspectCommand | ConvertCommand | AddBookmarksCommand | GuiCommand | WebCommand | Help | Version
)

_FLAGS = ("--json", "--bookmarks", "--pages")
"""The inspect flags, each repeatable so that the last one wins (command.rs:236-247)."""

_SUBCOMMAND_REFUSAL = (
    "expected INPUT or a command: convert, add-bookmarks, inspect, gui or web"
)


def parse(args: Sequence[str]) -> Command:
    """Parse the arguments after the program name (command.rs:606-636)."""
    if not args:
        raise UsageError(_SUBCOMMAND_REFUSAL)
    name, assigned, value = args[0].partition("=")
    if name in ("-h", "--help"):
        _refuse_attached_value(name, assigned, value)
        return Help(f"{ABOUT}\n\n{TOP_USAGE}\n")
    if name in ("-V", "--version"):
        _refuse_attached_value(name, assigned, value)
        return Version()
    if args[0] == "convert":
        return _parse_convert(args[1:])
    if args[0] == "inspect":
        return _parse_inspect(args[1:])
    if args[0] == "gui":
        return _parse_gui(args[1:])
    if args[0] == "web":
        return _parse_web(args[1:])
    if args[0] == "add-bookmarks":
        return _parse_add_bookmarks(args[1:])
    return _parse_convert(args, implicit=True)


def _short_flags(token: str, allowed: str) -> tuple[str, str]:
    """Split a short option cluster, leaving the output option and its path intact."""
    if token.startswith("-") and not token.startswith("--"):
        body = token[1:]
        rest = body.lstrip(allowed)
        if not rest or rest.startswith("o"):
            return body.removesuffix(rest), "-" + rest if rest else ""
    return "", token


def _output_option(
    tokens: Sequence[str], index: int, previous: str | None, token: str
) -> tuple[str, int]:
    if previous is not None:
        raise UsageError("option '--output' was given more than once")
    name, assigned, value = token.partition("=")
    if name.startswith("-o") and name != "-o":
        return token[2:], index + 1
    path, index = _consume_option_value(tokens, index, name, assigned, value)
    if not path:
        raise UsageError("empty path argument")
    return path, index


def _parse_add_bookmarks(args: Sequence[str]) -> Command:
    paths: list[str] = []
    output = None
    positional = force = False
    index = 0
    while index < len(args):
        token = args[index]
        if not positional and token.startswith("-") and token != "-":
            flags, token = _short_flags(token, "f")
            force |= "f" in flags
            if not token:
                index += 1
                continue
            if token == "--":
                positional = True
            elif token in ("-V", "--version"):
                return Version()
            elif token in ("--help", "-h"):
                return Help(
                    "Copy a CAJ outline to a PDF without existing bookmarks.\n"
                    "Usage: caj2pdf add-bookmarks SOURCE_CAJ INPUT_PDF -o OUTPUT_PDF [--force]\n"
                    "Use - for one input or for binary standard output.\n"
                    "  -f, --force   Replace an existing output, never either input\n"
                    "  -V, --version Print version\n"
                )
            elif token == "--force":
                force = True
            elif token.startswith("-o") or token.partition("=")[0] == "--output":
                output, index = _output_option(args, index, output, token)
                continue
            else:
                raise UsageError(f"unrecognized option '{token}'")
        elif not token:
            raise UsageError("empty path argument")
        elif len(paths) == 2:
            raise UsageError(f"unexpected argument '{token}'")
        else:
            paths.append(token)
        index += 1
    if len(paths) != 2:
        raise UsageError("add-bookmarks requires SOURCE_CAJ and INPUT_PDF")
    if output is None:
        raise UsageError("add-bookmarks requires -o OUTPUT_PDF")
    if paths == ["-", "-"]:
        raise UsageError("only one input can be read from standard input")
    return AddBookmarksCommand(paths[0], paths[1], output, force)


def _parse_convert(args: Sequence[str], *, implicit: bool = False) -> Command:
    source: str | None = None
    output: str | None = None
    bookmarks = True
    allow_damaged = False
    force = False
    quiet = False
    ttkn_response_file: str | None = None
    fonts_dir: str | None = None
    role_specs: list[tuple[str, str]] = []
    embedding: FontEmbedding | None = None
    glyph_aliases: list[str] = []
    decoration_char: str | None = None
    decoration_glyphs: list[str] = []
    decoration_identity: str | None = None
    symbol_glyphs: list[str] = []
    symbol_identity: str | None = None
    no_system_fonts = False
    positional_only = False
    index = 0
    while index < len(args):
        token = args[index]
        if not positional_only and token == "--":
            positional_only = True
            index += 1
            continue
        if not positional_only and token.startswith("-") and token != "-":
            flags, token = _short_flags(token, "fq")
            force |= "f" in flags
            quiet |= "q" in flags
            if not token:
                index += 1
                continue
            name, assigned, value = token.partition("=")
            if name in ("-h", "--help"):
                _refuse_attached_value(name, assigned, value)
                return Help(CONVERT_HELP + "\n")
            if name in ("-V", "--version"):
                _refuse_attached_value(name, assigned, value)
                return Version()
            if name.startswith("-o") or name == "--output":
                output, index = _output_option(args, index, output, token)
                continue
            if name in ("-q", "--quiet", "--no-bundled-fonts"):
                # --no-bundled-fonts is a compatibility flag. Python only uses external fonts.
                _refuse_attached_value(name, assigned, value)
                quiet |= name != "--no-bundled-fonts"
                index += 1
                continue
            if name == "--no-bookmarks":
                _refuse_attached_value(name, assigned, value)
                bookmarks = False
                index += 1
                continue
            if name == "--allow-damaged":
                _refuse_attached_value(name, assigned, value)
                allow_damaged = True
                index += 1
                continue
            if name == "--ttkn-response-file":
                if ttkn_response_file is not None:
                    raise UsageError(
                        "option '--ttkn-response-file' was given more than once"
                    )
                ttkn_path, index = _consume_option_value(args, index, name, assigned, value)
                if not ttkn_path or ttkn_path == "-":
                    raise UsageError(
                        "--ttkn-response-file requires a nonempty file path, not standard input"
                    )
                ttkn_response_file = ttkn_path
                continue
            if name in ("--fonts", "--font-dir"):
                if fonts_dir is not None:
                    raise UsageError(f"option '{name}' was given more than once")
                val, index = _consume_option_value(args, index, name, assigned, value)
                if not val or val == "-":
                    raise UsageError(f"{name} requires a nonempty directory path")
                fonts_dir = val
                continue
            if name.startswith("--font-") and name[7:] in FONT_ROLE_NAMES:
                role = name[7:]
                if any(existing == role for existing, _ in role_specs):
                    raise UsageError(f"option '{name}' was given more than once")
                val, index = _consume_option_value(args, index, name, assigned, value)
                if not val or val == "-":
                    raise UsageError(f"{name} requires a nonempty file path, not standard input")
                role_specs.append((role, val))
                continue
            if name == "--font-embedding":
                if embedding is not None:
                    raise UsageError("option '--font-embedding' was given more than once")
                val, index = _consume_option_value(args, index, name, assigned, value)
                if val == "subset":
                    embedding = FontEmbedding.SUBSET
                elif val == "full":
                    embedding = FontEmbedding.FULL
                else:
                    raise UsageError(
                        f"invalid value '{val}' for '--font-embedding' "
                        "(expected 'subset' or 'full')"
                    )
                continue
            if name == "--font-glyph":
                val, index = _consume_option_value(args, index, name, assigned, value)
                glyph_aliases.append(val)
                continue
            if name == "--decoration-char":
                if decoration_char is not None:
                    raise UsageError("option '--decoration-char' was given more than once")
                decoration_char, index = _consume_option_value(args, index, name, assigned, value)
                continue
            if name == "--decoration-glyph":
                val, index = _consume_option_value(args, index, name, assigned, value)
                decoration_glyphs.append(val)
                continue
            if name == "--decoration-font-identity":
                if decoration_identity is not None:
                    raise UsageError("option '--decoration-font-identity' was given more than once")
                decoration_identity, index = _consume_option_value(
                    args, index, name, assigned, value
                )
                continue
            if name == "--symbol-glyph":
                val, index = _consume_option_value(args, index, name, assigned, value)
                symbol_glyphs.append(val)
                continue
            if name == "--symbol-font-identity":
                if symbol_identity is not None:
                    raise UsageError("option '--symbol-font-identity' was given more than once")
                symbol_identity, index = _consume_option_value(args, index, name, assigned, value)
                continue
            if name == "--no-system-fonts":
                _refuse_attached_value(name, assigned, value)
                no_system_fonts = True
                index += 1
                continue
            if name in ("-f", "--force"):
                _refuse_attached_value(name, assigned, value)
                force = True
                index += 1
                continue
            raise UsageError(f"unrecognized option '{name}'")
        if source is None:
            source = token
            index += 1
            continue
        raise UsageError(f"unexpected argument '{token}'")
    if source is None:
        raise UsageError("missing INPUT")
    if not source:
        raise UsageError("empty path argument")
    if output is None:
        if not implicit:
            raise UsageError("missing --output FILE")
        try:
            output = "-" if source == "-" else str(Path(source).with_suffix(".pdf"))
        except ValueError as exc:
            raise UsageError("cannot derive output path") from exc
        if source != "-" and Path(output) == Path(source):
            raise UsageError("specify a distinct PDF output with -o")
    font_spec = CliFontSpec(
        fonts_dir=fonts_dir,
        role_specs=tuple(role_specs),
        embedding=embedding,
        glyph_aliases=tuple(glyph_aliases),
        decoration_char=decoration_char,
        decoration_glyphs=tuple(decoration_glyphs),
        decoration_identity=decoration_identity,
        symbol_glyphs=tuple(symbol_glyphs),
        symbol_identity=symbol_identity,
        no_system_fonts=no_system_fonts,
    )
    given_roles = {role for role, _ in role_specs}
    if role_specs and fonts_dir is None and not {"cjk", "latin"}.issubset(given_roles):
        raise UsageError(
            "native C8/HN-B fonts require --font-cjk and --font-latin, or --fonts DIR"
        )
    if decoration_char is not None and "decoration" not in given_roles and fonts_dir is None:
        raise UsageError("--decoration-char requires --font-decoration or --fonts DIR")
    if symbol_glyphs and "symbols" not in given_roles and fonts_dir is None:
        raise UsageError("--symbol-glyph requires --font-symbols or --fonts DIR")
    if symbol_identity is not None and not symbol_glyphs:
        raise UsageError("--symbol-font-identity requires --symbol-glyph")
    if len(decoration_glyphs) > 4:
        raise UsageError("--decoration-glyph accepts at most four entries")
    if decoration_glyphs and "decoration" not in given_roles and fonts_dir is None:
        raise UsageError("--decoration-glyph requires --font-decoration or --fonts DIR")
    if decoration_identity is not None and not decoration_glyphs:
        raise UsageError("--decoration-font-identity requires --decoration-glyph")
    if len(glyph_aliases) > MAX_NATIVE_FONT_GLYPHS:
        raise UsageError(f"too many --font-glyph entries (maximum {MAX_NATIVE_FONT_GLYPHS})")
    if not font_spec.has_explicit_sources() and (
        embedding is FontEmbedding.FULL or bool(glyph_aliases)
    ):
        raise UsageError("--font-embedding full and --font-glyph require --fonts or --font-*")
    return ConvertCommand(
        input=source,
        output=output,
        bookmarks=bookmarks,
        allow_damaged=allow_damaged,
        force=force,
        ttkn_response_file=ttkn_response_file,
        font_spec=font_spec,
        quiet=quiet,
    )


def _consume_option_value(
    tokens: Sequence[str], index: int, name: str, assigned: str, value: str
) -> tuple[str, int]:
    if assigned:
        return value, index + 1
    if index + 1 >= len(tokens):
        raise UsageError(f"a value is required for '{name}' but none was supplied")
    return tokens[index + 1], index + 2


def _parse_gui(args: Sequence[str]) -> Command:
    data_dir: str | None = None
    index = 0
    while index < len(args):
        token = args[index]
        name, assigned, value = token.partition("=")
        if name in ("-h", "--help"):
            _refuse_attached_value(name, assigned, value)
            return Help(GUI_HELP + "\n")
        if name in ("-V", "--version"):
            _refuse_attached_value(name, assigned, value)
            return Version()
        if name == "--data-dir":
            data_dir, index = _consume_option_value(args, index, name, assigned, value)
            if not data_dir:
                raise UsageError("empty path argument")
            continue
        if token.startswith("-"):
            raise UsageError(f"unrecognized option '{name}'")
        raise UsageError(f"unexpected argument '{token}'")
    return GuiCommand(data_dir=data_dir)


def _parse_web(args: Sequence[str]) -> Command:
    host = "127.0.0.1"
    port = 8765
    open_browser = True
    data_dir: str | None = None
    password: str | None = None
    index = 0
    while index < len(args):
        token = args[index]
        name, assigned, value = token.partition("=")
        if name in ("-h", "--help"):
            _refuse_attached_value(name, assigned, value)
            return Help(WEB_HELP + "\n")
        if name in ("-V", "--version"):
            _refuse_attached_value(name, assigned, value)
            return Version()
        if name == "--no-open":
            _refuse_attached_value(name, assigned, value)
            open_browser = False
            index += 1
            continue
        if name == "--host":
            host, index = _consume_option_value(args, index, name, assigned, value)
            if not host:
                raise UsageError("empty host argument")
            continue
        if name == "--port":
            raw_port, index = _consume_option_value(args, index, name, assigned, value)
            try:
                port = int(raw_port)
            except ValueError as exc:
                raise UsageError(f"invalid port '{raw_port}'") from exc
            if not (1 <= port <= 65535):
                raise UsageError(f"port '{port}' out of range 1..65535")
            continue
        if name == "--data-dir":
            data_dir, index = _consume_option_value(args, index, name, assigned, value)
            if not data_dir:
                raise UsageError("empty path argument")
            continue
        if name == "--password":
            password, index = _consume_option_value(args, index, name, assigned, value)
            continue
        if token.startswith("-"):
            raise UsageError(f"unrecognized option '{name}'")
        raise UsageError(f"unexpected argument '{token}'")
    return WebCommand(
        host=host,
        port=port,
        open_browser=open_browser,
        data_dir=data_dir,
        password=password,
    )


def _parse_inspect(args: Sequence[str]) -> Command:
    source: str | None = None
    flags = dict.fromkeys(_FLAGS, False)
    positional_only = False
    for token in args:
        if not positional_only and token == "--":
            positional_only = True
        elif not positional_only and token.startswith("-") and token != "-":
            name, assigned, value = token.partition("=")
            if name in ("-h", "--help"):
                _refuse_attached_value(name, assigned, value)
                return Help(INSPECT_HELP + "\n")
            if name in ("-V", "--version"):
                _refuse_attached_value(name, assigned, value)
                return Version()
            if name not in flags:
                raise UsageError(f"unrecognized option '{name}'")
            _refuse_attached_value(name, assigned, value)
            flags[name] = True
        elif source is None:
            source = token
        else:
            raise UsageError(f"unexpected argument '{token}'")
    if source is None:
        raise UsageError("missing INPUT")
    if not source:
        raise UsageError("empty path argument")
    return InspectCommand(
        source, json=flags["--json"], bookmarks=flags["--bookmarks"], pages=flags["--pages"]
    )


def _refuse_attached_value(name: str, assigned: str, value: str) -> None:
    """Refuse a value attached to a long flag that takes none, as clap does
    (`parse_long_arg` of clap 4.6): the message is clap's own wording
    (command.rs:610-615).  A short flag has reacted by the time clap would look
    at the rest of its token, so `-h=x` prints the help like `-h`."""
    if assigned and name.startswith("--"):
        raise UsageError(f"unexpected value '{value}' for '{name}' found; no more were expected")


def _io_error_text(error: OSError) -> str:
    """An I/O error as the reference displays it: `<strerror> (os error N)`."""
    if error.errno is not None:
        return f"{os.strerror(error.errno)} (os error {error.errno})"
    return str(error)


def _write_all(out: ByteSink, data: bytes) -> None:
    """Write all of `data`, looping over partial writes; the sink's `OSError` propagates."""
    position = 0
    while position < len(data):
        try:
            count = out.write(data[position:])
        except InterruptedError:
            continue
        if count is None or count == 0:
            raise OSError("failed to write whole buffer")
        if count > len(data) - position:
            raise ValueError("sink reported more bytes than offered")
        position += count


def _flush(out: ByteSink) -> None:
    flush = getattr(out, "flush", None)
    if flush is not None:
        flush()


def _diagnose(stderr: ByteSink, message: str, code: int) -> int:
    """Write `caj2pdf: error: MESSAGE` and the usage hint; a failed write is ignored
    (main.rs:240-251)."""
    text = f"{PROGRAM}: error: {message}\n"
    if code == EXIT_USAGE:
        text += "Try 'caj2pdf --help' for more information.\n"
    try:
        _write_all(stderr, text.encode("utf-8", errors="replace"))
    except (OSError, ValueError):
        pass
    return code


def _stdout_failure(error: OSError | ValueError) -> tuple[str, int]:
    if isinstance(error, ValueError):
        text = str(error)
    else:
        text = _io_error_text(error)
    return f"cannot write standard output: {text}", EXIT_FAILURE


def _inform(stderr: ByteSink, message: str) -> None:
    """A failed diagnostic write must not interrupt a conversion."""
    try:
        _write_all(stderr, message.encode("utf-8", errors="replace"))
        _flush(stderr)
    except (OSError, ValueError):
        pass


def _report_fonts(stderr: ByteSink, search: FontSearchReport) -> None:
    for role, path, face, name in search.choices:
        # Keep one line per validated face, even for paths containing control characters.
        display = "".join(ch if ch.isprintable() else "?" for ch in str(path))
        suffix = f"#{face}" if face else ""
        _inform(stderr, f"{PROGRAM}: using installed {role} font {display}{suffix} ({name})\n")
    if search.stopped_after is not None:
        _inform(
            stderr,
            f"{PROGRAM}: note: the font search stopped after "
            f"{search.stopped_after} directory entries\n",
        )


class _Reported(Progress):
    """Record the detected format, cancellation and optional terminal progress."""

    def __init__(self, cancellation: Cancellation) -> None:
        self.reported: bool = False
        self.reported_format: InputFormat | None = None
        self._cancellation = cancellation
        self._terminal: ByteSink | None = None
        self._shown: int | None = None

    def format(self, format: InputFormat | None) -> None:
        self.reported = True
        self.reported_format = format

    def input_read(self, done: int, total: int) -> None:
        if self._terminal is not None:
            percent = done * 100 // max(total, 1)
            if percent != self._shown:
                self._shown = percent
                _inform(self._terminal, f"\r{PROGRAM}: reading input {percent:>3}%")

    @contextmanager
    def terminal(self, stderr: ByteSink | None) -> Iterator[None]:
        """Show only the conversion pass, never metadata reads during font discovery."""
        try:
            if stderr is not None and getattr(stderr, "isatty", lambda: False)():
                self._terminal = stderr
        except (OSError, ValueError):
            pass
        try:
            yield
        finally:
            if self._terminal is not None and self._shown is not None:
                _inform(self._terminal, "\r" + " " * 30 + "\r")
            self._terminal = None
            self._shown = None

    def is_cancelled(self) -> bool:
        return self._cancellation.is_cancelled()


def _describe(error: Caj2pdfError, progress: _Reported, empty: bool) -> str:
    """The CLI wording of a core error (document.rs:49-61, 94-95)."""
    if progress.reported and progress.reported_format is None:
        return "input is empty" if empty else "unrecognized input format"
    if error.reason == FONTS_REQUIRE_HNC8:
        return "explicit native fonts require a C8 or HN-B document"
    if error.kind is ErrorKind.UNSUPPORTED_FORMAT:
        fmt = progress.reported_format
        if fmt is InputFormat.CAA:
            return (
                "CAA input is a target descriptor. "
                "Please obtain the referenced document and convert that file"
            )
        if fmt in (InputFormat.TEB, InputFormat.NH):
            return f"{fmt} input is recognized, but {fmt} conversion is not supported"
    return str(error)


def _open_input(
    path: str, limit: int, stdin: BinaryIO | None
) -> tuple[BinaryIO, Callable[[], None]]:
    """Open an input (files.rs:86-123): a regular file in place; standard input spooled
    to a temporary file of at most `limit` bytes.

    The handle is returned at its start, with a closer for the caller; each step
    that reads it takes the size anew in a `FileSource` of its own.
    """
    if path == "-":
        return _spool(stdin, limit, "standard input")
    name = f"'{path}'"
    if os.path.isdir(path):
        raise InputFailure(f"{name} is a directory")
    try:
        handle = open(path, "rb")
    except OSError as error:
        raise InputFailure(f"cannot read {name}: {_io_error_text(error)}") from error
    return handle, handle.close


def _spool(
    stdin: BinaryIO | None, limit: int, name: str
) -> tuple[BinaryIO, Callable[[], None]]:
    """Copy standard input into an anonymous temporary file (files.rs:150-170)."""
    if stdin is None:
        raise InputFailure(f"cannot read {name}: standard input is not available")
    try:
        spooled = tempfile.TemporaryFile()
    except OSError as error:
        raise InputFailure(f"cannot read {name}: {_io_error_text(error)}") from error
    try:
        total = 0
        while True:
            chunk = stdin.read(COPY_CHUNK)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise InputFailure(f"{name} exceeds the {limit}-byte input limit")
            spooled.write(chunk)
        spooled.seek(0)
        # typeshed types the anonymous temporary file as a wrapper around a binary
        # file; the steps wrap the handle in a `FileSource` of their own.
        return cast("BinaryIO", spooled), spooled.close
    except InputFailure:
        spooled.close()
        raise
    except OSError as error:
        spooled.close()
        raise InputFailure(f"cannot read {name}: {_io_error_text(error)}") from error


class _PageReport(PageVisitor):
    """The per-page report as a `PageVisitor` (document.rs:147-199).  A failed report
    write is kept here and ends the traversal."""

    def __init__(self, pages: Pages) -> None:
        self.pages = pages
        self.failed: OSError | ValueError | None = None

    def _output(self, write: Callable[[], None]) -> None:
        try:
            write()
        except (OSError, ValueError) as error:
            self.failed = error
            raise invalid("page report output failed") from None

    def begin(self) -> None:
        self._output(self.pages.begin)

    def page(self, number: int, row: PageRecord | None) -> None:
        self._output(lambda: self.pages.page(number, row))

    def image(self, image: ImageRecord) -> None:
        self._output(lambda: self.pages.image(image))

    def end_page(
        self,
        text: TextStructure | None,
        text_error: Caj2pdfError | None,
        error: Caj2pdfError | None,
    ) -> None:
        self._output(
            lambda: self.pages.end_page(
                text,
                None if text_error is None else str(text_error),
                None if error is None else str(error),
            )
        )

    def finish(self) -> None:
        self._output(self.pages.finish)


class _ProcessCancellation:
    """Cooperative cancellation (signals.rs:12-49): a first termination signal sets a
    flag that the core checks between bounded steps; a repeated one keeps its normal
    action, so a process blocked in an operating-system call can still be stopped."""

    def __init__(self) -> None:
        self._event = threading.Event()
        self._previous: dict[int, object] = {}

    def is_cancelled(self) -> bool:
        return self._event.is_set()

    def install(self) -> None:
        def handler(signum: int, frame: object) -> None:
            if self._event.is_set():
                raise KeyboardInterrupt
            self._event.set()

        for number in (signal.SIGINT, signal.SIGTERM):
            try:
                self._previous[number] = signal.signal(number, handler)
            except (ValueError, OSError):
                pass

    def restore(self) -> None:
        for number, previous in self._previous.items():
            try:
                signal.signal(number, previous)  # type: ignore[arg-type]
            except (ValueError, OSError, TypeError):
                pass


def run(
    command: Command,
    stdin: BinaryIO | None,
    stdout: ByteSink,
    stderr: ByteSink,
    cancellation: Cancellation,
) -> int:
    """Run a parsed command and return its exit status (main.rs:88-209)."""
    if isinstance(command, (Help, Version)):
        text = command.text if isinstance(command, Help) else f"caj2pdf-py {app_version()}\n"
        try:
            _write_all(stdout, text.encode("utf-8"))
            _flush(stdout)
        except (OSError, ValueError) as error:
            message, code = _stdout_failure(error)
            return _diagnose(stderr, message, code)
        return EXIT_SUCCESS
    if isinstance(command, GuiCommand):
        from .ui.app import run_desktop_app

        run_desktop_app(data_dir=command.data_dir)
        return EXIT_SUCCESS
    if isinstance(command, WebCommand):
        from .ui.app import run_web_app

        run_web_app(
            host=command.host,
            port=command.port,
            open_browser=command.open_browser,
            data_dir=command.data_dir,
            access_password=command.password,
        )
        return EXIT_SUCCESS
    if isinstance(command, ConvertCommand):
        return _run_convert(command, stdin, stdout, stderr, cancellation)
    if isinstance(command, AddBookmarksCommand):
        return _run_add_bookmarks(command, stdin, stdout, stderr, cancellation)
    return _run_inspect(command, stdin, stdout, stderr, cancellation)


def _check_output_target(
    out_path: Path,
    protected: Sequence[tuple[str, BinaryIO]],
    *,
    force: bool,
) -> str | None:
    """Fail-closed check against directories, protected open inputs, and clobbering."""
    if out_path.is_dir():
        return f"'{out_path}' is a directory"
    try:
        out_stat = os.stat(out_path)
    except FileNotFoundError:
        out_stat = None
    except OSError as error:
        return f"cannot open '{out_path}' for identity check: {_io_error_text(error)}"
    if out_stat is not None:
        for label, handle in protected:
            try:
                in_stat = os.fstat(handle.fileno())
            except OSError as error:
                return f"cannot open {label} for identity check: {_io_error_text(error)}"
            if os.path.samestat(in_stat, out_stat):
                return (
                    f"output '{out_path}' is the same file as input {label};"
                    " refusing to overwrite an input"
                )
    if not force and os.path.lexists(out_path):
        return f"output '{out_path}' already exists (pass --force to overwrite)"
    return None


def _protect_stdin(protected: list[tuple[str, BinaryIO]], stdin: BinaryIO | None) -> None:
    # A redirected file is still an input after _open_input spools its contents.
    if stdin is not None:
        try:
            stdin.fileno()
        except (io.UnsupportedOperation, AttributeError):
            return  # in-memory stream
        protected.append(("standard input", stdin))


@contextmanager
def _staged_pdf(
    target: str, stdout: ByteSink, protected: Sequence[tuple[str, BinaryIO]], *, force: bool
) -> Iterator[BinaryIO]:
    """Publish only completed PDFs, preserving inputs and racing no-clobber writers."""
    if target == "-":
        if getattr(stdout, "isatty", lambda: False)():
            raise InputFailure("refusing to write binary PDF to a terminal")
        try:
            fd = getattr(stdout, "fileno", lambda: None)()
        except io.UnsupportedOperation:
            fd = None  # e.g. a BytesIO sink
        if fd is not None:
            destination = os.fstat(fd)
            for label, handle in protected:
                if stat.S_ISREG(destination.st_mode) and os.path.samestat(
                    os.fstat(handle.fileno()), destination
                ):
                    raise InputFailure(f"standard output is the same file as input {label}")
        with tempfile.TemporaryFile() as spool:
            yield cast("BinaryIO", spool)
            spool.seek(0)
            while chunk := spool.read(COPY_CHUNK):
                _write_all(stdout, chunk)
            _flush(stdout)
        return

    path = Path(target)
    error = _check_output_target(path, protected, force=force)
    if error:
        raise InputFailure(error)
    path.parent.mkdir(parents=True, exist_ok=True)
    stage = tempfile.NamedTemporaryFile(dir=path.parent, suffix=".caj2pdf.tmp", delete=False)
    temporary = Path(stage.name)
    try:
        with stage:
            yield cast("BinaryIO", stage)
            stage.flush()
            os.fsync(stage.fileno())
        error = _check_output_target(path, protected, force=force)
        if error:
            raise InputFailure(error)
        commit_temp_file(temporary, path, allow_overwrite=force)
    except BaseException:
        remove_temp_file(temporary)
        raise


def _run_add_bookmarks(
    command: AddBookmarksCommand,
    stdin: BinaryIO | None,
    stdout: ByteSink,
    stderr: ByteSink,
    cancellation: Cancellation,
) -> int:
    limits = Limits()
    try:
        with ExitStack() as stack:
            protected: list[tuple[str, BinaryIO]] = []

            def open_source(path: str) -> FileSource:
                handle, close = _open_input(path, limits.max_input_bytes, stdin)
                stack.callback(close)
                if path != "-":
                    protected.append((repr(path), handle))
                else:
                    _protect_stdin(protected, stdin)
                return FileSource(handle)

            outline = read_outline(open_source(command.source), limits, cancellation)
            if not outline:
                raise InputFailure("source CAJ has no bookmarks")
            pdf = open_source(command.pdf)
            index = index_pdf(pdf, limits, cancellation)
            if index.has_outlines:
                raise InputFailure("input PDF already contains an outline")
            with _staged_pdf(command.output, stdout, protected, force=command.force) as sink:
                writer = PdfOutlineAppender.begin(pdf, sink, index, limits, cancellation)
                for bookmark in outline:
                    writer.add_bookmark(bookmark)
                writer.finish()
        return EXIT_SUCCESS
    except (Caj2pdfError, InputFailure, OSError, ValueError) as error:
        return _diagnose(stderr, f"cannot add bookmarks: {error}", EXIT_FAILURE)


def _run_convert(
    command: ConvertCommand,
    stdin: BinaryIO | None,
    stdout: ByteSink,
    stderr: ByteSink,
    cancellation: Cancellation,
) -> int:
    limits = Limits()
    name = "standard input" if command.input == "-" else f"'{command.input}'"

    # Open in Rust order: input -> response -> output check, keeping handles open until commit.
    try:
        handle, close = _open_input(command.input, limits.max_input_bytes, stdin)
    except InputFailure as error:
        return _diagnose(stderr, error.message, EXIT_FAILURE)

    protected: list[tuple[str, BinaryIO]] = []
    if command.input != "-":
        protected.append((name, handle))
    else:
        _protect_stdin(protected, stdin)

    resp_handle: BinaryIO | None = None
    resp_close: Callable[[], None] | None = None
    ttkn_response: TtknResponse | None = None
    opened_fonts: OpenedFonts | None = None
    try:
        if command.ttkn_response_file is not None:
            resp_label = f"'{command.ttkn_response_file}'"
            try:
                resp_handle, resp_close = _open_input(command.ttkn_response_file, 34, None)
            except InputFailure as error:
                return _diagnose(stderr, error.message, EXIT_FAILURE)
            protected.append((resp_label, resp_handle))
            try:
                ttkn_response = _read_ttkn_response_handle(resp_handle)
            except InputFailure as error:
                return _diagnose(stderr, error.message, EXIT_FAILURE)

        progress = _Reported(cancellation)
        try:
            source = FileSource(handle)
        except Caj2pdfError as error:
            return _diagnose(stderr, f"cannot convert {name}: {error}", EXIT_FAILURE)

        fspec = command.font_spec
        search = FontSearchReport()
        try:
            if fspec.has_explicit_sources():
                detected = detect_source(source, limits, progress)
                if detected is None:
                    opened_fonts = None
                elif detected.format not in (InputFormat.HN, InputFormat.C8):
                    raise invalid(FONTS_REQUIRE_HNC8)
                else:
                    mode = native_font_mode(source, limits, progress)
                    if (
                        mode is None
                        and fspec.is_preset_only()
                        and fspec.fonts_dir is not None
                        and is_preset_font_source(Path(fspec.fonts_dir))
                    ):
                        opened_fonts = None
                    else:
                        opened_fonts = open_cli_fonts(fspec, mode, limits, cancellation)
                        protected.extend(opened_fonts.protected)
            else:
                mode = native_font_mode(source, limits, progress)
                if mode in (0, 2):
                    auto_dir = "" if fspec.no_system_fonts else resolve_font_dir()
                    if auto_dir:
                        opened_fonts = open_fonts_from_dir(
                            Path(auto_dir), mode, limits, cancellation,
                            embedding=FontEmbedding.SUBSET, is_auto=True,
                        )
                    elif not fspec.no_system_fonts:
                        opened_fonts = open_installed_fonts(limits, cancellation, report=search)
                    if opened_fonts is None:
                        detail = (
                            "automatic discovery disabled by --no-system-fonts"
                            if fspec.no_system_fonts
                            else "no pair found via CAJ2PDF_FONT_DIRS, CAJViewer or installed fonts"
                        )
                        if search.missing:
                            detail += f", no usable {search.missing} face"
                        if search.stopped_after is not None:
                            detail += f", search stopped after {search.stopped_after} entries"
                        raise FontLoadError(
                            f"native C8/HN-B text requires external fonts ({detail}). "
                            "Use --fonts DIR with CAJViewer Resource/cajfonts or "
                            "a directory containing both cjk.* and latin.*."
                        )
                    protected.extend(opened_fonts.protected)
        except FontLoadError as error:
            return _diagnose(
                stderr,
                error.message,
                EXIT_USAGE if error.is_usage else EXIT_FAILURE,
            )

        with (
            _staged_pdf(command.output, stdout, protected, force=command.force) as out_file,
            progress.terminal(None if command.quiet else stderr),
        ):
            if not command.quiet and search.choices:
                _report_fonts(stderr, search)
            opts = ConvertOptions(
                include_bookmarks=command.bookmarks,
                allow_damaged=command.allow_damaged,
                fonts=None if opened_fonts is None else opened_fonts.fonts,
            )
            if ttkn_response is not None:
                report = convert_with_ttkn_response(
                    source, out_file, ttkn_response, limits, progress, opts
                )
            else:
                report = convert(source, out_file, limits, progress, opts)
        info_for_warnings = DocumentInfo(
            format=report.format,
            variant=report.variant,
            outline=report.outline,
            application_info=report.application_info,
        )
        try:
            write_warnings(stderr, info_for_warnings)
        except (OSError, ValueError):
            pass
        if report.substituted_glyphs > 0:
            sub_line = (
                f"{PROGRAM}: warning: {report.substituted_glyphs} private-use glyph(s) rendered "
                "with a visual substitute; original private-use codes retained in PDF ActualText\n"
            )
            try:
                _write_all(stderr, sub_line.encode("utf-8"))
            except (OSError, ValueError):
                pass
        for omitted in report.omitted_pages:
            line = (
                f"{PROGRAM}: warning: page {omitted.page_index + 1} replaced with a "
                f"blank page (damaged input at byte {omitted.offset})\n"
            )
            try:
                _write_all(stderr, line.encode("utf-8"))
            except (OSError, ValueError):
                pass
        return EXIT_PARTIAL if report.omitted_pages else EXIT_SUCCESS
    except Caj2pdfError as error:
        role = unreadable_font(opened_fonts, error, limits, cancellation)
        if role:
            return _diagnose(
                stderr,
                f"cannot read external {role} font; check --fonts DIR or the font file",
                EXIT_FAILURE,
            )
        empty = False
        try:
            handle.seek(0, os.SEEK_END)
            empty = handle.tell() == 0
        except OSError:
            pass
        return _diagnose(
            stderr,
            f"cannot convert {name}: {_describe(error, progress, empty)}",
            EXIT_FAILURE,
        )
    except InputFailure as error:
        return _diagnose(stderr, error.message, EXIT_FAILURE)
    except (OSError, ValueError) as error:
        if command.output == "-":
            message, code = _stdout_failure(error)
            return _diagnose(stderr, message, code)
        detail = str(error) if isinstance(error, ValueError) else _io_error_text(error)
        return _diagnose(
            stderr,
            f"cannot write '{command.output}': {detail}",
            EXIT_FAILURE,
        )
    finally:
        if ttkn_response is not None:
            ttkn_response.clear()
        if opened_fonts is not None:
            opened_fonts.close()
        if resp_close is not None:
            resp_close()
        close()


_ASCII_WS_SET = frozenset((9, 10, 12, 13, 32))


def _read_ttkn_response_handle(handle: BinaryIO) -> TtknResponse:
    """Read up to 35 bytes from an open TTKN response file without leaking contents."""
    buf = bytearray(35)
    length = 0
    try:
        while length < 35:
            chunk = handle.read(35 - length)
            if not chunk:
                break
            n = len(chunk)
            buf[length : length + n] = chunk
            length += n
    except OSError:
        for i in range(len(buf)):
            buf[i] = 0
        raise InputFailure("cannot read TTKN response file") from None
    try:
        start = 0
        end = length
        while start < end and buf[start] in _ASCII_WS_SET:
            start += 1
        while end > start and buf[end - 1] in _ASCII_WS_SET:
            end -= 1
        return TtknResponse(memoryview(buf)[start:end])
    except Caj2pdfError as error:
        raise InputFailure(str(error)) from None
    finally:
        for i in range(len(buf)):
            buf[i] = 0


def _run_inspect(
    command: InspectCommand,
    stdin: BinaryIO | None,
    stdout: ByteSink,
    stderr: ByteSink,
    cancellation: Cancellation,
) -> int:
    limits = Limits()
    name = "standard input" if command.input == "-" else f"'{command.input}'"
    try:
        handle, close = _open_input(command.input, limits.max_input_bytes, stdin)
    except InputFailure as error:
        return _diagnose(stderr, error.message, EXIT_FAILURE)
    try:
        progress = _Reported(cancellation)
        options = InspectOptions(bookmarks=True, structure=command.pages)
        # The document report and the per-page report each take the size anew
        # (`ranged`, document.rs:42-44), so the second step judges the input as
        # it is then, not as it was when the first step opened it.
        try:
            source = FileSource(handle)
        except Caj2pdfError as error:
            return _diagnose(stderr, f"cannot inspect {name}: {error}", EXIT_FAILURE)
        try:
            info = inspect(source, limits, progress, options)
        except Caj2pdfError as error:
            return _diagnose(
                stderr,
                f"cannot inspect {name}: {_describe(error, progress, source.size() == 0)}",
                EXIT_FAILURE,
            )
        try:
            write_warnings(stderr, info)
        except (OSError, ValueError):
            pass
        try:
            if command.json:
                write_json(stdout, info, command.bookmarks, command.pages)
            else:
                write_text(stdout, info, command.bookmarks, command.pages)
            if command.pages:
                failure = _write_pages(
                    handle, info, limits, name, stdout, stderr, command.json, cancellation
                )
                if failure is not None:
                    return failure
            _flush(stdout)
        except (OSError, ValueError) as error:
            message, code = _stdout_failure(error)
            return _diagnose(stderr, message, code)
        return EXIT_SUCCESS
    finally:
        close()


def _write_pages(
    handle: BinaryIO,
    info: DocumentInfo,
    limits: Limits,
    name: str,
    stdout: ByteSink,
    stderr: ByteSink,
    json: bool,
    cancellation: Cancellation,
) -> int | None:
    """Stream the per-page report after the document report (document.rs:201-225).

    `handle` is the input, already open; its size is snapshotted here again, as
    `write_pages` builds a new source, so an input rewritten since the document
    report is refused by the container reader instead of being reported page
    by page against a stale size.  Returns the exit status of a failure, or
    `None` when the report was written.
    """
    report = _PageReport(Pages(stdout, json))
    try:
        available = inspect_pages(
            FileSource(handle), info, limits, _Reported(cancellation), report
        )
        if not available:
            report.pages.unavailable(info.format)
        _flush(stdout)
    except Caj2pdfError as error:
        if report.failed is not None:
            message, code = _stdout_failure(report.failed)
            return _diagnose(stderr, message, code)
        return _diagnose(stderr, f"cannot inspect {name}: {error}", EXIT_FAILURE)
    except (OSError, ValueError) as error:
        message, code = _stdout_failure(error)
        return _diagnose(stderr, message, code)
    return None


def main(argv: Sequence[str] | None = None) -> int:
    """The entry point: parse `argv` (the command line by default), run the command and
    return its exit status."""
    args = list(sys.argv[1:] if argv is None else argv)
    stdout: ByteSink = getattr(sys.stdout, "buffer", None) or io.BytesIO()
    stderr: ByteSink = getattr(sys.stderr, "buffer", None) or io.BytesIO()
    try:
        command = parse(args)
    except UsageError as error:
        return _diagnose(stderr, error.message, EXIT_USAGE)
    # NiceGUI/uvicorn install their own signal handlers when serving UI commands.
    if isinstance(command, (GuiCommand, WebCommand)):
        try:
            return run(
                command,
                getattr(sys.stdin, "buffer", None),
                stdout,
                stderr,
                _ProcessCancellation(),
            )
        except QueueInUseError as error:
            if isinstance(command, GuiCommand) and sys.platform == "win32":
                # The windowed launcher has no console for the diagnostic.
                import ctypes

                ctypes.windll.user32.MessageBoxW(0, str(error), "知网文档转换", 0x30)
            return _diagnose(stderr, str(error), EXIT_FAILURE)
        except KeyboardInterrupt:
            return EXIT_CANCELLED
    cancellation = _ProcessCancellation()
    if threading.current_thread() is threading.main_thread():
        cancellation.install()
    try:
        return run(command, getattr(sys.stdin, "buffer", None), stdout, stderr, cancellation)
    except KeyboardInterrupt:
        return EXIT_CANCELLED
    finally:
        cancellation.restore()
