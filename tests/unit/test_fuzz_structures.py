"""Fuzz of the stage 1 readers with truncated and corrupted sample documents.

The rule under test: after a truncation at any offset, or any change of bytes,
every entry point either returns a result or raises a Caj2pdfError whose
offset, when it has one, is an int in the unsigned 64-bit range (0 to 2**64 - 1),
the range of the Rust `Location`.  A field past the end of a truncated input is
located at its own offset, so the offset is not bounded by the input size.  No
other exception escapes, no call hangs, and no allocation exceeds the Limits
in force.

Inputs are the 27 HN and C8 samples of the reference matrix plus a few samples
of its other detected formats, located by SHA-256 under the samples directory
(never by file name, and nothing of them is copied into the project).  A
truncation or a change is applied at structured offsets taken from a parse of
the original: the start and end of the header fields, of the page index, of
every page row, of every image record, its descriptor and payload, of every
outline record and of the trailer window, each one and one byte before and
after it; at random offsets; or the input is random bytes or empty.

Every case drives the entry points in process: detect_format and
detect_source; Hnc8Reader.open with the enumeration of pages and image
records; the JPEG metadata reader on image record payloads; inspect_text; the
outline reader in count and list mode; the application info report; inspect()
with and without the bookmarks and pages options, with both report writers
and the per-page report; and the command line on a scratch copy of the
mutated bytes.  The quick test keeps its case count per sample within a
budget (the header offsets, the first and last records of each kind, a few
random mutations), and runs the per-page report and the command line with
--pages only on every page-count-th case, at most every 48th; the test marked
full takes every structured offset, reads up to eight page texts and JPEG
records per case, and traces the memory every fourth case allocates.

Seeds are fixed.  A violation names the sample, the offset and the mutation
that produced it, the entry point and the exception.  The sweep of one sample
runs in a worker thread whose heartbeat a watcher checks, so a hang is
reported with the case that produced it instead of blocking the suite.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import pathlib
import random
import sys
import tempfile
import threading
import time
import traceback
import tracemalloc
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

import pytest

from caj2pdf_py import cli
from caj2pdf_py.core.bookmarks import Collected, CountingVisitor
from caj2pdf_py.core.detect import InputFormat, detect_format, detect_source
from caj2pdf_py.core.error import U64_MAX, Caj2pdfError
from caj2pdf_py.core.hnc8 import (
    Hnc8Reader,
    ImageRecord,
    Variant,
    application_info_trailer,
    inspect_text,
    read_type2_jpeg_info,
    visit_bookmarks,
)
from caj2pdf_py.core.hnc8.appinfo import application_info_report
from caj2pdf_py.core.inspect import (
    InspectOptions,
    Pages,
    inspect,
    inspect_pages,
    write_json,
    write_text,
    write_warnings,
)
from caj2pdf_py.core.iosrc import BytesSource
from caj2pdf_py.core.limits import Limits

TIME_LIMIT_SECONDS = 10.0
"""A call that makes no progress for this long is a hang."""

SEED = 0x5EED2026
"""The base seed; each sample's generator is seeded from it and the sample's SHA-256."""

OTHER_FORMATS = ("CAJ", "KDH", "PDF", "TEB")
"""Families of the matrix whose readers this build lacks; their samples exercise detection."""

OTHER_FORMAT_SAMPLES = 2
"""Samples taken per other family, in matrix order."""

HEADER_FIELD_BYTES = 4
"""Width of the header fields whose start and end are structured offsets."""

HEADER_VALUE_FIELDS = ("page_count", "outline_count")
"""Header fields whose whole value is overwritten with each header pattern."""

MAX_CLI_BYTES = 4 * 1024 * 1024
"""Largest mutated input the command line is run on; larger samples skip it."""

FULL_RECORDS = 8
"""JPEG records and page texts one case reads at most in the full sweep (the first and
the last ones); a long document would otherwise spend seconds per case."""

MEMORY_FACTOR = 2
"""How many max_allocation_bytes one entry point call may have live at its peak.

The readers hold at most a few bounded buffers at once (an input and an output
window, a decoded package and its window, a list of bookmarks); a single
allocation never exceeds the limit, and the peak traced here stays within a
small multiple of it.  tracemalloc sees Python allocations only: the zlib
state and the C-level buffers are not counted.
"""

ProjectRoot = pathlib.Path(__file__).resolve().parents[2]


def _configured(key: str) -> pathlib.Path | None:
    """The locally configured path of samples_dir or rust_repo (as tests/acceptance/oracle.py)."""
    environment = os.environ.get("CAJ2PDF_" + key.upper())
    if environment:
        return pathlib.Path(environment)
    local = ProjectRoot / "local_paths.json"
    if local.is_file():
        try:
            entry = json.loads(local.read_text(encoding="utf-8")).get(key)
        except ValueError:
            return None
        if entry:
            return pathlib.Path(entry)
    return None


def _matrix_rows() -> list[dict[str, Any]] | None:
    """The rows of the reference matrix, or None when the clone is unavailable."""
    repo = _configured("rust_repo")
    if repo is None:
        return None
    path = repo / "tests" / "conformance" / "matrix.json"
    if not path.is_file():
        return None
    document = json.loads(path.read_bytes().decode("utf-8"))
    return list(document["samples"])


def _locate(wanted: set[str]) -> dict[str, pathlib.Path]:
    """Map each wanted SHA-256 to its local file under the samples directory."""
    root = _configured("samples_dir")
    if root is None or not root.is_dir():
        return {}
    found: dict[str, pathlib.Path] = {}
    for path in root.rglob("*"):
        if not path.is_file() or ".git" in path.parts or path.is_symlink():
            continue
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
        hexdigest = digest.hexdigest()
        if hexdigest in wanted and hexdigest not in found:
            found[hexdigest] = path
        if len(found) == len(wanted):
            break
    return found


@dataclass(frozen=True)
class Sample:
    """One matrix row with its local file."""

    id: str
    sha256: str
    detected_type: str
    path: pathlib.Path

    def read(self) -> bytes:
        return self.path.read_bytes()


def _corpus() -> list[Sample]:
    """The HN/C8 samples and a few of the other detected formats, or a skip with the reason."""
    rows = _matrix_rows()
    if rows is None:
        pytest.skip("the caj2pdf-rust clone is unavailable (rust_repo in local_paths.json)")
    hnc8 = [row for row in rows if row["detected_type"] in ("HN", "C8")]
    others: list[dict[str, Any]] = []
    for family in OTHER_FORMATS:
        others.extend(
            [row for row in rows if row["detected_type"] == family][:OTHER_FORMAT_SAMPLES]
        )
    wanted = {row["sha256"] for row in hnc8 + others}
    paths = _locate(wanted)
    missing = [row["id"] for row in hnc8 + others if row["sha256"] not in paths]
    if missing:
        pytest.skip(
            f"{len(missing)} matrix samples are unavailable under the samples directory "
            f"(samples_dir in local_paths.json), for example {missing[:2]}"
        )
    return [
        Sample(row["id"], row["sha256"], row["detected_type"], paths[row["sha256"]])
        for row in hnc8 + others
    ]


@pytest.fixture(scope="session")
def corpus() -> list[Sample]:
    """The HN/C8 samples and a few samples of the other detected formats."""
    return _corpus()


def _hn_c8(samples: list[Sample]) -> list[Sample]:
    return [sample for sample in samples if sample.detected_type in ("HN", "C8")]


def _sample_of(samples: list[Sample], sample_id: str) -> Sample:
    return next(sample for sample in samples if sample.id == sample_id)


_ROWS = _matrix_rows() or []
_HN_C8_IDS = [row["id"] for row in _ROWS if row["detected_type"] in ("HN", "C8")]
_OTHER_IDS = [
    row["id"]
    for family in OTHER_FORMATS
    for row in [item for item in _ROWS if item["detected_type"] == family][:OTHER_FORMAT_SAMPLES]
]


# --- Structured offsets ---


@dataclass(frozen=True)
class Structures:
    """The structured offsets of one original HN/C8 sample."""

    fields: list[tuple[str, int]]
    """Header fields and other fixed positions, with their start offset."""

    spans: list[tuple[str, int, int]]
    """Page rows, image descriptors and payloads, outline records: name, start, end."""

    record_fields: list[tuple[str, int]]
    """The page and level fields of every outline record, by name and offset."""

    pages: int
    images: int


def _structures(data: bytes) -> Structures:
    """Parse the original and collect the start and end of every structure."""
    reader = Hnc8Reader.open(BytesSource(data), Limits())
    header = reader.header
    variant = header.variant
    fields: list[tuple[str, int]] = [("signature", 0), ("signature_end", 4)]
    record_fields: list[tuple[str, int]] = []
    if variant is Variant.C8:
        fields += [
            ("page_count", 0x08),
            ("native_mode", 0x0C),
            ("native_origin", 0x1C),
            ("page_size", 0x20),
        ]
    else:
        fields += [("hn_marker", 4), ("hn_marker_end", 8), ("page_count", 0x90)]
        if variant is Variant.HN_B:
            fields += [
                ("index_layout", 0x88),
                ("native_mode", 0x94),
                ("native_origin", 0xA4),
                ("page_size", 0xA8),
            ]
        else:
            fields += [
                ("page_size", 0xA8),
                ("outline_count", 0x158),
                ("outline_first", 0x15C),
            ]
    index = header.page_index
    fields += [("page_index_start", index.offset), ("page_index_end", index.checked_end())]
    spans: list[tuple[str, int, int]] = []
    if variant is Variant.HN_A:
        count = (index.offset - 0x15C) // 308
        for ordinal in range(count):
            start = 0x15C + ordinal * 308
            spans.append((f"outline[{ordinal}]", start, start + 308))
            record_fields += [
                (f"outline[{ordinal}].page", start + 280),
                (f"outline[{ordinal}].level", start + 304),
            ]
    pages = 0
    images = 0
    while True:
        row = reader.next_page()
        if row is None:
            break
        pages += 1
        row_bytes = reader.page_row_bytes
        spans.append((f"page[{row.page_number}]", row.row_offset, row.row_offset + row_bytes))
        spans.append((f"page[{row.page_number}].text", row.text.offset, row.text.checked_end()))
        while True:
            record = reader.next_image()
            if record is None:
                break
            images += 1
            name = f"image[{record.page_number}.{record.image_number}]"
            spans.append((name, record.descriptor_offset, record.descriptor_offset + 12))
            spans.append((name + ".payload", record.payload.offset, record.payload.checked_end()))
    size = len(data)
    fields += [
        ("trailer_window", max(0, size - 32)),
        ("trailer_window_end", size),
        ("end", size),
    ]
    try:
        trailer = application_info_trailer(reader)
    except Caj2pdfError:
        # A defective trailer (a marker without its offset) makes the tail absent.
        trailer = None
    if trailer is not None:
        fields.append(("appinfo_marker", trailer.marker))
    return Structures(fields, spans, record_fields, pages, images)


@dataclass(frozen=True)
class Offset:
    """A structured offset: its name, its position, and whether header patterns apply."""

    name: str
    offset: int
    header: bool


def _sample_offsets(structures: Structures, full: bool) -> list[Offset]:
    """The offsets to mutate, in a fixed order: the header fields with their end, then
    the spans (every one in the full run, else the first and last of each kind),
    each with its end."""
    offsets: list[Offset] = []
    fixed = ("signature", "signature_end", "hn_marker", "hn_marker_end")
    ends = ("page_count", "outline_count", "page_index_start", "trailer_window")
    for name, offset in structures.fields:
        offsets.append(Offset(name, offset, name in HEADER_VALUE_FIELDS))
        if name in ends or (full and name not in fixed):
            offsets.append(Offset(name + "_end", offset + HEADER_FIELD_BYTES - 1, False))
    record_fields = structures.record_fields
    if not full and len(record_fields) > 4:
        record_fields = record_fields[:2] + record_fields[-2:]
    offsets += [Offset(name, offset, False) for name, offset in record_fields]
    by_kind: dict[str, list[tuple[str, int, int]]] = {}
    for span in structures.spans:
        kind = span[0].split("[", 1)[0].split(".", 1)[0]
        by_kind.setdefault(kind, []).append(span)
    for kind in sorted(by_kind):
        spans = by_kind[kind]
        chosen = spans if full else spans[:1] + spans[-1:]
        for name, start, end in chosen:
            offsets.append(Offset(name, start, False))
            offsets.append(Offset(name + "_end", end, False))
    return offsets


# --- Mutations ---


@dataclass(frozen=True)
class Case:
    """One mutated input: its bytes (or a view of the original), the input size and a label."""

    label: str
    data: bytes | memoryview | bytearray
    size: int


def _truncation(label: str, data: bytes, size: int) -> Case:
    return Case(label, memoryview(data)[:size], size)


def _changed(label: str, buffer: bytearray, offset: int, replacement: bytes) -> Case:
    """Write replacement at offset of buffer, a copy of the original."""
    buffer[offset : offset + len(replacement)] = replacement
    return Case(label, buffer, len(buffer))


def _restore(buffer: bytearray, original: bytes, offset: int, length: int) -> None:
    buffer[offset : offset + length] = original[offset : offset + length]


def _header_values(rng: random.Random) -> list[bytes]:
    """Byte patterns for a header field: zero, all ones, the i32 extremes and a random word."""
    return [b"\x00", b"\xff", b"\x00\x00\x00\x80", b"\xff\xff\xff\x7f", rng.randbytes(4)]


def _cases(
    rng: random.Random, sample: Sample, structures: Structures, full: bool
) -> Iterator[Case]:
    """Every mutation of one sample, in a fixed order for a fixed seed: the empty and
    random inputs, then each structured offset with its truncations and changes, then
    random offsets."""
    data = sample.read()
    size = len(data)
    offsets = _sample_offsets(structures, full)
    buffer = bytearray(data)

    yield Case("empty", b"", 0)
    yield Case("random_header", rng.randbytes(1024), 1024)
    for length in (1, 4, 5, 8):
        yield Case(f"truncate@{length}(head)", memoryview(data)[:length], length)

    for position, point in enumerate(offsets):
        name, offset = point.name, point.offset
        cuts = (-1, 0, 1) if full or point.header or position < 4 else (0,)
        for delta in cuts:
            cut = offset + delta
            if 0 <= cut <= size:
                yield _truncation(f"truncate@{cut}({name}{delta:+d})", data, cut)
        if offset >= size or name in ("signature", "signature_end", "hn_marker", "hn_marker_end"):
            continue
        patterns = _header_values(rng) if point.header else [rng.randbytes(1)]
        for replacement in patterns:
            replacement = replacement[: size - offset]
            yield _changed(
                f"set[{offset}:{offset + len(replacement)}]={replacement.hex()} ({name})",
                buffer,
                offset,
                replacement,
            )
            _restore(buffer, data, offset, len(replacement))

    for _ in range(200 if full else 6):
        offset = rng.randrange(size)
        length = min(rng.choice((1, 1, 2, 4, 8)), size - offset)
        replacement = rng.randbytes(length)
        yield _changed(
            f"random set[{offset}:{offset + length}]={replacement.hex()}",
            buffer,
            offset,
            replacement,
        )
        _restore(buffer, data, offset, length)
    for _ in range(100 if full else 3):
        cut = rng.randrange(size + 1)
        yield _truncation(f"random truncate@{cut}", data, cut)


# --- Running the entry points ---


class Hang(Exception):
    """A call did not return within the time limit."""


def _watch(sweep: Sweep, worker: threading.Thread) -> None:
    """Wait for the sweep's worker, raising Hang in the caller when the worker's
    heartbeat stops advancing for longer than the time limit.

    The worker thread cannot be stopped: the daemon thread is left behind and the
    sweep abandoned, since a hang is a defect to fix before the rest of the sweep
    matters.  A call stuck inside a C function that never releases the GIL would
    block this watch as well; every such call here is bounded by its input.
    """
    while True:
        worker.join(0.25)
        if not worker.is_alive():
            return
        stale = time.monotonic() - sweep.heartbeat
        if stale > TIME_LIMIT_SECONDS:
            frames = sys._current_frames()
            stack = frames.get(worker.ident)
            where = "" if stack is None else "".join(traceback.format_stack(stack)[-6:])
            raise Hang(
                f"no result for {stale:.1f} s at case #{sweep.case_number} "
                f"{sweep.label}, entry point {sweep.entry}\n{where}"
            )


class _Binary(io.BytesIO):
    """A ByteSink for the reports; its flush is a no-op like a pipe's."""


class _Heartbeat:
    """A Progress that keeps the sweep's heartbeat current as a report reads the source.

    The per-page report is one entry point call that reads every page; without
    this, a long document under the memory tracing (which slows allocations
    several times) would look like a hang to the watcher.
    """

    def __init__(self, sweep: Sweep) -> None:
        self._sweep = sweep

    def format(self, format: InputFormat | None) -> None:
        return None

    def input_read(self, done: int, total: int) -> None:
        self._sweep.heartbeat = time.monotonic()

    def is_cancelled(self) -> bool:
        return False


class Sweep:
    """Runs every entry point on one case and records the violations."""

    def __init__(self, sample: Sample, full: bool, cli_directory: pathlib.Path | None) -> None:
        self.sample = sample
        self.full = full
        self.cli_directory = cli_directory
        self.heavy_period = 1
        self.case_number = 0
        self.violations: list[str] = []
        self.calls = 0
        self.cli_calls = 0
        self.heartbeat = time.monotonic()
        self.entry = ""
        self.label = ""
        self.trace_cases = False
        self.trace_memory = False

    def sweep_all(self, cases: Iterator[Case]) -> None:
        """Run every case; a hang ends the sweep through _watch.  Tracing memory
        slows every allocation, so it runs on every fourth case of the full sweep."""
        for case in cases:
            self.trace_memory = self.trace_cases and self.case_number % 4 == 0
            if self.trace_memory:
                tracemalloc.start()
            self.run(case)
            if self.trace_memory:
                tracemalloc.stop()
            if len(self.violations) >= 40:
                return

    def _check(self, entry: str, function: Callable[[], object]) -> None:
        """Run one entry point; a Caj2pdfError is checked for its offset, every other
        exception is a violation.  The heartbeat precedes the call, for _watch."""
        self.calls += 1
        self.entry = entry
        self.heartbeat = time.monotonic()
        started = self.heartbeat
        before = tracemalloc.get_traced_memory()[0] if self.trace_memory else 0
        if self.trace_memory:
            tracemalloc.reset_peak()
        try:
            function()
        except Caj2pdfError as error:
            # A location keeps the offset of the field it names, which may lie past
            # the end of a truncated input; the Rust `Location` holds a u64.
            offset = error.offset
            if offset is not None and not (type(offset) is int and 0 <= offset <= U64_MAX):
                self._record(
                    entry,
                    f"Caj2pdfError offset {offset!r} is not an int in 0..2**64 - 1: {error!r}",
                )
        except Exception as error:  # noqa: BLE001 - every other exception is a violation
            self._record(entry, f"{type(error).__name__}: {error}\n{traceback.format_exc(limit=8)}")
        elapsed = time.monotonic() - started
        if elapsed > TIME_LIMIT_SECONDS / 2:
            self._record(entry, f"slow: {elapsed:.1f} s")
        if self.trace_memory:
            peak = tracemalloc.get_traced_memory()[1] - before
            bound = MEMORY_FACTOR * Limits().max_allocation_bytes
            if peak > bound:
                self._record(entry, f"allocation peak {peak} bytes exceeds {bound}")

    def _record(self, entry: str, detail: str) -> None:
        self.violations.append(
            f"sample {self.sample.id} ({self.sample.detected_type}), case #{self.case_number} "
            f"{self.label}, entry point {entry}: {detail}"
        )

    def run(self, case: Case) -> None:
        """Drive every entry point on case.

        The light entry points run on every case.  The per-page report and the
        command line with --pages, whose cost grows with the page count, run on
        every heavy_period-th case; the command line without --pages runs on every
        case of a sample small enough to spool.
        """
        self.case_number += 1
        self.label = case.label
        data = case.data
        source = BytesSource(data)
        prefix = bytes(memoryview(data)[:1024])
        heavy = self.case_number % self.heavy_period == 1
        if heavy and self.trace_memory:
            # The per-page report of a long document is several times slower
            # under the tracing; its allocations are those of the page texts
            # and records, which the light cases trace.
            tracemalloc.stop()
            self.trace_memory = False
        self._check("detect_format", lambda: detect_format(prefix))
        self._check("detect_source", lambda: detect_source(source, Limits()))
        detected = detect_format(prefix)
        if detected is None or detected.name not in ("HN", "C8"):
            self._check("inspect", lambda: inspect(source, Limits(), _Heartbeat(self)))
            self._command_line(data, pages=False, run=self.case_number % 2 == 1)
            return
        records: list[ImageRecord] = []

        def enumerate_records() -> None:
            reader = Hnc8Reader.open(source, Limits())
            while True:
                row = reader.next_page()
                if row is None:
                    return
                while True:
                    record = reader.next_image()
                    if record is None:
                        break
                    records.append(record)

        self._check("Hnc8Reader.open+next_page+next_image", enumerate_records)
        jpeg = [record for record in records if record.record_type in (1, 2)]
        jpeg = jpeg if self.full else jpeg[:2]
        if len(jpeg) > FULL_RECORDS:
            jpeg = jpeg[: FULL_RECORDS // 2] + jpeg[-FULL_RECORDS // 2 :]
        for record in jpeg:
            self._check(
                f"read_type2_jpeg_info(image {record.page_number}.{record.image_number})",
                lambda record=record: read_type2_jpeg_info(source, record, Limits()),
            )
        pages = sorted({record.page_number for record in records})
        pages = pages if self.full else pages[:1]
        if len(pages) > FULL_RECORDS:
            pages = pages[: FULL_RECORDS // 2] + pages[-FULL_RECORDS // 2 :]
        for number in pages:
            self._check(
                f"inspect_text(page {number})",
                lambda number=number: self._text(source, number),
            )
        for name, visitor in (("count", CountingVisitor()), ("list", Collected(0, Limits()))):
            self._check(
                f"visit_bookmarks({name})",
                lambda visitor=visitor: self._outline(source, visitor),
            )
        self._check(
            "application_info_report",
            lambda: application_info_report(Hnc8Reader.open(source, Limits())),
        )
        combinations = [(False, False), (True, False), (False, True), (True, True)]
        if not self.full:
            combinations = [(True, False), (False, True)]
        for bookmarks, pages_option in combinations:
            options = InspectOptions(bookmarks=bookmarks, structure=pages_option)
            self._check(
                f"inspect(bookmarks={bookmarks}, pages={pages_option})",
                lambda options=options, pages=pages_option: self._inspect_and_write(
                    source, options, pages, heavy and pages
                ),
            )
        self._command_line(data, pages=heavy, run=self.case_number % 2 == 1)

    def _command_line(self, data: bytes | memoryview | bytearray, pages: bool, run: bool) -> None:
        """caj2pdf inspect INPUT --bookmarks [--pages --json] on a scratch copy; the
        plain form runs when run is set, the per-page form when pages is set."""
        if self.cli_directory is None or not (run or pages):
            return
        traced = self.trace_memory
        if traced:
            tracemalloc.stop()
        self.trace_memory = False
        path = self.cli_directory / "input.caj"
        path.write_bytes(bytes(memoryview(data)))
        self.cli_calls += 1
        if run:
            self._check(
                "cli inspect --bookmarks",
                lambda: _run_cli(path, json_report=False, pages=False),
            )
        if pages:
            self._check(
                "cli inspect --bookmarks --pages --json",
                lambda: _run_cli(path, json_report=True, pages=True),
            )
        self.trace_memory = traced
        if traced:
            tracemalloc.start()

    @staticmethod
    def _text(source: BytesSource, number: int) -> None:
        reader = Hnc8Reader.probe_at_page(source, Limits(), start_page=number)
        reader.next_page()
        while reader.next_image() is not None:
            pass
        inspect_text(reader)

    @staticmethod
    def _outline(source: BytesSource, visitor: CountingVisitor | Collected) -> None:
        reader = Hnc8Reader.open(source, Limits())
        visit_bookmarks(reader, 64, reader.header.page_count, lambda page: page - 1, visitor)

    def _inspect_and_write(
        self, source: BytesSource, options: InspectOptions, pages: bool, per_page: bool
    ) -> None:
        progress = _Heartbeat(self)
        info = inspect(source, Limits(), progress, options)
        write_warnings(_Binary(), info)
        write_text(_Binary(), info, list_bookmarks=options.bookmarks, pages=pages)
        write_json(_Binary(), info, list_bookmarks=options.bookmarks, pages=pages)
        if per_page and info.variant is not None:
            for json_report in (False, True) if self.full else (False,):
                report = cli._PageReport(Pages(_Binary(), json_report))
                inspect_pages(source, info, Limits(), progress, report)


def _run_cli(path: pathlib.Path, json_report: bool, pages: bool) -> int:
    """caj2pdf inspect in process, with the report and diagnostics captured."""
    argv = ["inspect", str(path), "--bookmarks"] + (["--pages"] if pages else [])
    argv += ["--json"] if json_report else []
    out = _Binary()
    err = _Binary()
    stdout = io.TextIOWrapper(out, encoding="utf-8", write_through=True)
    stderr = io.TextIOWrapper(err, encoding="utf-8", write_through=True)
    previous = sys.stdout, sys.stderr
    sys.stdout, sys.stderr = stdout, stderr
    try:
        return cli.main(argv)
    finally:
        sys.stdout, sys.stderr = previous


def _sweep(sample: Sample, full: bool) -> str:
    """Fuzz one sample in a worker thread; return a report of its counts and violations."""
    rng = random.Random(SEED ^ int(sample.sha256[:16], 16))
    structures = _structures(sample.read())
    cli_directory: pathlib.Path | None = None
    if sample.path.stat().st_size <= MAX_CLI_BYTES:
        cli_directory = pathlib.Path(tempfile.mkdtemp(prefix="caj2pdf-fuzz-"))
    sweep = Sweep(sample, full, cli_directory)
    # The per-page report costs a time proportional to the page count: it runs on
    # every heavy_period-th case, rarely for a long document in the full sweep.
    sweep.heavy_period = (
        max(4, structures.pages // 4) if full else max(1, min(structures.pages, 48))
    )
    sweep.trace_cases = full
    worker = threading.Thread(
        target=sweep.sweep_all, args=(_cases(rng, sample, structures, full),), daemon=True
    )
    worker.start()
    try:
        _watch(sweep, worker)
    except Hang as hang:
        sweep.violations.append(f"sample {sample.id}: hang: {hang}")
    finally:
        if cli_directory is not None:
            for path in cli_directory.iterdir():
                path.unlink()
            cli_directory.rmdir()
    counts = f"{sweep.case_number} cases, {sweep.calls} calls, {sweep.cli_calls} command line runs"
    return counts + ("\n" + "\n".join(sweep.violations) if sweep.violations else "")


@pytest.mark.parametrize("sample_id", _HN_C8_IDS)
def test_truncated_and_corrupt_hn_c8_inputs_obey_the_rule(
    corpus: list[Sample], sample_id: str
) -> None:
    """The quick sweep: the header offsets, the first and last records of each kind
    and a few random mutations, with the entry points of the quick budget."""
    report = _sweep(_sample_of(_hn_c8(corpus), sample_id), full=False)
    assert "entry point" not in report and "hang" not in report, report


@pytest.mark.parametrize("sample_id", _OTHER_IDS)
def test_other_detected_formats_obey_the_rule(corpus: list[Sample], sample_id: str) -> None:
    """CAJ, KDH, PDF and TEB samples: truncations of the leading bytes and changes at
    the signature, random offsets and the detection window."""
    sample = _sample_of(corpus, sample_id)
    rng = random.Random(SEED ^ int(sample.sha256[:16], 16))
    data = sample.read()
    size = len(data)
    sweep = Sweep(sample, False, None)
    buffer = bytearray(data)
    cases: list[Case] = [Case("empty", b"", 0), Case("random_header", rng.randbytes(1024), 1024)]
    for cut in (0, 1, 2, 3, 4, 5, 7, 8, 16, 1023, 1024, 1025, size - 1, size):
        if 0 <= cut <= size:
            cases.append(_truncation(f"truncate@{cut}", data, cut))
    for offset in (0, 1, 2, 3, 4, 5, 6, 7, 100, 1023, 1024):
        if offset < size:
            replacement = rng.randbytes(4)[: size - offset]
            cases.append(
                _changed(f"set[{offset}]={replacement.hex()}", buffer, offset, replacement)
            )
            _restore(buffer, data, offset, len(replacement))
    for _ in range(12):
        offset = rng.randrange(size)
        replacement = rng.randbytes(8)[: size - offset]
        cases.append(
            _changed(f"random set[{offset}]={replacement.hex()}", buffer, offset, replacement)
        )
        _restore(buffer, data, offset, len(replacement))
    for case in cases:
        sweep.run(case)
    assert not sweep.violations, "\n".join(sweep.violations)


@pytest.mark.full
@pytest.mark.parametrize("sample_id", _HN_C8_IDS)
def test_full_sweep_of_every_structure_and_entry_point(
    corpus: list[Sample], sample_id: str
) -> None:
    """The heavy sweep: every page row, image descriptor and payload, outline record
    and header offset, with one byte before and after each; more JPEG records and
    page texts; every inspect option combination."""
    report = _sweep(_sample_of(_hn_c8(corpus), sample_id), full=True)
    assert "entry point" not in report and "hang" not in report, report
