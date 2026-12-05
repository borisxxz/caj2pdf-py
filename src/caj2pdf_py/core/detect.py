"""Format detection: the input families, the bounded header search and the
progress plumbing around it.

Ported from caj2pdf-rust (MIT licence): the detection part of
`crates/caj2pdf-core/src/operations.rs` (`InputFormat`, `SIGNATURE_BYTES`,
`PDF_HEADER_SEARCH_BYTES`, `Detection`, `detect_format`, `leading_format`, `searched_format`,
`detect_source` and `read_prefix`), the whole of `operations/caa.rs` (`recognizes`) and
the whole of `operations/observe.rs` (`Progress`, `refused`, `Observer` and `Tracked`).  The
facades of operations.rs (`convert`, `inspect`, ...) and `pdf_range`, whose
`PdfRange` belongs to the PDF reader, are not ported here.

An input family is recognized from bytes alone, never from a file name.  A
signature that must start at byte 0 (`%PDF-`, `CAJ`, `KDH`, `HN`, `C8 00 00 00`, `TEB`) is
decided from the first `min(size, 5)` bytes alone; otherwise the CAA descriptor
grammar and a displaced `%PDF-` header are searched in the first
`min(size, 1024)` bytes, read in chunks of at most `limits.io_chunk_bytes`.  An
empty or unrecognized source gives `None`, not an error: the refusal is
`refused()`, which `Observer.resolve` raises after it has reported the
family, or the absence of one, to the `Progress`.

Rust reads into a caller's buffer and gets a count back; a Python
`RangedSource.read_at` returns the bytes it read, so `Tracked.read_at` counts
their length.  Rust integer widths stay explicit: the fields of `Detection`
and the size a source reports are held as u64, and `Tracked` saturates
`offset + count` at the u64 maximum as observe.rs:107 does.
"""

from __future__ import annotations

import operator
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol, cast, runtime_checkable

from .error import U64_MAX, UnsupportedFormatError
from .iosrc import NEVER_CANCEL, Cancellation, RangedSource, read_exact_at
from .limits import Limits

__all__ = [
    "PDF_HEADER_SEARCH_BYTES",
    "SIGNATURE_BYTES",
    "Detection",
    "InputFormat",
    "Observer",
    "Progress",
    "Tracked",
    "detect_format",
    "detect_source",
    "refused",
]


class InputFormat(StrEnum):
    """Recognized input families, in declaration order (operations.rs:25-37).

    Recognition does not imply conversion support.  Every member is named and
    valued as the string of the Rust `name()` (operations.rs:41-52), so
    `InputFormat.PDF.name`, `InputFormat.PDF.value` and `str(InputFormat.PDF)` are all
    `"PDF"`, and both `InputFormat("PDF")` and `InputFormat["PDF"]` return the
    member.
    """

    PDF = "PDF"
    CAJ = "CAJ"
    KDH = "KDH"
    NH = "NH"
    HN = "HN"
    C8 = "C8"
    TEB = "TEB"
    CAA = "CAA"
    """An observed CAA target descriptor, without document pages (operations.rs:35)."""

    def is_convertible(self) -> bool:
        """Whether `convert` converts this family; `inspect` reads every family,
        but reports no page count for the others (operations.rs:54-61)."""
        return self in (
            InputFormat.PDF,
            InputFormat.CAJ,
            InputFormat.KDH,
            InputFormat.HN,
            InputFormat.C8,
        )


SIGNATURE_BYTES = 5
"""Leading bytes that `detect_format` needs to recognize every signature that must
start at byte 0 (operations.rs:64-66)."""

PDF_HEADER_SEARCH_BYTES = 1024
"""Leading bytes searched for a `%PDF-` header that does not start at byte 0.  The
whole five-byte marker must lie within this prefix (operations.rs:68-70)."""

_PDF_SIGNATURE = b"%PDF-"
"""The five-byte PDF header marker (operations.rs:72), private to the Rust module."""

_SIGNATURES: tuple[tuple[bytes, InputFormat], ...] = (
    (_PDF_SIGNATURE, InputFormat.PDF),
    (b"CAJ", InputFormat.CAJ),
    (b"KDH", InputFormat.KDH),
    (b"HN", InputFormat.HN),
    (b"\xc8\0\0\0", InputFormat.C8),
    (b"TEB", InputFormat.TEB),
)
"""The signatures that must start at byte 0, in the order `leading_format` tries them
(operations.rs:114-127)."""


def _u64(name: str, value: int) -> int:
    """A Rust `u64` value: an integer in `0..=U64_MAX`."""
    number = operator.index(value)
    if number < 0 or number > U64_MAX:
        raise ValueError(f"{name} must be in 0..{U64_MAX}, got {number}")
    return number


@dataclass(frozen=True)
class Detection:
    """A recognized input family and where its header starts (operations.rs:74-83).

    `header_offset` is the offset of the `%PDF-` header and always 0 for the
    other families; a PDF reader should treat the input as starting there.
    `bytes_read` counts the leading input bytes read to reach this
    result.  Rust holds both in u64 fields.
    """

    format: InputFormat
    header_offset: int
    bytes_read: int

    def __post_init__(self) -> None:
        for name in ("header_offset", "bytes_read"):
            _u64(name, getattr(self, name))


def detect_format(prefix: bytes | bytearray | memoryview) -> InputFormat | None:
    """Recognize an input family from its leading bytes, never from a file name
    (operations.rs:85-100).

    `prefix` should hold the first `min(PDF_HEADER_SEARCH_BYTES, size)` bytes;
    `SIGNATURE_BYTES` suffice for every signature that starts at byte 0, and bytes
    beyond `PDF_HEADER_SEARCH_BYTES` are ignored.  CAA requires its complete observed
    descriptor fields in the same bounded prefix.  CAJ, KDH, HN, C8 and TEB must
    start at byte 0.  If none matches, a `%PDF-` marker elsewhere in the
    searched prefix still selects PDF, as observed for files with a leading
    newline, byte-order mark or junk line.  Recognition does not imply support;
    the selected reader validates the complete header.
    """
    bounded = (
        prefix[:PDF_HEADER_SEARCH_BYTES]
        if isinstance(prefix, bytes)
        else bytes(memoryview(prefix)[:PDF_HEADER_SEARCH_BYTES])
    )
    format = _leading_format(bounded)
    if format is not None:
        return format
    searched = _searched_format(bounded)
    return None if searched is None else searched[0]


def _searched_format(prefix: bytes) -> tuple[InputFormat, int] | None:
    """The family found away from byte 0 in `prefix`, with the offset of its
    header: 0 for a CAA descriptor, else the offset of the first `%PDF-` whose
    whole marker lies in the first `PDF_HEADER_SEARCH_BYTES` bytes (operations.rs:102-112).

    CAA is tested before the PDF search.  Rust's `windows(5)` yields nothing for a
    prefix shorter than five bytes, as `find` finds nothing there.
    """
    prefix = prefix[:PDF_HEADER_SEARCH_BYTES]
    if _caa_recognizes(prefix):
        return (InputFormat.CAA, 0)
    offset = prefix.find(_PDF_SIGNATURE)
    if offset < 0:
        return None
    return (InputFormat.PDF, offset)


def _leading_format(prefix: bytes | bytearray) -> InputFormat | None:
    """The family whose signature is a prefix of `prefix`, i.e. starts at byte 0;
    `None` when none does (operations.rs:114-127).

    Matching is case-sensitive and takes the signatures in table order; no
    signature is a prefix of another, so the order only shows in that fact.
    """
    for signature, format in _SIGNATURES:
        if prefix.startswith(signature):
            return format
    return None


def detect_source(
    source: RangedSource,
    limits: Limits,
    cancellation: Cancellation = NEVER_CANCEL,
) -> Detection | None:
    """Read the leading bytes of `source` and recognize its input family as
    `detect_format` does, also locating a displaced PDF header (operations.rs:129-161).

    Only `min(SIGNATURE_BYTES, size)` bytes are read when a signature starts at
    byte 0; otherwise CAA fields and a displaced PDF header are searched in at
    most `PDF_HEADER_SEARCH_BYTES` in total, in reads no larger than
    `limits.io_chunk_bytes`.  The limits are validated before anything is read,
    and the size that bounds the two phases is taken once, before the first
    read; every read then checks its range against a fresh `source.size()`, as
    io.rs:255 does, so a source is asked for its size once more per chunk.
    `None` means an empty or unrecognized source.
    """
    limits.validate()
    prefix = bytearray(PDF_HEADER_SEARCH_BYTES)
    size = _u64("size", source.size())
    leading = min(size, SIGNATURE_BYTES)
    _read_prefix(source, prefix, 0, leading, limits, cancellation)
    format = _leading_format(prefix[:leading])
    if format is not None:
        return Detection(format, header_offset=0, bytes_read=leading)
    searched = min(size, PDF_HEADER_SEARCH_BYTES)
    # Only the remainder is read; bytes 0..leading are never requested again.
    _read_prefix(source, prefix, leading, searched, limits, cancellation)
    found = _searched_format(bytes(prefix[:searched]))
    if found is None:
        return None
    return Detection(found[0], header_offset=found[1], bytes_read=searched)


def _read_prefix(
    source: RangedSource,
    prefix: bytearray,
    start: int,
    end: int,
    limits: Limits,
    cancellation: Cancellation,
) -> None:
    """Read `prefix[start:end]` from `source` in consecutive chunks of at most
    `limits.io_chunk_bytes` bytes (operations.rs:164-177).

    Chunk `index` starts at source offset `start + index * io_chunk_bytes`, computed
    from the chunk index and never from the bytes read so far.  An empty range
    yields no chunk and no read.
    """
    chunk_bytes = limits.io_chunk_bytes
    for offset in range(start, end, chunk_bytes):
        count = min(chunk_bytes, end - offset)
        prefix[offset : offset + count] = read_exact_at(
            source, offset, count, limits, cancellation
        )


_CAA_KEYS = ("A1=", "A2=", "B1=", "B2=", "C1=", "C2=", "D1=", "D2=", "DOCTYPE=")
"""The descriptor fields in the order the observed profile lists them (caa.rs:21-23)."""


def _caa_recognizes(prefix: bytes) -> bool:
    """Whether `prefix` is the observed CAA target descriptor profile (caa.rs:7-51).

    Recognition only: opaque targets are neither decoded nor resolved.  The
    profile is the ten lines `[TARGET]`, `A1=`, `A2=`, `B1=`, `B2=`, `C1=`, `C2=`,
    `D1=`, `D2=`, `DOCTYPE=` in this order, each terminated by LF or
    CRLF, followed by nothing but whitespace.  `A1` and `D1` hold ASCII digits;
    `A2` and `D2` ASCII alphanumeric or `+`, `/`, `=`; `B1` and `C1` are `0`;
    `B2` and `C2` are empty; `DOCTYPE` is `NH` or `KDH`.
    """
    try:
        text = prefix.decode("utf-8")
    except UnicodeDecodeError:
        return False
    # Require a line terminator for every field, including DOCTYPE, so a
    # truncated prefix cannot turn DOCTYPE=NH... into a complete field.
    lines = _split_inclusive(text, "\n")
    first = _complete_line(lines[0]) if lines else None
    if first != "[TARGET]":
        return False
    for index, key in enumerate(_CAA_KEYS, start=1):
        if index >= len(lines):
            return False
        line = _complete_line(lines[index])
        if line is None or not line.startswith(key):
            return False
        value = line[len(key) :]
        if key in ("A1=", "D1="):
            valid = value != "" and all("0" <= char <= "9" for char in value)
        elif key in ("A2=", "D2="):
            valid = value != "" and all(
                (char.isascii() and char.isalnum()) or char in "+/=" for char in value
            )
        elif key in ("B1=", "C1="):
            valid = value == "0"
        elif key in ("B2=", "C2="):
            valid = value == ""
        else:
            valid = value in ("NH", "KDH")
        if not valid:
            return False
    return all(all(char in " \t\r\n" for char in line) for line in lines[len(_CAA_KEYS) + 1 :])


def _split_inclusive(text: str, separator: str) -> list[str]:
    """Rust `str::split_inclusive`: split after each `separator`, which stays on
    the piece; a final piece without one is yielded as it is."""
    pieces: list[str] = []
    start = 0
    while True:
        found = text.find(separator, start)
        if found < 0:
            break
        piece_start = start
        start = found + len(separator)
        pieces.append(text[piece_start:start])
    if start < len(text):
        pieces.append(text[start:])
    return pieces


def _complete_line(line: str) -> str | None:
    """`line` without its LF or CRLF terminator; `None` when it has none
    (caa.rs:14-17)."""
    if not line.endswith("\n"):
        return None
    line = line[:-1]
    return line[:-1] if line.endswith("\r") else line


@runtime_checkable
class Progress(Protocol):
    """What a facade operation tells its caller while it runs, and how the
    caller stops it (observe.rs:10-30).

    Every method has a default; a subclass that overrides none of them reports
    nothing and never cancels, like `impl Progress for NeverCancel` (observe.rs:33).
    `Observer` also accepts an object that implements `format` and `input_read`
    without subclassing the protocol; its missing `is_cancelled` is the default.
    """

    def format(self, format: InputFormat | None) -> None:
        """The input family, given in the options or detected from the leading
        signature; `None` when the input is empty or unrecognized.  Called once,
        before the operation refuses the family or reads past the signature."""

    def input_read(self, done: int, total: int) -> None:
        """The furthest document byte read so far advanced to `done` of the
        document's `total` bytes.  Format engines read their indexes first and
        then page payloads in order, so this advances with the operation."""

    def is_cancelled(self) -> bool:
        """Whether the caller asked to stop; checked between rows, pages and I/O
        chunks.  A cancelled operation fails with `ErrorKind.CANCELLED` and does not
        undo bytes already written."""
        return False


class _CancellationProgress:
    """A bare `Cancellation` as a `Progress` that reports nothing.

    Rust gives `NeverCancel` every default of `Progress` (observe.rs:33); a Python
    signal such as `NEVER_CANCEL` has `is_cancelled` only, so it is wrapped.
    """

    def __init__(self, cancellation: Cancellation) -> None:
        self._cancellation = cancellation

    def format(self, format: InputFormat | None) -> None:
        return None

    def input_read(self, done: int, total: int) -> None:
        return None

    def is_cancelled(self) -> bool:
        return self._cancellation.is_cancelled()


class _Uncancelled:
    """A `Progress` without `is_cancelled`: it never cancels, the default of
    observe.rs:24-30 that a Rust implementor inherits without writing it."""

    __slots__ = ("_progress",)

    def __init__(self, progress: Progress) -> None:
        self._progress = progress

    def format(self, format: InputFormat | None) -> None:
        self._progress.format(format)

    def input_read(self, done: int, total: int) -> None:
        self._progress.input_read(done, total)

    def is_cancelled(self) -> bool:
        return False


def _reports_progress(progress: object) -> bool:
    """Whether `progress` has the two reporting methods of a `Progress`."""
    return callable(getattr(progress, "format", None)) and callable(
        getattr(progress, "input_read", None)
    )


def refused() -> UnsupportedFormatError:
    """The refusal of an empty, unrecognized or unaccepted input: an
    `UNSUPPORTED_FORMAT` error without offset, context or reason (observe.rs:35-40).
    `Progress.format` has named the family, if any."""
    return UnsupportedFormatError()


class Observer:
    """One operation's view of a `Progress` (observe.rs:42-91).

    `progress` is the caller's `Progress`, or a bare `Cancellation` such as
    `NEVER_CANCEL`, which reports nothing.  Any object with `format` and
    `input_read` methods is a `Progress`, whether or not it subclasses the
    protocol; one that does not define `is_cancelled` never cancels, the
    default of observe.rs:24-30.
    """

    def __init__(self, progress: Progress | Cancellation) -> None:
        if _reports_progress(progress):
            if not callable(getattr(progress, "is_cancelled", None)):
                progress = _Uncancelled(cast("Progress", progress))
            self.progress: Progress = cast("Progress", progress)
        else:
            self.progress = _CancellationProgress(cast("Cancellation", progress))

    def track(self, source: RangedSource) -> Tracked:
        """`source` reporting its furthest byte read to the caller (observe.rs:55-61)."""
        return Tracked(source, self)

    def resolve(
        self, source: RangedSource, format: InputFormat | None, limits: Limits
    ) -> Detection:
        """Use `format`, or detect it, and report it; an empty or unrecognized
        input is then refused (observe.rs:66-84).

        An explicit format skips detection, so an explicit PDF must start with
        its `%PDF-` header.  The family, or its absence, is reported exactly
        once, whether or not the input is recognized.  During detection this
        observer is the cancellation signal: `Progress.is_cancelled` decides.
        """
        if format is not None:
            detection: Detection | None = Detection(format, header_offset=0, bytes_read=0)
        else:
            detection = detect_source(source, limits, self)
        self.progress.format(None if detection is None else detection.format)
        if detection is None:
            raise refused()
        return detection

    def is_cancelled(self) -> bool:
        """`Cancellation` for detection: the caller's `Progress.is_cancelled` (observe.rs:87-91)."""
        return self.progress.is_cancelled()


class Tracked:
    """The document source of one operation (observe.rs:93-115), reporting the
    furthest byte read to the observer's `Progress`."""

    def __init__(self, source: RangedSource, observer: Observer) -> None:
        self._source = source
        self._observer = observer
        self._furthest = 0

    def size(self) -> int:
        return self._source.size()

    def read_at(self, offset: int, length: int) -> bytes:
        """Read through to the source, then report `offset + count` when it advances.

        A failing read propagates unchanged and reports nothing.  The end
        saturates at the u64 maximum (`saturating_add`, observe.rs:107) and is
        reported once per advance, with the source's size read after the read.
        """
        data = self._source.read_at(offset, length)
        end = min(offset + len(data), U64_MAX)
        if end > self._furthest:
            self._furthest = end
            self._observer.progress.input_read(end, self._source.size())
        return data
