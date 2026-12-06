"""Bounded bytewise OR composition of full-page JBIG2 text and generic regions.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/jbig2/page_compose.rs`
(MIT licence).
"""

from __future__ import annotations

from dataclasses import dataclass

from ..error import Caj2pdfError, Jbig2Context, cancelled, from_os_error, invalid, limit
from ..iosrc import NEVER_CANCEL, ByteSink, Cancellation, write_all
from ..limits import Limits
from .generic import GenericRegionHeader, GenericRegionInfo, GenericReport
from .page_info import PageInfo
from .page_profile import PageProfile
from .text import TextHeaderAnomaly
from .text_composer import TextComposeReport, TextComposeStage, padding_mask

_INCOMPLETE = "page rows are incomplete"
_NOT_ARMED = "page output is not armed or already flushed"


@dataclass
class PageComposeProgress:
    """Output and semantic progress of `PageOrSink` (`page_compose.rs:23-29`)."""

    generic_bytes_accepted: int = 0
    output_bytes_written: int = 0
    rows_written: int = 0
    max_request_bytes: int = 0
    producer_flushed: bool = False


@dataclass(frozen=True)
class PageComposeReport:
    """Validated, fully emitted packed page (`page_compose.rs:33-40`)."""

    page: PageInfo
    text_flags_raw: int
    text_header_anomaly: TextHeaderAnomaly | None
    text_segment: int
    generic_segment: int
    progress: PageComposeProgress


def _at(offset: int, error: Caj2pdfError) -> Caj2pdfError:
    return error.or_at(offset, Jbig2Context(segment=None))


class PageOrSink:
    """Sequential `ByteSink` ORing streamed generic rows with a text bitmap."""

    def __init__(
        self,
        profile: PageProfile,
        text: TextComposeReport,
        bitmap: bytes | bytearray | memoryview,
        output: ByteSink,
        limits: Limits | None = None,
        cancellation: Cancellation = NEVER_CANCEL,
    ) -> None:
        resolved = Limits() if limits is None else limits
        if cancellation.is_cancelled():
            raise _at(0, cancelled())
        page = profile.page()
        stride = page.row_stride
        packed = page.packed_bytes
        if (
            text.width != page.width
            or text.height != page.height
            or text.row_stride != stride
            or text.packed_bytes != packed
            or text.header != profile.text_header()
            or text.text_flags_raw != profile.text_flags_raw()
            or text.header_anomaly != profile.text_header_anomaly()
        ):
            raise _at(0, invalid("text report differs from page profile"))
        if text.progress.stage is not TextComposeStage.COMPLETE:
            raise _at(0, invalid(_INCOMPLETE))
        if packed > resolved.max_output_bytes:
            raise _at(0, limit("page output bytes", resolved.max_output_bytes, packed))
        if len(bitmap) != packed:
            raise _at(0, invalid("text bitmap size differs"))

        self._profile = profile
        self._text = text
        self._bitmap = memoryview(bitmap).cast("B")
        self._output = output
        self._cancellation = cancellation
        self._chunk_limit = min(stride, max(1, resolved.io_chunk_bytes))
        self._row_mask = padding_mask(page.width)
        self._pad_forbidden = (~self._row_mask) & 0xFF
        self._progress = PageComposeProgress()
        self._failure: Caj2pdfError | None = None
        self._armed = False

    def progress(self) -> PageComposeProgress:
        return self._progress

    def take_failure(self) -> Caj2pdfError | None:
        failure = self._failure
        self._failure = None
        return failure

    def _fail(self, offset: int, error: Caj2pdfError) -> Caj2pdfError:
        if self._failure is None:
            self._failure = _at(offset, error)
        return invalid("JBIG2 page OR failed; inspect PageOrSink::take_failure")

    def _check_cancelled(self, offset: int) -> None:
        if self._cancellation.is_cancelled():
            raise self._fail(offset, cancelled())

    def arm_checked_header(self, header: GenericRegionHeader) -> None:
        """Arm the sink after `GenericRegionDecoder` rechecks segment 4 (`page_compose.rs:333`)."""
        if self._armed:
            raise self._fail(0, invalid("page output is already armed"))
        expected = self._profile.generic_header()
        if header.data != expected.data or header.mq_span != expected.mq_span:
            raise self._fail(0, invalid("generic checked header span differs from page preflight"))
        if header.info != expected.info or header.pixels != expected.pixels:
            raise self._fail(
                0, invalid("generic checked header geometry differs from page preflight")
            )
        if (
            header.segment != expected.segment
            or header.page_association != expected.page_association
            or header.reference_count != expected.reference_count
        ):
            raise self._fail(
                0, invalid("generic checked header segment metadata differs from page preflight")
            )
        self._armed = True

    def write(self, data: bytes | bytearray | memoryview, /) -> int:
        if not self._armed or self._progress.producer_flushed:
            raise self._fail(self._progress.generic_bytes_accepted, invalid(_NOT_ARMED))
        view = memoryview(data).cast("B")
        if len(view) == 0:
            return 0
        page = self._profile.page()
        offset = self._progress.generic_bytes_accepted
        self._check_cancelled(offset)
        if offset >= page.packed_bytes:
            raise self._fail(offset, invalid("extra generic bytes"))

        stride = page.row_stride
        column = offset % stride
        count = min(len(view), stride - column, self._chunk_limit)
        if count > self._progress.max_request_bytes:
            self._progress.max_request_bytes = count

        g_slice = view[:count]
        t_slice = self._bitmap[offset : offset + count]
        if column + count == stride and self._pad_forbidden != 0:
            if ((g_slice[-1] | t_slice[-1]) & self._pad_forbidden) != 0:
                raise self._fail(offset + count - 1, invalid("nonzero row padding"))

        combined_int = int.from_bytes(g_slice, "big") | int.from_bytes(t_slice, "big")
        combined = combined_int.to_bytes(count, "big")
        self._progress.generic_bytes_accepted += count
        self._check_cancelled(offset)
        try:
            write_all(self._output, combined)
        except OSError as exc:
            raise self._fail(offset, from_os_error(exc)) from None
        except Caj2pdfError as error:
            raise self._fail(offset, error) from None

        self._progress.output_bytes_written += count
        if column + count == stride:
            self._progress.rows_written += 1
        return count

    def flush(self) -> None:
        if not self._armed:
            raise self._fail(self._progress.generic_bytes_accepted, invalid(_NOT_ARMED))
        page = self._profile.page()
        if (
            self._progress.generic_bytes_accepted != page.packed_bytes
            or self._progress.output_bytes_written != page.packed_bytes
            or self._progress.rows_written != page.height
        ):
            raise self._fail(self._progress.generic_bytes_accepted, invalid(_INCOMPLETE))
        self._check_cancelled(self._progress.generic_bytes_accepted)
        self._progress.producer_flushed = True

    def _validate_generic_info(self, info: GenericRegionInfo) -> None:
        page = self._profile.page()
        if (
            info.width != page.width
            or info.height != page.height
            or info.x != 0
            or info.y != 0
            or info.row_stride != page.row_stride
            or info.combination_operator != 0
        ):
            raise _at(0, invalid("generic region differs from preflighted page"))

    def finish(self, generic: GenericReport) -> PageComposeReport:
        """Verify the complete `GenericReport` and flush the final output sink."""
        failure = self.take_failure()
        if failure is not None:
            raise failure
        self._validate_generic_info(generic.progress.info)
        expected_generic = self._profile.generic_header()
        if generic.data != expected_generic.data or generic.mq_span != expected_generic.mq_span:
            raise _at(0, invalid("generic report span differs from preflighted segment"))
        page = self._profile.page()
        pixels = page.width * page.height
        if (
            not self._armed
            or not self._progress.producer_flushed
            or self._progress.generic_bytes_accepted != page.packed_bytes
            or self._progress.output_bytes_written != page.packed_bytes
            or self._progress.rows_written != page.height
            or generic.progress.rows_written != page.height
            or generic.progress.pixels_decoded != pixels
            or generic.progress.output_bytes_written != page.packed_bytes
            or generic.progress.mq.symbols_decoded != pixels
        ):
            raise _at(self._progress.output_bytes_written, invalid(_INCOMPLETE))
        if self._cancellation.is_cancelled():
            raise _at(self._progress.output_bytes_written, cancelled())
        out_flush = getattr(self._output, "flush", None)
        if out_flush is not None:
            try:
                out_flush()
            except OSError as exc:
                raise _at(self._progress.output_bytes_written, from_os_error(exc)) from None
            except Caj2pdfError as error:
                raise _at(self._progress.output_bytes_written, error) from None
        if self._cancellation.is_cancelled():
            raise _at(self._progress.output_bytes_written, cancelled())
        return PageComposeReport(
            page=page,
            text_flags_raw=self._text.text_flags_raw,
            text_header_anomaly=self._text.header_anomaly,
            text_segment=self._profile.text_segment(),
            generic_segment=self._profile.generic_segment(),
            progress=PageComposeProgress(
                generic_bytes_accepted=self._progress.generic_bytes_accepted,
                output_bytes_written=self._progress.output_bytes_written,
                rows_written=self._progress.rows_written,
                max_request_bytes=self._progress.max_request_bytes,
                producer_flushed=self._progress.producer_flushed,
            ),
        )
