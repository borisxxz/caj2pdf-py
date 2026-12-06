"""Unit tests for KDH wrapper validation, cyclic XOR decoding, and `convert_kdh`."""

from __future__ import annotations

import io

import pytest

from caj2pdf_py.core.error import (
    KdhContext,
    LimitExceededError,
    MalformedError,
    OperationCancelledError,
    PdfContext,
    TruncatedError,
)
from caj2pdf_py.core.iosrc import NEVER_CANCEL, BytesSource, CancelAfter
from caj2pdf_py.core.kdh import (
    HEADER_SIGNATURE,
    PDF_START,
    KdhPdfSource,
    _startxref_before_eof,
    convert_kdh,
    xor_bytes,
)
from caj2pdf_py.core.limits import Limits


def _minimal_pdf() -> bytes:
    buf = bytearray(b"%PDF-1.4\n")
    objs = [
        (1, b"<< /Type /Catalog /Pages 2 0 R >>"),
        (2, b"<< /Type /Pages /Count 1 /Kids [3 0 R] /MediaBox [0 0 100 100] >>"),
        (3, b"<< /Type /Page /Parent 2 0 R >>"),
    ]
    offs: dict[int, int] = {}
    for num, body in objs:
        offs[num] = len(buf)
        buf.extend(f"{num} 0 obj\n".encode("ascii") + body + b"\nendobj\n")
    xref_at = len(buf)
    buf.extend(b"xref\n0 4\n0000000000 65535 f \n")
    for num in (1, 2, 3):
        buf.extend(f"{offs[num]:010d} 00000 n \n".encode("ascii"))
    buf.extend(f"trailer\n<< /Size 4 /Root 1 0 R >>\nstartxref\n{xref_at}\n%%EOF\n".encode("ascii"))
    return bytes(buf)


def _wrap_kdh(
    payload: bytes,
    *,
    version: bytes = b"\x00\x00\x02\x00",
    signature: bytes = HEADER_SIGNATURE,
    trailing: bytes = b"",
) -> bytes:
    header = bytearray(PDF_START)
    header[: len(signature)] = signature
    header[0x28:0x2C] = version
    return bytes(header) + xor_bytes(0, payload + trailing)


def test_history_and_xor_roundtrip() -> None:
    assert _startxref_before_eof(b"\nstartxref\r\n123\r\n%%EOF") == 123
    assert _startxref_before_eof(b"xstartxref\n123\n%%EOF") is None
    assert _startxref_before_eof(b"\nstartxref\n123 %%EOF") is None

    sample = b"Hello KDH cyclic XOR! " * 5000  # > 64 KiB
    for phase in range(6):
        enc = xor_bytes(phase, sample)
        assert xor_bytes(phase, enc) == sample


def test_convert_kdh_both_versions_and_split_chunks() -> None:
    pdf = _minimal_pdf()
    for version in (b"\x00\x00\x02\x00", b"\x01\x00\x00\x00"):
        kdh = _wrap_kdh(pdf, version=version, trailing=b"WebFastLoad_opaque_tail")
        for chunk in (1, 3, 7, 17, 256):
            out = io.BytesIO()
            summary = convert_kdh(BytesSource(kdh), out, limits=Limits(io_chunk_bytes=chunk))
            assert out.getvalue() == pdf
            assert summary.pages_converted == 1
            assert summary.output_bytes_written == len(pdf)
            assert summary.input_bytes_read > len(kdh)


def test_kdh_wrapper_validation_errors() -> None:
    pdf = _minimal_pdf()
    with pytest.raises(TruncatedError):
        KdhPdfSource.open(BytesSource(b"KDH" * 10))

    bad_sig = _wrap_kdh(pdf, signature=b"KDH 9.99 Copyright(C) 2099 CAJCD")
    with pytest.raises(MalformedError, match="signature") as exc:
        KdhPdfSource.open(BytesSource(bad_sig))
    assert exc.value.context == KdhContext()
    assert exc.value.offset == 0

    bad_ver = _wrap_kdh(pdf, version=b"\x02\x00\x00\x00")
    with pytest.raises(MalformedError, match="version") as exc:
        KdhPdfSource.open(BytesSource(bad_ver))
    assert exc.value.context == KdhContext()
    assert exc.value.offset == 0x28

    short_payload = bytearray(PDF_START)
    short_payload[:32] = HEADER_SIGNATURE
    short_payload[0x28:0x2C] = b"\x00\x00\x02\x00"
    short_payload.extend(b"1234")
    with pytest.raises(TruncatedError) as t_exc:
        KdhPdfSource.open(BytesSource(bytes(short_payload)))
    assert t_exc.value.offset == PDF_START

    non_pdf = _wrap_kdh(b"NOTAPDF_12345678")
    with pytest.raises(MalformedError, match="PDF header") as exc:
        KdhPdfSource.open(BytesSource(non_pdf))
    assert exc.value.offset == PDF_START

    no_eof = _wrap_kdh(b"%PDF-1.4\n1 0 obj null endobj\n")
    with pytest.raises(MalformedError, match="startxref and EOF"):
        KdhPdfSource.open(BytesSource(no_eof))


def test_kdh_ambiguous_double_eof_rejected() -> None:
    pdf = _minimal_pdf()
    second_xref_rel = len(pdf) + 1
    second = b"\nxref\n0 1\n0000000000 65535 f \ntrailer\n<< /Size 1 >>\n" + (
        f"startxref\n{second_xref_rel}\n%%EOF\n".encode("ascii")
    )
    kdh = _wrap_kdh(pdf + second)
    with pytest.raises(MalformedError, match="ambiguous PDF end") as exc:
        KdhPdfSource.open(BytesSource(kdh))
    assert exc.value.context == KdhContext()


def test_kdh_maps_pdf_error_offsets_by_254() -> None:
    bad_pdf = _minimal_pdf().replace(b"/Count 1", b"/Count 9")
    kdh = _wrap_kdh(bad_pdf)
    out = io.BytesIO()
    with pytest.raises(MalformedError) as exc:
        convert_kdh(BytesSource(kdh), out)
    assert out.getvalue() == b""
    assert isinstance(exc.value.context, PdfContext)
    assert exc.value.offset is not None and exc.value.offset >= PDF_START


def test_kdh_cancellation_and_limits() -> None:
    kdh = _wrap_kdh(_minimal_pdf())
    with pytest.raises(OperationCancelledError):
        KdhPdfSource.open(BytesSource(kdh), Limits(), CancelAfter.always())
    with pytest.raises(LimitExceededError):
        KdhPdfSource.open(BytesSource(kdh), Limits(max_input_bytes=100), NEVER_CANCEL)
