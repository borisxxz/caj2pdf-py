"""The error model of the port: kinds, contexts, stages and located errors.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/error.rs` (MIT licence),
with the I/O conversions of error.rs:345-372 mapped onto `OSError`.

Every failure is one `Caj2pdfError` with the four public fields of the Rust
`Error`: `kind`, `offset` (absolute input byte or `None`), `context` (the
structure it was found in) and `reason` (a fixed description).  The concrete
subclasses let a caller catch one kind.  Builders return a located copy and
never modify the error they are called on, which mirrors the by-value Rust
builders.

`Hnc8Context` names the container variant by its display string (`"C8"`,
`"HN-A"`, `"HN-B"`) instead of importing the hnc8 package, because that
package imports this one (error.rs:3 uses `crate::hnc8::Variant`).
"""

from __future__ import annotations

import copy
import operator
from dataclasses import dataclass
from enum import Enum, auto
from typing import Any, ClassVar, Literal, Self

U64_MAX = 2**64 - 1
U32_MAX = 2**32 - 1
U16_MAX = 2**16 - 1

VariantName = Literal["C8", "HN-A", "HN-B"]
_VARIANTS: tuple[str, ...] = ("C8", "HN-A", "HN-B")


def _unsigned(name: str, value: int, maximum: int = U64_MAX) -> int:
    """Check an integer that a Rust u64, u32 or u16 would have held."""
    number = operator.index(value)
    if number < 0 or number > maximum:
        raise ValueError(f"{name} must be in 0..{maximum}, got {number}")
    return number


class ErrorKind(Enum):
    """What went wrong (error.rs:21-44); the value is the short name of test_support.rs."""

    UNSUPPORTED_FORMAT = "unsupported"
    MALFORMED = "malformed"
    ENCRYPTED = "encrypted"
    TRUNCATED = "truncated"
    LIMIT_EXCEEDED = "limit"
    IO = "io"
    CANCELLED = "cancelled"


class Hnc8Stage(Enum):
    """The HN/C8 conversion stage a failure arose in (error.rs:75-87).

    Rust's `Type3(Type3Stage)` variant carries its sub-stage; here a
    `Type3Stage` value stands in for it, and `TYPE3` is the marker for a
    type-3 stage whose sub-stage is not known.
    """

    PREFLIGHT = auto()
    CONTAINER = auto()
    TEXT = auto()
    HEADERS = auto()
    GEOMETRY = auto()
    DECODE = auto()
    PDF = auto()
    VISITOR = auto()
    TYPE3 = auto()


class Type3Stage(Enum):
    """The type-3 image decoding stage a failure arose in (error.rs:90-104)."""

    DIRECTORY = auto()
    PAGE_INFO = auto()
    TEXT_HEADER = auto()
    GENERIC_HEADER = auto()
    PROFILE = auto()
    FIRST_DICTIONARY = auto()
    SECOND_DICTIONARY = auto()
    TEXT_INSTANCES = auto()
    TEXT_COMPOSE = auto()
    GENERIC_REGION = auto()
    PAGE_COMPOSE = auto()
    CONTEXTS = auto()


Stage = Hnc8Stage | Type3Stage
"""A stage value: an `Hnc8Stage`, or a `Type3Stage` meaning `Type3(stage)`."""


@dataclass(frozen=True)
class Context:
    """The structure a failure was located in (error.rs:47-72).

    Equality is structural, as in Rust.  `name` is the text `write_name`
    writes and `location` the text `write_location` appends.
    """

    @property
    def name(self) -> str:
        raise NotImplementedError

    @property
    def location(self) -> str:
        raise NotImplementedError


@dataclass(frozen=True)
class NoContext(Context):
    """No structure: `Context::None`, the default (error.rs:49-50)."""

    @property
    def name(self) -> str:
        return ""

    @property
    def location(self) -> str:
        return ""


@dataclass(frozen=True)
class CajContext(Context):
    """A CAJ container field, or a one-based TOC or page-table record."""

    record: int | None = None

    def __post_init__(self) -> None:
        if self.record is not None:
            _unsigned("record", self.record, U32_MAX)

    @property
    def name(self) -> str:
        return "CAJ"

    @property
    def location(self) -> str:
        return "" if self.record is None else f", record {self.record}"


@dataclass(frozen=True)
class KdhContext(Context):
    """A KDH wrapper or its encoded PDF boundary."""

    @property
    def name(self) -> str:
        return "KDH"

    @property
    def location(self) -> str:
        return ""


@dataclass(frozen=True)
class PdfContext(Context):
    """An embedded or standalone PDF; `repair` marks a repair that would be ambiguous."""

    object: tuple[int, int] | None = None
    repair: bool = False

    def __post_init__(self) -> None:
        if self.object is not None:
            number, generation = self.object
            checked = (
                _unsigned("object number", number, U32_MAX),
                _unsigned("generation", generation, U16_MAX),
            )
            object.__setattr__(self, "object", checked)

    @property
    def name(self) -> str:
        return "PDF"

    @property
    def location(self) -> str:
        if self.object is None:
            return ""
        number, generation = self.object
        return f", object {number} {generation}"


@dataclass(frozen=True, kw_only=True)
class Hnc8Context(Context):
    """An HN/C8 container, page or image (error.rs:61-69).

    `variant` is the display string of the Rust `Variant` (`"C8"`, `"HN-A"`
    or `"HN-B"`); `page`, `image` and `segment` are one-based numbers.
    """

    variant: VariantName | None = None
    page: int | None = None
    image: int | None = None
    segment: int | None = None
    stage: Stage | None = None

    def __post_init__(self) -> None:
        if self.variant is not None and self.variant not in _VARIANTS:
            raise ValueError(f"variant must be one of {_VARIANTS}, got {self.variant!r}")
        for name in ("page", "image", "segment"):
            value = getattr(self, name)
            if value is not None:
                _unsigned(name, value, U32_MAX)
        if self.stage is not None and not isinstance(self.stage, (Hnc8Stage, Type3Stage)):
            raise TypeError("stage must be an Hnc8Stage or a Type3Stage")

    @property
    def name(self) -> str:
        if self.variant is None:
            return "HN/C8"
        return f"HN/C8 {self.variant}"

    @property
    def location(self) -> str:
        parts = []
        for name in ("page", "image", "segment"):
            value = getattr(self, name)
            if value is not None:
                parts.append(f", {name} {value}")
        return "".join(parts)


@dataclass(frozen=True)
class Jbig2Context(Context):
    """A JBIG2 segment, by its segment number."""

    segment: int | None = None

    def __post_init__(self) -> None:
        if self.segment is not None:
            _unsigned("segment", self.segment, U32_MAX)

    @property
    def name(self) -> str:
        return "JBIG2"

    @property
    def location(self) -> str:
        return "" if self.segment is None else f", segment {self.segment}"


NO_CONTEXT = NoContext()
HNC8 = Hnc8Context()
"""An HN/C8 structure not yet located in a page or stage (`Context::HNC8`, error.rs:212-220)."""


def hnc8_context(
    *,
    variant: VariantName | None = None,
    page: int | None = None,
    image: int | None = None,
    segment: int | None = None,
    stage: Stage | None = None,
) -> Hnc8Context:
    """Build an `Hnc8Context`; page, image and segment are one-based numbers."""
    return Hnc8Context(variant=variant, page=page, image=image, segment=segment, stage=stage)


__all__ = [
    "U16_MAX",
    "U32_MAX",
    "U64_MAX",
    "HNC8",
    "NO_CONTEXT",
    "Caj2pdfError",
    "CajContext",
    "CarriedOSError",
    "Context",
    "EncryptedError",
    "ErrorKind",
    "Hnc8Context",
    "Hnc8Stage",
    "IoFailureError",
    "Jbig2Context",
    "KdhContext",
    "LimitExceededError",
    "MalformedError",
    "NoContext",
    "OperationCancelledError",
    "PdfContext",
    "Stage",
    "TruncatedError",
    "Type3Stage",
    "UnsupportedFormatError",
    "VariantName",
    "cancelled",
    "from_kind",
    "from_os_error",
    "hnc8_context",
    "invalid",
    "limit",
    "malformed",
    "to_os_error",
    "truncated",
    "unsupported",
]


def _input(name: str, adjective: str, fallback: str, named: bool) -> str:
    if named:
        return f"{adjective} {name}"
    return f"{adjective} {fallback}"


def _event(name: str, event: str, named: bool) -> str:
    if named:
        return f"{event} in {name}"
    return event


class Caj2pdfError(Exception):
    """A failure visible to callers: kind, absolute offset, context and reason (error.rs:9-18).

    `kind` is fixed by the subclass.  The builder methods return a located
    copy of the error and leave the original untouched.
    """

    kind: ClassVar[ErrorKind]

    def __init__(
        self,
        offset: int | None = None,
        context: Context | None = None,
        reason: str = "",
    ) -> None:
        self.offset: int | None = None if offset is None else _unsigned("offset", offset)
        self.context: Context = NO_CONTEXT if context is None else context
        if not isinstance(self.context, Context):
            raise TypeError("context must be a Context")
        self.reason: str = reason
        Exception.__init__(self, str(self))

    def __reduce__(self) -> tuple[Any, tuple[Any, ...]]:
        """Copy and pickle the error with its fields and cause (`copy.copy` uses this)."""
        return (_rebuild_error, (type(self), dict(self.__dict__), self.args, self.__cause__))

    def _located(self, *, offset: int | None, context: Context, reason: str) -> Self:
        clone = copy.copy(self)
        clone.offset = offset
        clone.context = context
        clone.reason = reason
        clone.__cause__ = self.__cause__
        Exception.__init__(clone, str(clone))
        return clone

    def with_offset(self, offset: int) -> Self:
        """Set the absolute input offset, overwriting any previous one (`at`, error.rs:159-166)."""
        return self._located(
            offset=_unsigned("offset", offset), context=self.context, reason=self.reason
        )

    def with_reason(self, reason: str) -> Self:
        """Set the description, overwriting any previous one (`because`, error.rs:168-172)."""
        return self._located(offset=self.offset, context=self.context, reason=reason)

    def within(self, context: Context) -> Self:
        """Set the structure the failure is located in, overwriting any previous one.

        `within`, error.rs:174-178.
        """
        if not isinstance(context, Context):
            raise TypeError("context must be a Context")
        return self._located(offset=self.offset, context=context, reason=self.reason)

    def in_caj(self, record: int | None) -> Self:
        """Locate the failure in a CAJ record (error.rs:180-183)."""
        return self.within(CajContext(record))

    def in_pdf(
        self, number: int | None, generation: int | None = None, repair: bool = False
    ) -> Self:
        """Locate the failure in a PDF object, setting `repair` from the argument
        (error.rs:185-191).

        Rust's `in_pdf` always clears `repair`; the `repair` argument is the
        Python port's extension for a failure of a repair context.  `number` is the
        object number and `generation` its generation; a `None` number means
        no object is known.
        """
        if number is None:
            if generation is not None:
                raise ValueError("a generation needs an object number")
            object_ref = None
        else:
            object_ref = (
                _unsigned("object number", number, U32_MAX),
                _unsigned("generation", 0 if generation is None else generation, U16_MAX),
            )
        return self.within(PdfContext(object_ref, repair))

    def in_jbig2(self, segment: int | None) -> Self:
        """Locate the failure in a JBIG2 segment (error.rs:193-196)."""
        return self.within(Jbig2Context(segment))

    def or_at(self, offset: int, context: Context) -> Self:
        """Give an unlocated error this location; a located one keeps its own (error.rs:198-209).

        An error whose context is not `NoContext` is returned unchanged.  Otherwise
        the context is set and the offset only when the error has none.
        """
        if not isinstance(self.context, NoContext):
            return self
        return self._located(
            offset=self.offset if self.offset is not None else _unsigned("offset", offset),
            context=context,
            reason=self.reason,
        )

    def __str__(self) -> str:
        """The Rust `Display` text (error.rs:274-332)."""
        named = not isinstance(self.context, NoContext)
        name = self.context.name
        if self.kind is ErrorKind.MALFORMED and isinstance(self.context, PdfContext):
            if self.context.repair:
                head = "ambiguous repair PDF"
            else:
                head = _input(name, "malformed", "", named)
        elif self.kind is ErrorKind.UNSUPPORTED_FORMAT and isinstance(self.context, PdfContext):
            head = "unsupported feature PDF"
        elif self.kind is ErrorKind.MALFORMED and not named:
            head = "invalid input"
        elif self.kind is ErrorKind.MALFORMED:
            head = _input(name, "malformed", "", named)
        elif self.kind is ErrorKind.UNSUPPORTED_FORMAT:
            head = _input(name, "unsupported", "input format", named)
        elif self.kind is ErrorKind.ENCRYPTED:
            head = _input(name, "encrypted", "input", named)
        elif self.kind is ErrorKind.TRUNCATED:
            head = _input(name, "truncated", "input", named)
        elif self.kind is ErrorKind.LIMIT_EXCEEDED:
            resource = self.resource if isinstance(self, LimitExceededError) else ""
            head = f"{name} {resource} limit exceeded" if named else f"{resource} limit exceeded"
        elif self.kind is ErrorKind.IO:
            head = _event(name, "I/O error", named)
        else:
            head = _event(name, "operation cancelled", named)
        text = head
        if self.offset is not None:
            text += f" at byte {self.offset}"
        text += self.context.location
        if self.reason:
            text += f": {self.reason}"
        if isinstance(self, TruncatedError):
            text += f": expected {self.expected} bytes, available {self.available}"
        elif isinstance(self, LimitExceededError):
            text += f": maximum {self.limit}, attempted {self.attempted}"
        elif isinstance(self, IoFailureError):
            text += f": {self.error}"
        return text


def _rebuild_error(
    cls: type[Caj2pdfError],
    state: dict[str, Any],
    args: tuple[Any, ...],
    cause: BaseException | None,
) -> Caj2pdfError:
    """Rebuild an error from the parts `Caj2pdfError.__reduce__` returns."""
    error = cls.__new__(cls)
    error.args = args
    error.__dict__.update(state)
    error.__cause__ = cause
    return error


class UnsupportedFormatError(Caj2pdfError):
    """The input's format or a feature of it is not supported."""

    kind = ErrorKind.UNSUPPORTED_FORMAT

    def __init__(
        self,
        offset: int | None = None,
        reason: str = "",
        *,
        context: Context | None = None,
    ) -> None:
        super().__init__(offset, context, reason)


class MalformedError(Caj2pdfError):
    """A structure or field the format does not allow.

    Without a context it means an invalid caller-supplied range, count or
    option (`Error::invalid`).
    """

    kind = ErrorKind.MALFORMED

    def __init__(
        self,
        offset: int | None = None,
        reason: str = "",
        *,
        context: Context | None = None,
    ) -> None:
        super().__init__(offset, context, reason)


class EncryptedError(Caj2pdfError):
    """The input is encrypted."""

    kind = ErrorKind.ENCRYPTED

    def __init__(
        self,
        offset: int | None = None,
        reason: str = "",
        *,
        context: Context | None = None,
    ) -> None:
        super().__init__(offset, context, reason)


class OperationCancelledError(Caj2pdfError):
    """The caller cancelled the operation."""

    kind = ErrorKind.CANCELLED

    def __init__(self, offset: int | None = None, *, context: Context | None = None) -> None:
        super().__init__(offset, context)


class IoFailureError(Caj2pdfError):
    """A source or sink failed; `error` is the underlying `OSError`.

    `__cause__` is that `OSError`, which is the Python form of the Rust
    `source()`: only this kind has one.
    """

    kind = ErrorKind.IO

    def __init__(
        self,
        error: OSError,
        offset: int | None = None,
        reason: str = "",
        *,
        context: Context | None = None,
    ) -> None:
        if not isinstance(error, OSError):
            raise TypeError("error must be an OSError")
        self.error: OSError = error
        super().__init__(offset, context, reason)
        self.__cause__ = error


class TruncatedError(Caj2pdfError):
    """The source ended before a required range was complete."""

    kind = ErrorKind.TRUNCATED

    def __init__(
        self,
        offset: int,
        expected: int,
        available: int,
        *,
        context: Context | None = None,
        reason: str = "",
    ) -> None:
        self.expected: int = _unsigned("expected", expected)
        self.available: int = _unsigned("available", available)
        super().__init__(offset, context, reason)


class LimitExceededError(Caj2pdfError):
    """A configured resource bound would be exceeded."""

    kind = ErrorKind.LIMIT_EXCEEDED

    def __init__(
        self,
        resource: str,
        limit: int,
        attempted: int,
        offset: int | None = None,
        *,
        context: Context | None = None,
        reason: str = "",
    ) -> None:
        self.resource: str = resource
        self.limit: int = _unsigned("limit", limit)
        self.attempted: int = _unsigned("attempted", attempted)
        super().__init__(offset, context, reason)


def invalid(reason: str) -> MalformedError:
    """An invalid caller-supplied range, count or option (error.rs:120-123)."""
    return MalformedError(None, reason)


def malformed(offset: int, reason: str) -> MalformedError:
    """A structure or field at `offset` the format does not allow (error.rs:125-128)."""
    return MalformedError(offset, reason)


def unsupported(offset: int, reason: str) -> UnsupportedFormatError:
    """A structure or field at `offset` outside the supported profile (error.rs:130-135)."""
    return UnsupportedFormatError(offset, reason)


def cancelled() -> OperationCancelledError:
    """The caller cancelled the operation (error.rs:137-139)."""
    return OperationCancelledError()


def truncated(offset: int, expected: int, available: int) -> TruncatedError:
    """The source ended at `offset` with `available` of `expected` bytes (error.rs:141-148)."""
    return TruncatedError(offset, expected, available)


def limit(resource: str, limit: int, attempted: int) -> LimitExceededError:
    """A configured resource bound would be exceeded; unlocated (error.rs:150-157)."""
    return LimitExceededError(resource, limit, attempted)


def from_kind(kind: ErrorKind) -> Caj2pdfError:
    """`Error::from(kind)` for the kinds without a payload (error.rs:108-117)."""
    if kind is ErrorKind.UNSUPPORTED_FORMAT:
        return UnsupportedFormatError()
    if kind is ErrorKind.MALFORMED:
        return MalformedError()
    if kind is ErrorKind.ENCRYPTED:
        return EncryptedError()
    if kind is ErrorKind.CANCELLED:
        return OperationCancelledError()
    raise ValueError(f"{kind} carries a payload; use its subclass constructor")


class CarriedOSError(OSError):
    """An `OSError` that carries a core error through a stream adapter.

    This is the Python form of `From<Error> for io::Error` (error.rs:354-372):
    the message is the core error's text, the errno is the inner I/O error's
    when the kind is `IO` and `None` otherwise, and `caj2pdf_error` is the
    core error itself.
    """

    def __init__(self, error: Caj2pdfError) -> None:
        self.caj2pdf_error: Caj2pdfError = error
        if isinstance(error, IoFailureError) and error.error.errno is not None:
            super().__init__(error.error.errno, str(error))
        else:
            super().__init__(str(error))

    def __str__(self) -> str:
        return str(self.caj2pdf_error)


def to_os_error(error: Caj2pdfError) -> OSError:
    """Carry `error` through a stream adapter as an `OSError` (`From<Error> for io::Error`).

    An unlocated, context-less, reason-less I/O failure passes on its own
    `OSError`; every other error is wrapped in a `CarriedOSError`.
    """
    if (
        isinstance(error, IoFailureError)
        and error.offset is None
        and isinstance(error.context, NoContext)
        and error.reason == ""
    ):
        return error.error
    return CarriedOSError(error)


def from_os_error(error: OSError) -> Caj2pdfError:
    """Convert an `OSError` raised by a source or sink.

    `From<io::Error> for Error`, error.rs:345-352.

    An `OSError` that carries a core error (see `to_os_error`) yields that
    error unchanged; any other becomes an unlocated `IoFailureError`.
    """
    carried = getattr(error, "caj2pdf_error", None)
    if isinstance(carried, Caj2pdfError):
        return carried
    return IoFailureError(error)
