"""Unit tests for `PdfIndex`, xref tables/streams, `ObjStm`, named destinations, and repairs."""

from __future__ import annotations

import json
import os
import zlib
from pathlib import Path

import pytest

from caj2pdf_py.core.error import (
    EncryptedError,
    ErrorKind,
    LimitExceededError,
    MalformedError,
    OperationCancelledError,
    PdfContext,
    UnsupportedFormatError,
)
from caj2pdf_py.core.iosrc import NEVER_CANCEL, BytesSource, CancelAfter, FileSource
from caj2pdf_py.core.limits import Limits
from caj2pdf_py.core.pdf.input import PdfIndex
from caj2pdf_py.core.pdf.input.empty_form import trim_decimal_zeros
from caj2pdf_py.core.pdf.input.index import parse_orphan_gap, parse_xref_entry, xref_up_parameters
from caj2pdf_py.core.pdf.input.named_destinations import name_bytes
from caj2pdf_py.core.pdf.input.resource_repair import opacity
from caj2pdf_py.core.pdf.types import PdfRange, PdfRef, is_malformed_pdf


def _rust_repo_path() -> Path | None:
    env = os.environ.get("CAJ2PDF_RUST_REPO")
    if env:
        return Path(env)
    cfg = Path(__file__).resolve().parents[2] / "local_paths.json"
    if cfg.is_file():
        val = json.loads(cfg.read_text(encoding="utf-8")).get("rust_repo")
        if val:
            return Path(val)
    return None


_REPO = _rust_repo_path()
_RUST_FIXTURES = (_REPO / "tests" / "fixtures") if _REPO is not None else Path("__missing__")


def _build_classic_pdf(
    objects: list[tuple[int, bytes]],
    *,
    root: int = 1,
    header: bytes = b"%PDF-1.4\n",
    extra_trailer: bytes = b"",
    size: int | None = None,
    suffix: bytes = b"",
    free_zero: bytes = b"0000000000 65535 f \n",
) -> bytes:
    buf = bytearray(header)
    offsets: dict[int, int] = {}
    max_num = max((num for num, _ in objects), default=0)
    total = (max_num + 1) if size is None else size
    for num, body in objects:
        offsets[num] = len(buf)
        buf.extend(f"{num} 0 obj\n".encode("ascii"))
        buf.extend(body)
        if not body.endswith(b"\n"):
            buf.append(10)
        buf.extend(b"endobj\n")
    xref_at = len(buf)
    buf.extend(f"xref\n0 {total}\n".encode("ascii"))
    buf.extend(free_zero)
    for num in range(1, total):
        if num in offsets:
            buf.extend(f"{offsets[num]:010d} 00000 n \n".encode("ascii"))
        else:
            buf.extend(b"0000000000 00000 f \n")
    buf.extend(
        f"trailer\n<< /Size {total} /Root {root} 0 R{extra_trailer.decode('latin1')} >>\n"
        f"startxref\n{xref_at}\n%%EOF\n".encode("latin1")
    )
    buf.extend(suffix)
    return bytes(buf)


def _open(data: bytes, limits: Limits | None = None, cancel=NEVER_CANCEL) -> PdfIndex:
    src = BytesSource(data)
    return PdfIndex.open(src, PdfRange(0, len(data)), limits or Limits(), cancel)


def test_minimal_classic_pdf_and_header_versions() -> None:
    pdf = _build_classic_pdf(
        [
            (1, b"<< /Type /Catalog /Pages 2 0 R >>"),
            (2, b"<< /Type /Pages /Count 1 /Kids [3 0 R] /MediaBox [0 0 200 300] >>"),
            (3, b"<< /Type /Page /Parent 2 0 R /Contents 4 0 R >>"),
            (4, b"<< /Length 0 >>\nstream\n\nendstream"),
        ]
    )
    idx = _open(pdf)
    assert idx.pages == [PdfRef(3, 0)]
    assert idx.catalog == PdfRef(1, 0)
    assert idx.has_outlines is False
    assert idx.repair_objects == []
    assert idx.stream_separator_patches == []
    assert idx.gap_patches == []

    pdf20 = b"%PDF-2.0\n" + pdf[9:]
    with pytest.raises(UnsupportedFormatError, match="PDF 2.x"):
        _open(pdf20)

    with pytest.raises(MalformedError, match="header"):
        _open(b"%PDF-1.8\n" + pdf[9:])

    with pytest.raises(MalformedError, match="truncated"):
        _open(b"%PDF-1.")


def test_encrypted_hybrid_and_signed_pdfs_refused() -> None:
    base = [
        (1, b"<< /Type /Catalog /Pages 2 0 R >>"),
        (2, b"<< /Type /Pages /Count 1 /Kids [3 0 R] /MediaBox [0 0 10 10] >>"),
        (3, b"<< /Type /Page /Parent 2 0 R >>"),
    ]
    with pytest.raises(EncryptedError, match="encrypted PDFs are unsupported"):
        _open(_build_classic_pdf(base, extra_trailer=b" /Encrypt 99 0 R"))

    with pytest.raises(UnsupportedFormatError, match="hybrid xref"):
        _open(_build_classic_pdf(base, extra_trailer=b" /XRefStm 10"))

    signed = [
        (1, b"<< /Type /Catalog /Pages 2 0 R /Perms <<>> >>"),
        base[1],
        base[2],
    ]
    with pytest.raises(UnsupportedFormatError, match="signed PDF"):
        _open(_build_classic_pdf(signed))

    acro = [
        (1, b"<< /Type /Catalog /Pages 2 0 R /AcroForm 4 0 R >>"),
        base[1],
        base[2],
        (4, b"<< /SigFlags 3 >>"),
    ]
    with pytest.raises(UnsupportedFormatError, match="AcroForm signature"):
        _open(_build_classic_pdf(acro))


def test_xref_stream_with_png_up_predictor_and_objstm() -> None:
    # Build obj 1 (Catalog) and obj 2 (Pages) inside ObjStm (obj 4), obj 3 standalone Page.
    member1 = b"<< /Type /Catalog /Pages 2 0 R >>"
    member2 = b"<< /Type /Pages /Count 1 /Kids [3 0 R] /MediaBox [0 0 100 100] >>"
    header = f"1 0 2 {len(member1) + 1} ".encode("ascii")
    objstm_plain = header + member1 + b" " + member2
    objstm_comp = zlib.compress(objstm_plain)

    buf = bytearray(b"%PDF-1.5\n")
    off3 = len(buf)
    buf.extend(b"3 0 obj\n<< /Type /Page /Parent 2 0 R >>\nendobj\n")
    off4 = len(buf)
    buf.extend(
        f"4 0 obj\n<< /Type /ObjStm /N 2 /First {len(header)} "
        f"/Filter /FlateDecode /Length {len(objstm_comp)} >>\nstream\n".encode("ascii")
    )
    buf.extend(objstm_comp)
    buf.extend(b"\nendstream\nendobj\n")

    xref_at = len(buf)
    # W = [1, 4, 1] -> 6 bytes per row; 6 rows (0..5)
    raw_rows = [
        bytes([0]) + (0).to_bytes(4, "big") + bytes([255]),
        bytes([2]) + (4).to_bytes(4, "big") + bytes([0]),  # obj 1 -> ObjStm 4 index 0
        bytes([2]) + (4).to_bytes(4, "big") + bytes([1]),  # obj 2 -> ObjStm 4 index 1
        bytes([1]) + off3.to_bytes(4, "big") + bytes([0]),
        bytes([1]) + off4.to_bytes(4, "big") + bytes([0]),
        bytes([1]) + xref_at.to_bytes(4, "big") + bytes([0]),  # self entry obj 5
    ]
    predicted = bytearray()
    prev = bytes(6)
    for row in raw_rows:
        predicted.append(2)  # PNG Up
        for cur_b, prev_b in zip(row, prev, strict=True):
            predicted.append((cur_b - prev_b) & 0xFF)
        prev = row
    xref_comp = zlib.compress(bytes(predicted))
    buf.extend(
        f"5 0 obj\n<< /Type /XRef /Size 6 /Root 1 0 R /W [1 4 1] "
        f"/Filter /FlateDecode /DecodeParms << /Predictor 12 /Columns 6 >> "
        f"/Length {len(xref_comp)} >>\nstream\n".encode("ascii")
    )
    buf.extend(xref_comp)
    buf.extend(f"\nendstream\nendobj\nstartxref\n{xref_at}\n%%EOF\n".encode("ascii"))

    idx = _open(bytes(buf))
    assert idx.pages == [PdfRef(3, 0)]
    assert idx.object_location(PdfRef(3, 0)).offset == off3
    with pytest.raises(UnsupportedFormatError, match="compressed PDF object"):
        idx.object_location(PdfRef(1, 0))


def test_objstm_extends_cycle_rejected() -> None:
    empty_comp = zlib.compress(b"")
    pdf = _build_classic_pdf(
        [
            (1, b"<< /Type /Catalog /Pages 2 0 R >>"),
            (2, b"<< /Type /Pages /Count 1 /Kids [3 0 R] /MediaBox [0 0 10 10] >>"),
            (3, b"<< /Type /Page /Parent 2 0 R >>"),
            (
                4,
                f"<< /Type /ObjStm /N 0 /First 0 /Extends 5 0 R /Length {len(empty_comp)} >>\n"
                f"stream\n".encode("ascii")
                + empty_comp
                + b"\nendstream",
            ),
            (
                5,
                f"<< /Type /ObjStm /N 0 /First 0 /Extends 4 0 R /Length {len(empty_comp)} >>\n"
                f"stream\n".encode("ascii")
                + empty_comp
                + b"\nendstream",
            ),
        ]
    )
    with pytest.raises(MalformedError, match="Extends contains a cycle"):
        _open(pdf)


def test_named_destinations_and_name_bytes() -> None:
    assert name_bytes(b"(hello\\n\\r\\t\\b\\f\\101\\401)", 64) == b"hello\n\r\t\x08\x0cA\x01"
    assert name_bytes(b"(line1\\\r\nline2\rline3\r\nend)", 64) == b"line1line2\nline3\nend"
    assert name_bytes(b"<41 42 5>", 64) == b"ABP"
    assert name_bytes(b"/NotAString", 64) is None
    with pytest.raises(LimitExceededError):
        name_bytes(b"(abcdef)", 4)

    pdf = _build_classic_pdf(
        [
            (1, b"<< /Type /Catalog /Pages 2 0 R /Names 4 0 R /Outlines 8 0 R >>"),
            (2, b"<< /Type /Pages /Count 1 /Kids [3 0 R] /MediaBox [0 0 100 100] >>"),
            (3, b"<< /Type /Page /Parent 2 0 R >>"),
            (4, b"<< /Dests 5 0 R >>"),
            (5, b"<< /Kids [6 0 R] >>"),
            (6, b"<< /Limits [(alpha) (alpha)] /Names [(alpha) 7 0 R] >>"),
            (7, b"[3 0 R /XYZ 0 100 null]"),
            (8, b"<< /Type /Outlines /First 9 0 R /Last 9 0 R /Count 1 >>"),
            (9, b"<< /Title (Sec 1) /Parent 8 0 R /A << /S /GoTo /D (alpha) >> >>"),
        ]
    )
    idx = _open(pdf)
    assert idx.has_outlines is True

    bad_pdf = pdf.replace(b"(alpha) >>", b"(missing) >>")
    # Rebuild offsets accurately for bad_pdf
    bad = _build_classic_pdf(
        [
            (1, b"<< /Type /Catalog /Pages 2 0 R /Names 4 0 R /Outlines 8 0 R >>"),
            (2, b"<< /Type /Pages /Count 1 /Kids [3 0 R] /MediaBox [0 0 100 100] >>"),
            (3, b"<< /Type /Page /Parent 2 0 R >>"),
            (4, b"<< /Dests 5 0 R >>"),
            (5, b"<< /Names [(alpha) 7 0 R] >>"),
            (7, b"[3 0 R /XYZ 0 100 null]"),
            (8, b"<< /Type /Outlines /First 9 0 R /Last 9 0 R /Count 1 >>"),
            (9, b"<< /Title (Sec 1) /Parent 8 0 R /Dest (beta) >>"),
        ]
    )
    assert bad_pdf != pdf
    with pytest.raises(MalformedError, match="absent from Dests"):
        _open(bad)


def test_opacity_exact_decimal_and_resource_repair() -> None:
    for left, right in (
        (b"0.08", b"0.08000"),
        (b".08", b"+00.080"),
        (b"0", b"0.0"),
        (b"1", b"01.000"),
    ):
        assert opacity(left) is not None
        assert opacity(left) == opacity(right)
    assert opacity(b"0.08") != opacity(b"0.080000000000000001")
    assert opacity(b"0.08") != opacity(b"0.08" + b"0" * 61 + b"1")
    for bad in (b"", b".", b"-0.08", b"2", b"1.01", b"0.08e0", b"0.0.8", b"null", b"+"):
        assert opacity(bad) is None
    assert opacity(b"0." + b"0" * 65) is None

    ok_pdf = _build_classic_pdf(
        [
            (1, b"<< /Type /Catalog /Pages 2 0 R >>"),
            (2, b"<< /Type /Pages /Count 1 /Kids [3 0 R] /MediaBox [0 0 100 100] >>"),
            (
                3,
                b"<< /Type /Page /Parent 2 0 R /Resources "
                b"<< /ExtGState << /GS1 4 0 R /GS1 5 0 R >> >> >>",
            ),
            (4, b"<< /CA 0.5 /ca 0.50 >>"),
            (5, b"<< /CA .500 /ca +0.5 >>"),
        ]
    )
    idx = _open(ok_pdf)
    assert len(idx.repair_objects) == 1
    assert idx.repair_objects[0].reference == PdfRef(3, 0)

    diff_pdf = _build_classic_pdf(
        [
            (1, b"<< /Type /Catalog /Pages 2 0 R >>"),
            (2, b"<< /Type /Pages /Count 1 /Kids [3 0 R] /MediaBox [0 0 100 100] >>"),
            (
                3,
                b"<< /Type /Page /Parent 2 0 R /Resources "
                b"<< /ExtGState << /GS1 4 0 R /GS1 5 0 R >> >> >>",
            ),
            (4, b"<< /CA 0.5 /ca 0.5 >>"),
            (5, b"<< /CA 0.6 /ca 0.5 >>"),
        ]
    )
    with pytest.raises(MalformedError) as exc:
        _open(diff_pdf)
    assert isinstance(exc.value.context, PdfContext) and exc.value.context.repair is True


def test_indexed_empty_form_recovery_and_repairs() -> None:
    assert trim_decimal_zeros(b"12.3400") == b"12.34"
    assert trim_decimal_zeros(b"12.00") == b"12"
    assert trim_decimal_zeros(b"1200") == b"1200"

    form_pdf = _build_classic_pdf(
        [
            (1, b"<< /Type /Catalog /Pages 2 0 R >>"),
            (
                2,
                b"<< /Type /Pages /Count 1 /Kids [3 0 R] "
                b"/MediaBox [0 0 100 100] /MediaBox [0 0 100 100] >>",
            ),
            (3, b"<< /Type /Page /Parent 2 0 R /Resources << /XObject << /F1 4 0 R >> >> >>"),
            (
                4,
                b"<< /Type /XObject /Subtype /Form /BBox [0 0 10 10.0] "
                b"/Matrix [1 0 0 1 0 0] /Length 0 >>\nstream\n"
                b"5 0 obj\n<< /Type /XObject /Subtype /Form /BBox [0 0 10.00 10] "
                b"/Matrix [1.0 0 0 1 0 0] /Length 0 >>\nstream\n\nendstream\nendobj\n"
                b"endstream",
            ),
            (
                5,
                b"<< /Type /XObject /Subtype /Form /BBox [0 0 1 1] "
                b"/Matrix [1 0 0 1 0 0] /Length 0 >>\nstream\n\nendstream",
            ),
        ]
    )
    idx = _open(form_pdf)
    refs = {r.reference for r in idx.repair_objects}
    assert refs == {PdfRef(2, 0), PdfRef(4, 0)}
    assert len(idx.empty_form_checks) == 1


def test_stale_parent_cr_separator_outline_repair_and_gap_helpers() -> None:
    assert parse_orphan_gap(b"\r191 0 obj\r<\r\n") == 191
    assert parse_orphan_gap(b"\r321 0\r\n") == 321
    assert parse_orphan_gap(b"\r379 0 obj\r4\r\n") == 379
    assert parse_orphan_gap(b"\r484 0 obj\r6692 \re\r\n") == 484
    assert parse_orphan_gap(b"\x0b1 0\n") is None  # VT is not Rust ASCII whitespace
    assert parse_xref_entry(b"0000000010 00000 n \n") is not None
    assert parse_xref_entry(b"0000000010 65536 n \n") is None
    assert xref_up_parameters(b"<< /Predictor 12 /Columns 6 >>", 6)
    assert not xref_up_parameters(b"<< /Predictor 11 /Columns 6 >>", 6)

    pdf = _build_classic_pdf(
        [
            (1, b"<< /Type /Catalog /Pages 2 0 R /Outlines 6 0 R >>"),
            (2, b"<< /Type /Pages /Count 1 /Kids [3 0 R] /MediaBox [0 0 100 100] >>"),
            (3, b"<< /Type /Page /Parent 5 0 R /Contents 4 0 R >>"),  # 5 is free!
            (4, b"<< /Length 1 >>\nstream\rX\nendstream"),
            # 5 left free intentionally
            (6, b"<< /Type /Outlines /First 7 0 R /Last 9 0 R /Count 3 >>"),
            (7, b"<< /Title (A) /Parent 6 0 R /Next 8 0 R >>"),
            # Missing /Prev on 8, and root /Last points to descendant 9 instead of child 8
            (8, b"<< /Title (B) /Parent 6 0 R /First 9 0 R /Last 9 0 R >>"),
            (9, b"<< /Title (B.1) /Parent 8 0 R >>"),
        ],
        free_zero=b"0000000000 65536 f \n",
    )
    idx = _open(pdf)
    assert len(idx.stream_separator_patches) == 1
    assert idx.has_outlines is True
    assert {r.reference for r in idx.repair_objects} == {PdfRef(3, 0), PdfRef(6, 0), PdfRef(8, 0)}


def test_cancellation_and_limits() -> None:
    pdf = _build_classic_pdf(
        [
            (1, b"<< /Type /Catalog /Pages 2 0 R >>"),
            (2, b"<< /Type /Pages /Count 1 /Kids [3 0 R] /MediaBox [0 0 10 10] >>"),
            (3, b"<< /Type /Page /Parent 2 0 R >>"),
        ]
    )
    with pytest.raises(OperationCancelledError):
        _open(pdf, cancel=CancelAfter.always())
    with pytest.raises(LimitExceededError):
        _open(pdf, limits=Limits(max_input_bytes=16))


@pytest.mark.skipif(not _RUST_FIXTURES.is_dir(), reason="reference fixtures unavailable")
def test_five_damaged_and_three_valid_reference_pdf_fixtures() -> None:
    damaged = (
        "invalid_stream_length.pdf",
        "invalid_xref_offset.pdf",
        "invalid_page_count.pdf",
        "duplicate_object.pdf",
        "truncated_xref.pdf",
    )
    for name in damaged:
        path = _RUST_FIXTURES / name
        with FileSource(path) as src:
            with pytest.raises(MalformedError) as exc:
                PdfIndex.open(src, PdfRange(0, src.size()), Limits(), NEVER_CANCEL)
        err = exc.value
        assert is_malformed_pdf(err), f"{name}: {err}"
        assert err.kind is ErrorKind.MALFORMED
        assert err.offset is not None
        assert "PDF at byte " in str(err), f"{name}: {err}"

    for name in ("valid_nested_outline.pdf", "valid_out_of_order_objects.pdf"):
        path = _RUST_FIXTURES / name
        with FileSource(path) as src:
            idx = PdfIndex.open(src, PdfRange(0, src.size()), Limits(), NEVER_CANCEL)
        assert len(idx.pages) > 0
        assert idx.repair_objects == []
        assert idx.logical_end == path.stat().st_size

    rep_path = _RUST_FIXTURES / "repairable_duplicate_mediabox_tail.pdf"
    with FileSource(rep_path) as src:
        rep_idx = PdfIndex.open(src, PdfRange(0, src.size()), Limits(), NEVER_CANCEL)
    assert len(rep_idx.pages) > 0
    assert len(rep_idx.repair_objects) == 1
    assert rep_idx.logical_end < rep_path.stat().st_size
