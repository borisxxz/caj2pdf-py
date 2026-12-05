"""The error model: ports of caj2pdf-rust error/tests.rs and the Display cases of error.rs."""

from __future__ import annotations

import copy
import errno
import pickle

import pytest

from caj2pdf_py.core.error import (
    HNC8,
    NO_CONTEXT,
    U16_MAX,
    U32_MAX,
    U64_MAX,
    Caj2pdfError,
    CajContext,
    CarriedOSError,
    Context,
    EncryptedError,
    ErrorKind,
    Hnc8Context,
    Hnc8Stage,
    IoFailureError,
    Jbig2Context,
    KdhContext,
    LimitExceededError,
    MalformedError,
    NoContext,
    OperationCancelledError,
    PdfContext,
    TruncatedError,
    Type3Stage,
    UnsupportedFormatError,
    cancelled,
    from_kind,
    from_os_error,
    hnc8_context,
    invalid,
    limit,
    malformed,
    to_os_error,
    truncated,
    unsupported,
)


def test_display_names_the_kind_context_offset_location_and_reason():
    """error/tests.rs:7-64."""
    cases = [
        (malformed(7, "bad table").in_caj(3), "malformed CAJ at byte 7, record 3: bad table"),
        (
            malformed(9, "bad xref").in_pdf(4, 0),
            "malformed PDF at byte 9, object 4 0: bad xref",
        ),
        (
            malformed(9, "two candidates").within(PdfContext(None, True)),
            "ambiguous repair PDF at byte 9: two candidates",
        ),
        (
            truncated(0, 4, 2)
            .with_reason("signature")
            .within(Hnc8Context(variant="HN-A", page=2, image=1, stage=Hnc8Stage.DECODE)),
            "truncated HN/C8 HN-A at byte 0, page 2, image 1: signature: "
            "expected 4 bytes, available 2",
        ),
        (
            limit("pages", 1, 2).with_offset(5).in_caj(None),
            "CAJ pages limit exceeded at byte 5: maximum 1, attempted 2",
        ),
        (limit("pages", 1, 2), "pages limit exceeded: maximum 1, attempted 2"),
        (invalid("empty range"), "invalid input: empty range"),
        (truncated(0, 254, 3), "truncated input at byte 0: expected 254 bytes, available 3"),
        (from_kind(ErrorKind.UNSUPPORTED_FORMAT), "unsupported input format"),
        (from_kind(ErrorKind.CANCELLED), "operation cancelled"),
        (
            from_kind(ErrorKind.CANCELLED).in_jbig2(4),
            "operation cancelled in JBIG2, segment 4",
        ),
        # Derived from error.rs:298-300, 304, 310, 313-328.
        (
            unsupported(12, "x").in_pdf(3, 1),
            "unsupported feature PDF at byte 12, object 3 1: x",
        ),
        (
            from_kind(ErrorKind.ENCRYPTED).in_pdf(None).with_reason("owner password"),
            "encrypted PDF: owner password",
        ),
        (malformed(4, "x").within(KdhContext()), "malformed KDH at byte 4: x"),
        (
            invalid("x").within(Hnc8Context(segment=7)),
            "malformed HN/C8, segment 7: x",  # a context makes it a named malformed input
        ),
        (
            malformed(5, "x").within(Hnc8Context(segment=7)),
            "malformed HN/C8 at byte 5, segment 7: x",
        ),
        (
            from_os_error(OSError("disk failed")),
            "I/O error: disk failed",
        ),
        (
            from_os_error(OSError("disk failed")).with_offset(3),
            "I/O error at byte 3: disk failed",
        ),
        (
            limit("pages", 1, 2).with_reason("too many").with_offset(5).in_caj(None),
            "CAJ pages limit exceeded at byte 5: too many: maximum 1, attempted 2",
        ),
        (
            cancelled().with_offset(9).within(hnc8_context(variant="HN-B", page=1)),
            "operation cancelled in HN/C8 HN-B at byte 9, page 1",
        ),
        (
            from_os_error(OSError("write")).within(Hnc8Context(stage=Hnc8Stage.PDF)),
            "I/O error in HN/C8: write",
        ),
    ]
    for error, expected in cases:
        assert str(error) == expected, repr(error)


def test_only_unlocated_errors_take_a_location():
    """error/tests.rs:66-82."""
    error = limit("resource", 1, 2).or_at(7, CajContext(3))
    assert error.offset == 7
    assert error.context == CajContext(3)
    located = malformed(9, "x").in_pdf(None).or_at(7, CajContext(None))
    assert located.offset == 9
    assert located.context == PdfContext(None, False)
    # An offset without a context is kept too.
    assert malformed(9, "x").or_at(7, KdhContext()).offset == 9
    assert invalid("x").or_at(7, KdhContext()).offset == 7


def test_io_errors_round_trip_through_io_write_adapters():
    """error/tests.rs:84-95."""
    carried = to_os_error(cancelled())
    assert isinstance(carried, CarriedOSError)
    assert from_os_error(carried).kind is ErrorKind.CANCELLED
    assert str(carried) == "operation cancelled"
    error = from_os_error(OSError(errno.EPIPE, "x"))
    assert error.__cause__ is not None
    assert to_os_error(error).errno == errno.EPIPE
    located = error.with_offset(3)
    carried = to_os_error(located)
    assert carried.errno == errno.EPIPE
    assert from_os_error(carried).offset == 3
    # A bare I/O failure passes on its own OSError; a located one is carried.
    bare = from_os_error(OSError(errno.EPIPE, "x"))
    assert to_os_error(bare) is bare.error
    assert to_os_error(cancelled()).errno is None


def test_only_io_errors_have_a_cause():
    assert from_os_error(OSError("x")).__cause__ is not None
    assert cancelled().__cause__ is None
    assert malformed(1, "x").__cause__ is None
    assert from_os_error(OSError("x")).with_offset(1).__cause__ is not None


def test_constructors_set_kind_offset_context_and_reason():
    """The constructor table of error.rs:119-157 and From<ErrorKind> (error.rs:108-117)."""
    table = [
        (invalid("r"), ErrorKind.MALFORMED, None, NoContext(), "r"),
        (malformed(3, "r"), ErrorKind.MALFORMED, 3, NoContext(), "r"),
        (unsupported(3, "r"), ErrorKind.UNSUPPORTED_FORMAT, 3, NoContext(), "r"),
        (cancelled(), ErrorKind.CANCELLED, None, NoContext(), ""),
        (truncated(3, 4, 2), ErrorKind.TRUNCATED, 3, NoContext(), ""),
        (limit("res", 1, 2), ErrorKind.LIMIT_EXCEEDED, None, NoContext(), ""),
        (
            from_kind(ErrorKind.UNSUPPORTED_FORMAT),
            ErrorKind.UNSUPPORTED_FORMAT,
            None,
            NoContext(),
            "",
        ),
        (from_kind(ErrorKind.ENCRYPTED), ErrorKind.ENCRYPTED, None, NoContext(), ""),
    ]
    for error, kind, offset, context, reason in table:
        assert error.kind is kind
        assert error.offset == offset
        assert error.context == context
        assert error.reason == reason
    assert isinstance(invalid("r"), MalformedError)
    assert isinstance(unsupported(3, "r"), UnsupportedFormatError)
    assert isinstance(cancelled(), OperationCancelledError)
    assert isinstance(truncated(3, 4, 2), TruncatedError)
    assert isinstance(limit("res", 1, 2), LimitExceededError)
    assert isinstance(from_os_error(OSError("x")), IoFailureError)
    # Every concrete error is a Caj2pdfError and an Exception.
    for error, _, _, _, _ in table:
        assert isinstance(error, Caj2pdfError)
        assert isinstance(error, Exception)
    with pytest.raises(ValueError, match="payload"):
        from_kind(ErrorKind.TRUNCATED)
    with pytest.raises(ValueError, match="payload"):
        from_kind(ErrorKind.IO)


def test_payload_attributes():
    error = truncated(5, 49, 4).with_reason("DIB and coded bytes")
    assert (error.expected, error.available) == (49, 4)
    error = limit("image pixels", 12_000_000, 12_004_000)
    assert (error.resource, error.limit, error.attempted) == (
        "image pixels",
        12_000_000,
        12_004_000,
    )
    os_error = OSError("disk failed")
    assert from_os_error(os_error).error is os_error


def test_builders_overwrite_and_leave_the_original_untouched():
    base = malformed(1, "first").in_caj(None)
    moved = base.with_offset(2).with_reason("second").within(KdhContext())
    assert (moved.offset, moved.reason, moved.context) == (2, "second", KdhContext())
    assert (base.offset, base.reason, base.context) == (1, "first", CajContext(None))
    # `at`, `because` and `within` are unconditional.
    assert base.with_offset(9).offset == 9
    assert base.with_reason("").reason == ""
    assert base.within(NoContext()).context == NoContext()
    # `in_pdf` sets `repair` from its argument; Rust's always clears it.
    repaired = malformed(1, "x").within(PdfContext((4, 0), True))
    assert repaired.in_pdf(4, 0).context == PdfContext((4, 0), False)
    assert repaired.in_pdf(4, 0, repair=True).context == PdfContext((4, 0), True)
    assert malformed(1, "x").in_pdf(None).context == PdfContext(None, False)
    assert repaired.in_jbig2(7).context == Jbig2Context(7)
    assert repaired.in_caj(2).context == CajContext(2)
    # The cause of an I/O error survives the builders.
    located = from_os_error(OSError("x")).with_offset(1).in_caj(None)
    assert located.__cause__ is not None


def test_copies_keep_every_field():
    error = truncated(5, 49, 4).with_reason("r").within(Hnc8Context(page=2))
    clone = copy.copy(error)
    assert (clone.offset, clone.expected, clone.available, clone.reason) == (5, 49, 4, "r")
    assert clone.context == Hnc8Context(page=2)
    restored = pickle.loads(pickle.dumps(error))
    assert (restored.offset, restored.expected, restored.available) == (5, 49, 4)
    assert restored.context == Hnc8Context(page=2)
    io_error = from_os_error(OSError(errno.EIO, "x")).with_offset(2)
    restored = pickle.loads(pickle.dumps(io_error))
    assert restored.__cause__ is not None
    assert restored.error.errno == errno.EIO


def test_contexts_name_and_locate_the_failure():
    assert NoContext().name == "" and NoContext().location == ""
    assert KdhContext().name == "KDH" and KdhContext().location == ""
    assert CajContext().name == "CAJ" and CajContext().location == ""
    assert CajContext(3).location == ", record 3"
    assert PdfContext().name == "PDF" and PdfContext().location == ""
    assert PdfContext((4, 1)).location == ", object 4 1"
    assert Hnc8Context().name == "HN/C8" and Hnc8Context().location == ""
    assert hnc8_context(variant="C8").name == "HN/C8 C8"
    assert hnc8_context(variant="HN-A", page=2, image=1, segment=7).location == (
        ", page 2, image 1, segment 7"
    )
    assert hnc8_context(variant="HN-B", page=2).location == ", page 2"
    assert Jbig2Context().name == "JBIG2" and Jbig2Context(4).location == ", segment 4"
    assert Jbig2Context().location == ""


def test_context_equality_is_structural():
    assert HNC8 == Hnc8Context()
    assert HNC8 == hnc8_context()
    assert HNC8 != Hnc8Context(stage=Hnc8Stage.PDF)
    assert Hnc8Context(page=2) == Hnc8Context(page=2)
    assert Hnc8Context(page=2) != Hnc8Context(image=2)
    assert PdfContext(None, False) != NoContext()
    assert CajContext(None) == CajContext(None)
    assert NO_CONTEXT == NoContext()
    assert isinstance(HNC8, Context)


def test_contexts_refuse_values_rust_cannot_hold():
    with pytest.raises(ValueError, match="record"):
        CajContext(U32_MAX + 1)
    with pytest.raises(ValueError, match="generation"):
        PdfContext((1, U16_MAX + 1))
    with pytest.raises(ValueError, match="object number"):
        PdfContext((U32_MAX + 1, 0))
    with pytest.raises(ValueError, match="variant"):
        Hnc8Context(variant="HN-C")
    with pytest.raises(ValueError, match="page"):
        Hnc8Context(page=-1)
    with pytest.raises(ValueError, match="segment"):
        Jbig2Context(U32_MAX + 1)
    with pytest.raises(TypeError, match="stage"):
        Hnc8Context(stage="Decode")
    with pytest.raises(ValueError, match="generation"):
        malformed(1, "x").in_pdf(None, 1)


def test_error_fields_refuse_values_rust_cannot_hold():
    with pytest.raises(ValueError, match="offset"):
        malformed(U64_MAX + 1, "x")
    with pytest.raises(ValueError, match="offset"):
        cancelled().with_offset(-1)
    with pytest.raises(ValueError, match="expected"):
        truncated(0, -1, 0)
    with pytest.raises(ValueError, match="limit"):
        limit("r", U64_MAX + 1, 0)
    with pytest.raises(TypeError, match="OSError"):
        IoFailureError(ValueError("x"))  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="Context"):
        invalid("x").within("CAJ")  # type: ignore[arg-type]


def test_stage_enums_follow_the_rust_declaration_order():
    assert [stage.name for stage in Hnc8Stage] == [
        "PREFLIGHT",
        "CONTAINER",
        "TEXT",
        "HEADERS",
        "GEOMETRY",
        "DECODE",
        "PDF",
        "VISITOR",
        "TYPE3",
    ]
    assert [stage.name for stage in Type3Stage] == [
        "DIRECTORY",
        "PAGE_INFO",
        "TEXT_HEADER",
        "GENERIC_HEADER",
        "PROFILE",
        "FIRST_DICTIONARY",
        "SECOND_DICTIONARY",
        "TEXT_INSTANCES",
        "TEXT_COMPOSE",
        "GENERIC_REGION",
        "PAGE_COMPOSE",
        "CONTEXTS",
    ]
    # A Type3Stage value stands for Rust's `Hnc8Stage::Type3(stage)`.
    context = Hnc8Context(stage=Type3Stage.PROFILE)
    assert context.stage is Type3Stage.PROFILE
    assert context.location == ""  # the stage is never written


def test_error_kind_names():
    assert [kind.name for kind in ErrorKind] == [
        "UNSUPPORTED_FORMAT",
        "MALFORMED",
        "ENCRYPTED",
        "TRUNCATED",
        "LIMIT_EXCEEDED",
        "IO",
        "CANCELLED",
    ]
    assert EncryptedError().kind is ErrorKind.ENCRYPTED
    assert UnsupportedFormatError().kind is ErrorKind.UNSUPPORTED_FORMAT


def test_error_fields_admit_the_rust_maximum_and_refuse_one_more() -> None:
    """error.rs:12-25, 47-52: an offset is a u64 and a CAJ record a u32, so the
    maximum of the type is accepted and one more is refused."""
    assert malformed(U64_MAX, "at the end").offset == U64_MAX
    assert CajContext(U32_MAX).record == U32_MAX
    assert truncated(U64_MAX, U64_MAX, U64_MAX).available == U64_MAX
    for build in (
        lambda: MalformedError(U64_MAX + 1, "too far"),
        lambda: CajContext(U32_MAX + 1),
        lambda: TruncatedError(0, U64_MAX + 1, 0),
    ):
        with pytest.raises(ValueError):
            build()


def test_from_kind_builds_the_error_of_the_kind_it_was_given() -> None:
    """error.rs:108-117: Error::from(kind) keeps the kind; only the kinds without a
    payload can be built this way."""
    for kind, cls in (
        (ErrorKind.UNSUPPORTED_FORMAT, UnsupportedFormatError),
        (ErrorKind.MALFORMED, MalformedError),
        (ErrorKind.ENCRYPTED, EncryptedError),
        (ErrorKind.CANCELLED, OperationCancelledError),
    ):
        error = from_kind(kind)
        assert type(error) is cls
        assert (error.kind, error.offset, error.context, error.reason) == (
            kind,
            None,
            NO_CONTEXT,
            "",
        )
    for payload_kind in (ErrorKind.TRUNCATED, ErrorKind.LIMIT_EXCEEDED, ErrorKind.IO):
        with pytest.raises(ValueError):
            from_kind(payload_kind)


def test_a_pdf_generation_is_a_u16() -> None:
    """error.rs:47-52: Context::Pdf holds a (u32, u16) object reference."""
    assert PdfContext(object=(U32_MAX, U16_MAX)).object == (U32_MAX, U16_MAX)
    located = malformed(0, "x").in_pdf(U32_MAX, U16_MAX)
    assert located.context == PdfContext((U32_MAX, U16_MAX))
    for generation in (U16_MAX + 1, -1):
        with pytest.raises(ValueError):
            PdfContext(object=(1, generation))
        with pytest.raises(ValueError):
            malformed(0, "x").in_pdf(1, generation)


def test_located_copies_of_an_io_failure_keep_their_cause() -> None:
    """error.rs:315-325: source() is the inner I/O error of the Io kind, whatever
    the builders did to the error afterwards."""
    cause = OSError(errno.EIO, "drive")
    error = IoFailureError(cause)
    for located in (error.with_offset(12), error.within(CajContext(3)), error.in_caj(None)):
        assert located is not error
        assert located.__cause__ is cause
        assert str(located).endswith(": [Errno 5] drive")
