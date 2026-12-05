"""The command line of this build: `python -m caj2pdf_py inspect INPUT [options]`.

Ports the inspect parts of the caj2pdf-rust command line (MIT licence): the
argument rules of `crates/caj2pdf-cli/src/command.rs:231-248, 278-286` and
their documented wording (`command.rs:567-617`), the input opening of
`files.rs:86-123`, the refusals of `document.rs:42-61, 127-145, 201-225`, the
output, warning and diagnostic flow of `main.rs:188-209, 240-251` and the
cooperative cancellation of `signals.rs`.  This build has no conversion, so
`inspect` is its only command and any other invocation is a usage error.

Exit status: 0 for any recognized format (and for `--help` and `--version`),
1 for an I/O failure, a malformed or unrecognized input or a failed standard
output, 2 for invalid arguments.  Diagnostics go to standard error as
`caj2pdf: error: MESSAGE`; the report is written as UTF-8 bytes to standard
output, so redirected output does not depend on the console code page.
"""

from __future__ import annotations

import importlib.metadata
import io
import os
import signal
import sys
import tempfile
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import BinaryIO, cast

from .core.detect import InputFormat, Progress
from .core.error import Caj2pdfError, invalid
from .core.hnc8 import ImageRecord, PageRecord, TextStructure
from .core.inspect import (
    DocumentInfo,
    InspectOptions,
    Pages,
    PageVisitor,
    inspect,
    inspect_pages,
    write_json,
    write_text,
    write_warnings,
)
from .core.iosrc import ByteSink, Cancellation, FileSource
from .core.limits import Limits

__all__ = [
    "EXIT_CANCELLED",
    "EXIT_FAILURE",
    "EXIT_SUCCESS",
    "EXIT_USAGE",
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
EXIT_CANCELLED = 130
"""The status of a repeated termination signal (signals.rs:92-100)."""

COPY_CHUNK = 64 * 1024
"""Bytes read from standard input at a time while spooling it (files.rs:21)."""

TOP_USAGE = """usage: caj2pdf inspect INPUT [--json] [--bookmarks] [--pages]
       caj2pdf gui [--data-dir DIR]
       caj2pdf web [--host HOST] [--port PORT] [--no-open] [--data-dir DIR] [--password PWD]"""

ABOUT = """Inspect CNKI CAJ-family documents and manage batch queues via desktop or web UI.

This build (the Python port) only inspects documents; it does not convert any
format to PDF yet. It recognizes CAJ, KDH, PDF, HN, C8, NH, TEB and CAA
inputs, reads the metadata of HN and C8 documents and the outline of HN-A
documents, and reports every format as not convertible.

Exit status: 0 on success, 2 for invalid arguments, 1 for other failures."""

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


Command = InspectCommand | GuiCommand | WebCommand | Help | Version

_FLAGS = ("--json", "--bookmarks", "--pages")
"""The inspect flags, each repeatable so that the last one wins (command.rs:236-247)."""

_SUBCOMMAND_REFUSAL = "only the inspect, gui and web commands are available in this build"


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
    if args[0] == "inspect":
        return _parse_inspect(args[1:])
    if args[0] == "gui":
        return _parse_gui(args[1:])
    if args[0] == "web":
        return _parse_web(args[1:])
    raise UsageError(_SUBCOMMAND_REFUSAL)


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


def _version() -> str:
    try:
        return importlib.metadata.version("caj2pdf-py")
    except importlib.metadata.PackageNotFoundError:
        return "0.1.0"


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


class _Reported(Progress):
    """The core's view of one operation (`Progress`, progress.rs:8-28): the family
    it reported, for diagnostics; nothing is printed, and the process signal cancels."""

    def __init__(self, cancellation: Cancellation) -> None:
        self.reported: bool = False
        self.reported_format: InputFormat | None = None
        self._cancellation = cancellation

    def format(self, format: InputFormat | None) -> None:
        self.reported = True
        self.reported_format = format

    def input_read(self, done: int, total: int) -> None:
        return None

    def is_cancelled(self) -> bool:
        return self._cancellation.is_cancelled()


def _describe(error: Caj2pdfError, progress: _Reported, empty: bool) -> str:
    """The CLI wording of a core error (document.rs:49-61, with no refusal wording)."""
    if progress.reported and progress.reported_format is None:
        return "input is empty" if empty else "unrecognized input format"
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
        text = command.text if isinstance(command, Help) else f"caj2pdf-py {_version()}\n"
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
    return _run_inspect(command, stdin, stdout, stderr, cancellation)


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
