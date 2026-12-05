"""Format detection: the tests of operations.rs, caa.rs and observe.rs.

Ports of caj2pdf-rust crates/caj2pdf-core/src/operations.rs:212-498 (nine
tests; the facade test is reduced to its detection part until the inspect and
convert facades exist) and operations/observe.rs:137-177 (two tests).
operations/caa.rs has no test module: its behaviour is covered through
detect_format.

Every expected value is read from the Rust source; no Rust test was run.
Where a Rust test matches loosely, the port also asserts the values derived
from the source: the expected and available counts of the truncated short
source (io.rs:255 and io.rs:271), the number of cancellation queries before a
cancelled detection fails (io.rs:256 and io.rs:269), and the input_read events
that detection raises through a Tracked source (observe.rs:78 and
observe.rs:105-114).
"""

from __future__ import annotations

import hashlib

import pytest

from caj2pdf_py.core.detect import (
    PDF_HEADER_SEARCH_BYTES,
    SIGNATURE_BYTES,
    Detection,
    InputFormat,
    Observer,
    Progress,
    detect_format,
    detect_source,
)
from caj2pdf_py.core.error import (
    U64_MAX,
    ErrorKind,
    LimitExceededError,
    MalformedError,
    NoContext,
    OperationCancelledError,
    TruncatedError,
    UnsupportedFormatError,
)
from caj2pdf_py.core.iosrc import NEVER_CANCEL, BytesSource, CancelAfter, RangedSource
from caj2pdf_py.core.limits import MAX_IO_CHUNK, Limits

CAA = (
    b"[TARGET]\n"
    b"A1=1\n"
    b"A2=QQ==\n"
    b"B1=0\n"
    b"B2=\n"
    b"C1=0\n"
    b"C2=\n"
    b"D1=1\n"
    b"D2=Qg==\n"
    b"DOCTYPE=NH\n"
)
"""tests/fixtures/target_descriptor.caa of the reference project: 64 bytes, LF terminators."""

CAA_SHA256 = "378be727fbcde35e5ca23055100c7ef33aae143f9c6148be7d3b8b5748217294"
CAA_TEXT = CAA.decode("ascii")


class Source:
    """Serves 'data' but claims 'claimed' bytes, recording every read as (offset, length)
    (the test source of operations.rs:256-286)."""

    def __init__(self, data: bytes, claimed: int | None = None) -> None:
        self.bytes = data
        self.claimed = len(data) if claimed is None else claimed
        self.reads: list[tuple[int, int]] = []
        self.size_calls = 0

    def size(self) -> int:
        self.size_calls += 1
        return self.claimed

    def read_at(self, offset: int, length: int) -> bytes:
        self.reads.append((offset, length))
        start = min(offset, len(self.bytes))
        count = min(length, len(self.bytes) - start)
        return self.bytes[start : start + count]


def detect(source: RangedSource, limits: Limits) -> Detection | None:
    """detect_source with the shared signal that never trips."""
    return detect_source(source, limits)


# --- InputFormat (operations.rs:25-62 and the CLI test cli/src/tests.rs:1273-1286) ---


@pytest.mark.parametrize(
    ("member", "name", "convertible"),
    [
        (InputFormat.PDF, "PDF", True),
        (InputFormat.CAJ, "CAJ", True),
        (InputFormat.KDH, "KDH", True),
        (InputFormat.NH, "NH", False),
        (InputFormat.HN, "HN", True),
        (InputFormat.C8, "C8", True),
        (InputFormat.TEB, "TEB", False),
        (InputFormat.CAA, "CAA", False),
    ],
)
def test_every_format_has_a_name_and_round_trips_through_it(
    member: InputFormat, name: str, convertible: bool
) -> None:
    """The eight families in declaration order: the Rust name() string, and whether
    convert handles the family (operations.rs:41-61)."""
    assert member.name == name
    assert member.value == name
    assert str(member) == name
    assert InputFormat[name] is member
    assert InputFormat(name) is member
    assert member.is_convertible() is convertible
    assert list(InputFormat) == [
        InputFormat.PDF,
        InputFormat.CAJ,
        InputFormat.KDH,
        InputFormat.NH,
        InputFormat.HN,
        InputFormat.C8,
        InputFormat.TEB,
        InputFormat.CAA,
    ]


# --- detect_format (operations.rs:213-254) ---


@pytest.mark.parametrize(
    ("prefix", "expected"),
    [
        (b"%PDF-1.7", InputFormat.PDF),
        (b"CAJ\0", InputFormat.CAJ),
        (b"KDH 2.00", InputFormat.KDH),
        (b"HN\0\0", InputFormat.HN),
        (b"\xc8\0\0\0\x01", InputFormat.C8),
        (b"TEB", InputFormat.TEB),
        (b" %PDF-", InputFormat.PDF),
        (b"\xef\xbb\xbf%PDF-1.4", InputFormat.PDF),
        (b"%PDF", None),
        (b"\xc8\0\0", None),
        (b"NH\0\0", None),
        (b" CAJ", None),
        (b"\nKDH 2.00", None),
        (b" TEB", None),
        (b"caj", None),
        (b"", None),
    ],
)
def test_detects_offset_zero_signatures_and_a_displaced_pdf_header(
    prefix: bytes, expected: InputFormat | None
) -> None:
    """operations.rs:213-235: the six byte-0 signatures, each decided from its own
    bytes only; a marker away from byte 0; and inputs that match nothing."""
    assert detect_format(prefix) == expected


def test_displaced_pdf_header_must_fit_in_the_searched_prefix() -> None:
    """operations.rs:238-246: the whole marker must lie in the first 1024 bytes."""
    last = PDF_HEADER_SEARCH_BYTES - len(b"%PDF-")
    assert last == 1019
    prefix = b"x" * last + b"%PDF-1.7"
    assert len(prefix) == 1027
    assert detect_format(prefix) is InputFormat.PDF
    # One more leading byte (1028 in all) puts the marker at 1020: its last byte
    # is beyond the bound.
    assert detect_format(b"x" + prefix) is None


def test_signature_bytes_cover_the_longest_signature() -> None:
    """operations.rs:248-254: five bytes recognize %PDF-, four do not."""
    assert SIGNATURE_BYTES == 5
    assert detect_format(b"%PDF-1.7"[:SIGNATURE_BYTES]) is InputFormat.PDF
    assert detect_format(b"%PDF-"[: SIGNATURE_BYTES - 1]) is None


def test_detect_format_accepts_any_bytes_like_prefix() -> None:
    """A bytearray or memoryview prefix is searched like a bytes one."""
    assert detect_format(bytearray(b"%PDF-1.7")) is InputFormat.PDF
    assert detect_format(memoryview(b"CAJ\0")) is InputFormat.CAJ
    assert detect_format(memoryview(b"\n%PDF-")) is InputFormat.PDF
    assert detect_format(bytearray(b"KDH 2.00")) is InputFormat.KDH


# --- detect_source (operations.rs:256-394) ---


def test_offset_zero_signatures_read_only_the_signature_prefix() -> None:
    """operations.rs:301-311: one read of min(size, 5) bytes, and bytes_read is that
    count, not 5, for a two-byte HN source."""
    source = Source(b"CAJ\0 and %PDF- later")
    assert detect(source, Limits()) == Detection(InputFormat.CAJ, 0, 5)
    assert source.reads == [(0, SIGNATURE_BYTES)]

    short = Source(b"HN")
    assert detect(short, Limits()) == Detection(InputFormat.HN, 0, 2)
    assert short.reads == [(0, 2)]


@pytest.mark.parametrize(
    ("prefix", "offset"),
    [(b"\n", 1), (b"\xef\xbb\xbf", 3), (b"#" * 100 + b"\n", 101)],
)
def test_displaced_pdf_headers_are_located_within_the_bounded_prefix(
    prefix: bytes, offset: int
) -> None:
    """operations.rs:313-331: a leading newline, a UTF-8 byte-order mark, or a junk
    line; the search reads (0, 5) then the 1019-byte remainder."""
    source = Source(prefix + b"%PDF-1.7\n" + b" " * 4096)
    found = detect(source, Limits())
    assert found == Detection(InputFormat.PDF, offset, PDF_HEADER_SEARCH_BYTES)
    tail = PDF_HEADER_SEARCH_BYTES - SIGNATURE_BYTES
    assert source.reads == [(0, SIGNATURE_BYTES), (5, tail)]


def test_the_search_reads_in_io_chunks_and_stops_at_the_source_end() -> None:
    """operations.rs:333-343: with four-byte chunks the ten-byte source is read as
    (0,4), (4,1), (5,4), (9,1)."""
    limits = Limits(io_chunk_bytes=4)
    source = Source(b"\r\n%PDF-1.0")
    assert detect(source, limits) == Detection(InputFormat.PDF, 2, 10)
    assert source.reads == [(0, 4), (4, 1), (5, 4), (9, 1)]


def test_a_header_beyond_the_searched_prefix_or_an_empty_source_is_unrecognized() -> None:
    """operations.rs:345-356: a marker that starts at 1020 is outside the bound, and
    an empty source is not read at all."""
    late = Source(bytes(PDF_HEADER_SEARCH_BYTES - 4) + b"%PDF-1.7\n")
    assert detect(late, Limits()) is None
    assert late.reads[-1] == (5, PDF_HEADER_SEARCH_BYTES - 5)

    empty = Source(b"")
    assert detect(empty, Limits()) is None
    assert empty.reads == []


def test_invalid_limits_fail_before_any_read() -> None:
    """operations.rs:358-365 for a zero chunk size, and the other refusal of
    Limits.validate (limits.rs:54-66) for one above the ceiling; neither reads,
    and the limits are validated before the source's size is even taken
    (operations.rs:141-143)."""
    zero = Source(b"%PDF-1.7")
    with pytest.raises(MalformedError) as raised:
        detect(zero, Limits(io_chunk_bytes=0))
    assert raised.value.reason == "I/O chunk size must be nonzero"
    assert (zero.reads, zero.size_calls) == ([], 0)

    large = Source(b"%PDF-1.7")
    with pytest.raises(LimitExceededError) as raised:
        detect(large, Limits(io_chunk_bytes=MAX_IO_CHUNK + 1))
    error = raised.value
    assert (error.resource, error.limit, error.attempted) == (
        "I/O chunk bytes",
        MAX_IO_CHUNK,
        MAX_IO_CHUNK + 1,
    )
    assert (large.reads, large.size_calls) == ([], 0)


def test_a_source_shorter_than_its_claimed_size_is_truncated() -> None:
    """operations.rs:367-380: a source that claims 64 bytes but holds eight fails in
    the second phase.  The counts follow io.rs:255 (5 + 59 <= 64 passes the range
    check) and io.rs:271 (three of the 59 requested bytes arrive: the literal has
    eight).  The Rust test asserts only the kind and the offset."""
    short = Source(b"\n\n\n\n\n%PD", claimed=64)
    with pytest.raises(TruncatedError) as raised:
        detect(short, Limits())
    error = raised.value
    assert error.kind is ErrorKind.TRUNCATED
    assert (error.offset, error.expected, error.available) == (5, 59, 3)
    assert (error.context, error.reason) == (NoContext(), "")
    assert str(error) == "truncated input at byte 5: expected 59 bytes, available 3"
    assert short.reads == [(0, 5), (5, 59), (8, 56)]


def test_cancellation_before_the_first_read_is_an_error() -> None:
    """operations.rs:382-394: a signal cancelled from its first query fails the
    detection; the check precedes the read (io.rs:256), so nothing is read."""
    source = Source(b"%PDF-1.7")
    signal = CancelAfter.always()
    with pytest.raises(OperationCancelledError) as raised:
        detect_source(source, Limits(), signal)
    assert raised.value.kind is ErrorKind.CANCELLED
    assert signal.queries == 1
    assert source.reads == []


def test_the_input_limit_counts_each_chunk() -> None:
    """io.rs:247-250: max_input_bytes is checked against the length of each chunk,
    not of the whole source, before the chunk is read."""
    source = Source(b"%PDF-1.7")
    with pytest.raises(LimitExceededError) as raised:
        detect(source, Limits(max_input_bytes=4))
    error = raised.value
    assert (error.resource, error.limit, error.attempted) == ("input bytes", 4, 5)
    assert source.reads == []


def test_a_huge_claimed_size_still_reads_small_prefixes() -> None:
    """operations.rs:144 and 153: the prefix is bounded by min(size, 5) and
    min(size, 1024), so a u64-sized source reads five bytes, then reports them
    missing.  A size outside the u64 range is refused, as Rust's type does."""
    huge = Source(b"", claimed=U64_MAX)
    with pytest.raises(TruncatedError) as raised:
        detect(huge, Limits())
    assert (raised.value.offset, raised.value.expected, raised.value.available) == (0, 5, 0)
    assert huge.reads == [(0, 5)]

    class Beyond64:
        def size(self) -> int:
            return U64_MAX + 1

        def read_at(self, offset: int, length: int) -> bytes:
            raise AssertionError("an invalid size must be refused before any read")

    with pytest.raises(ValueError):
        detect_source(Beyond64(), Limits())


# --- CAA recognition (operations.rs:397-441, caa.rs:7-51) ---


def test_the_embedded_caa_fixture_is_the_reference_fixture() -> None:
    """The fixture is synthetic, so the test embeds it; this pins its identity."""
    assert len(CAA) == 64
    assert hashlib.sha256(CAA).hexdigest() == CAA_SHA256


def test_caa_is_recognized_with_crlf_terminators_kdh_and_trailing_whitespace() -> None:
    """operations.rs:403-411: the fixture itself, DOCTYPE=KDH with CRLF terminators,
    and the fixture followed by CR, LF, space and tab; CAA is not convertible
    (operations.rs:56-61)."""
    assert detect_format(CAA) is InputFormat.CAA
    kdh_crlf = CAA_TEXT.replace("DOCTYPE=NH", "DOCTYPE=KDH").replace("\n", "\r\n")
    assert detect_format(kdh_crlf.encode()) is InputFormat.CAA
    assert detect_format(CAA + b"\r\n \t") is InputFormat.CAA
    assert not InputFormat.CAA.is_convertible()


@pytest.mark.parametrize("end", range(len(CAA)))
def test_no_truncated_caa_descriptor_is_recognized(end: int) -> None:
    """operations.rs:414-416: every proper prefix of the fixture fails, because its
    last field has no terminator."""
    assert detect_format(CAA[:end]) is None


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("[TARGET]", "[OTHER]"),
        ("A1=1", "A1="),
        ("D1=1", "D1=-1"),
        ("A2=QQ==", "A2="),
        ("A2=QQ==", "A2=Q!"),
        ("D2=Qg==", "D2=你好"),
        ("A1=1", "A1=²"),
        ("A1=1", "A1=١"),
        ("D1=1", "D1=١٢"),
        ("A2=QQ==", "A2=é"),
        ("B1=0", "B1=1"),
        ("C2=", "C2=unknown"),
        ("B2=\n", ""),
        ("A1=1", "A1=1\nA1=1"),
        ("DOCTYPE=NH", "DOCTYPE=CAS"),
        ("DOCTYPE=NH", "DOCTYPE=NHX"),
    ],
)
def test_a_caa_descriptor_with_a_wrong_field_is_not_recognized(before: str, after: str) -> None:
    """operations.rs:417-435: each replacement breaks one rule of caa.rs:31-42 (the
    header, a required digit field, the base64 alphabet, the fixed 0, an empty
    field, the field order, or DOCTYPE).  The superscript two, the Arabic-Indic
    digits and "é" are the additions of the port: they pass Python's isdigit or
    isalnum but are no ASCII digits or alphanumeric (is_ascii_digit,
    is_ascii_alphanumeric)."""
    assert before in CAA_TEXT
    assert detect_format(CAA_TEXT.replace(before, after).encode()) is None


def test_a_caa_descriptor_with_extra_content_is_not_recognized() -> None:
    """operations.rs:436-441: another field, a byte that is not UTF-8, or a value
    that pushes DOCTYPE beyond the 1024-byte probe bound."""
    assert detect_format(CAA + b"X=extra\n") is None
    assert detect_format(CAA + b"\xff") is None
    long = CAA_TEXT.replace("A2=QQ==", "A2=" + "A" * 1024)
    assert detect_format(long.encode()) is None


def test_caa_terminators_and_trailing_whitespace_follow_the_rust_rules() -> None:
    """Derived from caa.rs:14-17 and caa.rs:47-50 (not asserted by a Rust test): a
    bare CR does not end a line, a key must start at column 0, and trailing
    whitespace needs no terminator."""
    assert detect_format(CAA.replace(b"\n", b"\r")) is None
    assert detect_format(CAA.replace(b"\nA2=", b"\n A2=")) is None
    assert detect_format(CAA + b"   ") is InputFormat.CAA
    assert detect_format(CAA + b"\r") is InputFormat.CAA
    assert detect_format(CAA + b" \x0b") is None  # a vertical tab is not whitespace here


def test_caa_detection_is_chunked_cancellable_and_bounded() -> None:
    """operations.rs:444-468.  The read sequence follows operations.rs:171-175 and
    the query count io.rs:256 and io.rs:269 (both derived, not asserted in Rust):
    with three-byte chunks the detection reads (0,3), (3,2), then 20 more chunks
    up to byte 64; a signal that trips on its third query fails at the check
    before the second chunk is read."""
    limits = Limits(io_chunk_bytes=3)
    source = Source(CAA)
    assert detect(source, limits) == Detection(InputFormat.CAA, 0, 64)
    assert source.reads == [(0, 3), (3, 2)] + [
        (offset, min(3, 64 - offset)) for offset in range(5, 64, 3)
    ]
    assert all(length <= 3 for _, length in source.reads)
    assert sum(length for _, length in source.reads) == 64

    cancelled = Source(CAA)
    signal = CancelAfter(2)
    with pytest.raises(OperationCancelledError) as raised:
        detect_source(cancelled, limits, signal)
    assert raised.value.kind is ErrorKind.CANCELLED
    assert signal.queries == 3
    assert cancelled.reads == [(0, 3)]

    bounded = Source(b"[TARGET]\n" + b"A" * 2048)
    assert detect(bounded, limits) is None
    assert sum(length for _, length in bounded.reads) == PDF_HEADER_SEARCH_BYTES
    assert all(length <= 3 for _, length in bounded.reads)


# --- Progress, Observer and Tracked (observe.rs:123-177) ---


class Recorded(Progress):
    """A progress recording the reported formats and input_read events
    (observe.rs:123-135)."""

    def __init__(self) -> None:
        self.formats: list[InputFormat | None] = []
        self.reads: list[tuple[int, int]] = []

    def format(self, format: InputFormat | None) -> None:
        self.formats.append(format)

    def input_read(self, done: int, total: int) -> None:
        self.reads.append((done, total))


def test_the_furthest_byte_read_is_reported_once_per_advance() -> None:
    """observe.rs:138-156: an advance reports (end, size) once; a re-read at or
    before the furthest byte reports nothing; a failing read reports nothing."""
    recorded = Recorded()
    observer = Observer(recorded)
    source = observer.track(BytesSource(bytes([7]) * 200))
    assert source.read_at(0, 100) == bytes([7]) * 100
    assert len(source.read_at(0, 10)) == 10  # ends at 10: no event
    assert len(source.read_at(100, 1)) == 1  # ends at 101: an event
    assert len(source.read_at(150, 100)) == 50  # a short read ending at 200: an event
    with pytest.raises(MalformedError) as raised:
        source.read_at(201, 100)
    assert raised.value.reason == "read starts beyond source size"
    assert source.size() == 200
    assert not observer.is_cancelled()
    assert recorded.reads == [(100, 200), (101, 200), (200, 200)]


def test_the_format_is_reported_before_an_unrecognized_input_is_refused() -> None:
    """observe.rs:158-177: an unrecognized source is reported as None and then
    refused with the bare UnsupportedFormat error; an explicit format skips
    detection, so an empty source yields Detection(Teb, 0, 0) without a read."""
    recorded = Recorded()
    observer = Observer(recorded)
    limits = Limits()
    with pytest.raises(UnsupportedFormatError) as raised:
        observer.resolve(BytesSource(b"unknown"), None, limits)
    error = raised.value
    assert error.kind is ErrorKind.UNSUPPORTED_FORMAT
    assert (error.offset, error.context, error.reason) == (None, NoContext(), "")
    assert str(error) == "unsupported input format"

    explicit = observer.resolve(BytesSource(b""), InputFormat.TEB, limits)
    assert explicit == Detection(InputFormat.TEB, 0, 0)
    assert recorded.formats == [None, InputFormat.TEB]


def test_detection_reports_its_reads_through_a_tracked_source() -> None:
    """Derived from observe.rs:78 and observe.rs:105-114 (no Rust test pins these
    events): detection reads through the Tracked source, so each advancing read
    is reported: (5, size) for a byte-0 signature, then (1024, size) for the
    search, nothing for an empty source."""
    data = b"CAJ\0 and %PDF- later"
    recorded = Recorded()
    assert detect_source(Observer(recorded).track(Source(data)), Limits()) == Detection(
        InputFormat.CAJ, 0, 5
    )
    assert recorded.reads == [(5, len(data))]

    data = b"\n%PDF-1.7\n" + b" " * 4096
    recorded = Recorded()
    assert detect_source(Observer(recorded).track(Source(data)), Limits()) == Detection(
        InputFormat.PDF, 1, 1024
    )
    assert recorded.reads == [(5, len(data)), (1024, len(data))]

    recorded = Recorded()
    assert detect_source(Observer(recorded).track(Source(b"")), Limits()) is None
    assert recorded.reads == []

    recorded = Recorded()
    observer = Observer(recorded)
    assert detect_source(observer.track(Source(CAA)), Limits(io_chunk_bytes=3)) == Detection(
        InputFormat.CAA, 0, 64
    )
    assert recorded.reads == [(3, 64), (5, 64)] + [
        (min(offset + 3, 64), 64) for offset in range(5, 64, 3)
    ]


def test_a_progress_without_overrides_reports_nothing_and_never_cancels() -> None:
    """observe.rs:24-33: the defaults.  A bare cancellation signal such as
    NEVER_CANCEL is accepted as the progress, as NeverCancel implements
    Progress in Rust."""

    class Silent(Progress):
        pass

    silent = Silent()
    silent.format(InputFormat.PDF)
    silent.input_read(1, 2)
    assert not silent.is_cancelled()

    bare = Observer(NEVER_CANCEL)
    assert not bare.is_cancelled()
    with pytest.raises(UnsupportedFormatError):
        bare.resolve(BytesSource(b""), None, Limits())
    explicit = Observer(NEVER_CANCEL).resolve(BytesSource(b"anything"), InputFormat.HN, Limits())
    assert explicit == Detection(InputFormat.HN, 0, 0)
    assert Observer(silent).resolve(BytesSource(b"CAJ\0"), None, Limits()) == Detection(
        InputFormat.CAJ, 0, 4
    )


def test_a_progress_that_does_not_subclass_the_protocol_is_accepted() -> None:
    """observe.rs:10-30: every method of `Progress` has a default, so a Rust
    type implementing only `format` and `input_read` is a `Progress` that
    never cancels.  An object with those two methods is accepted the same way:
    its callbacks reach it and its missing `is_cancelled` never cancels.  One
    that also defines `is_cancelled` is asked."""

    class Duck:
        def __init__(self) -> None:
            self.formats: list[InputFormat | None] = []
            self.reads: list[tuple[int, int]] = []

        def format(self, format: InputFormat | None) -> None:
            self.formats.append(format)

        def input_read(self, done: int, total: int) -> None:
            self.reads.append((done, total))

    duck = Duck()
    observer = Observer(duck)
    assert not observer.is_cancelled()
    with pytest.raises(UnsupportedFormatError):
        observer.resolve(BytesSource(b""), None, Limits())
    assert duck.formats == [None]  # reported to the object itself
    assert observer.track(BytesSource(b"CAJ\0 x")).read_at(0, 5) == b"CAJ\0 "
    assert duck.reads == [(5, 6)]
    assert Observer(duck).resolve(BytesSource(b"CAJ\0"), None, Limits()) == Detection(
        InputFormat.CAJ, 0, 4
    )
    assert duck.formats == [None, InputFormat.CAJ]

    class Cancelable(Duck):
        def __init__(self) -> None:
            super().__init__()
            self.cancelled = True

        def is_cancelled(self) -> bool:
            return self.cancelled

    cancelable = Cancelable()
    assert Observer(cancelable).is_cancelled()
    cancelable.cancelled = False
    assert not Observer(cancelable).is_cancelled()


def test_the_source_is_asked_for_its_size_once_more_per_read() -> None:
    """operations.rs:141-143 and io.rs:255: detection takes the size that bounds
    its phases once, before the first read, and every read then checks its range
    against a fresh `source.size()`; the source is asked once per chunk after
    that first ask."""
    signature = Source(b"CAJ\0 x")
    assert detect(signature, Limits()) == Detection(InputFormat.CAJ, 0, 5)
    assert (signature.reads, signature.size_calls) == ([(0, 5)], 2)

    caa = Source(CAA)
    assert detect(caa, Limits(io_chunk_bytes=3)) == Detection(InputFormat.CAA, 0, 64)
    assert len(caa.reads) == 22  # five bytes in two chunks, then 59 in twenty
    assert caa.size_calls == 1 + len(caa.reads)


def test_a_tracked_read_saturates_its_end_at_the_u64_maximum() -> None:
    """observe.rs:107: offset.saturating_add(count); unreachable for real inputs."""

    class One:
        def size(self) -> int:
            return U64_MAX

        def read_at(self, offset: int, length: int) -> bytes:
            return b"x"

    recorded = Recorded()
    assert Observer(recorded).track(One()).read_at(U64_MAX, 1) == b"x"
    assert recorded.reads == [(U64_MAX, U64_MAX)]


def test_the_first_displaced_pdf_header_is_the_document_header() -> None:
    """operations.rs:102-112: windows(5).position(...) selects the first marker of
    the searched prefix, not the last."""
    assert detect_format(b"\n%PDF-1.4\n%PDF-1.7\n") is InputFormat.PDF
    detection = detect(BytesSource(b"\n%PDF-1.4\n%PDF-1.7\n"), Limits())
    assert (detection.format, detection.header_offset, detection.bytes_read) == (
        InputFormat.PDF,
        1,
        19,
    )
    assert detect(BytesSource(b"junk%PDF-1.7%PDF-1.4"), Limits()).header_offset == 4


def test_caa_digit_fields_accept_every_ascii_digit() -> None:
    """caa.rs:28: is_ascii_digit admits 9 like every other digit."""
    descriptor = CAA_TEXT.replace("A1=1\n", "A1=9\n").replace("D1=1\n", "D1=19\n")
    assert detect_format(descriptor.encode()) is InputFormat.CAA


def test_a_read_ending_at_the_furthest_byte_is_not_an_advance() -> None:
    """observe.rs:107: only an end beyond the furthest byte is reported, so a later
    read that ends at the same byte reports nothing."""

    class Recorded:
        def __init__(self) -> None:
            self.reads: list[tuple[int, int]] = []

        def format(self, format: InputFormat | None) -> None:
            return None

        def input_read(self, done: int, total: int) -> None:
            self.reads.append((done, total))

        def is_cancelled(self) -> bool:
            return False

    recorded = Recorded()
    tracked = Observer(recorded).track(BytesSource(bytes(200)))
    assert tracked.read_at(0, 100) == bytes(100)
    assert tracked.read_at(50, 50) == bytes(50)
    assert tracked.read_at(90, 10) == bytes(10)
    assert tracked.read_at(100, 100) == bytes(100)
    assert recorded.reads == [(100, 200), (200, 200)]
