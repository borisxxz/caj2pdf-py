"""Stage 5 acceptance tests: PDF pass-through/repair, KDH decoding, and TTKN decryption.

Checks (`HANDOVER.md` section 9 Stage 5):
1. Two intact clean reference PDF fixtures (`valid_nested_outline.pdf`,
   `valid_out_of_order_objects.pdf`) convert byte-for-byte identical to input.
2. Two real corpus PDF samples (`issue-33/test2.caj` [26p], `issue-33/test3.caj`
   [11p], located by SHA-256) inspect with exact recorded page/outline counts and
   convert to valid PDFs (stripping their `WebFastLoadP`/`WebFastLoadW` tails and
   normalizing their duplicate identical `/MediaBox` via incremental revision),
   openable by both `pypdf` and `pypdfium2`, and cleanly re-indexable with zero
   remaining repairs.
3. Five damaged reference PDF fixtures fail with located `MalformedError`
   (`PDF at byte ...`) and write no output file (via both API and CLI).
4. All three real corpus KDH samples (`issue-21` [6p], `issue-34` [67p],
   `issue-48` [1p], located by SHA-256) inspect with exact page counts and decode
   to valid PDFs openable by both `pypdf` and `pypdfium2` with exact page counts.
5. The authored TTKN encrypted PDF fixture decrypts via both
   `convert_with_ttkn_response` and CLI `--ttkn-response-file` to exact recorded
   plaintext, rejects wrong/uppercased credentials without leaking them, and
   prevents overwriting the response file.
"""

from __future__ import annotations

import io
import zlib
from pathlib import Path

import oracle
import pypdf
import pypdfium2 as pdfium
import pytest
from conformance import MatrixSample, load_matrix, locate

from caj2pdf_py.cli import EXIT_FAILURE, EXIT_SUCCESS, EXIT_USAGE, parse, run
from caj2pdf_py.core.convert import convert, convert_with_ttkn_response
from caj2pdf_py.core.detect import InputFormat
from caj2pdf_py.core.error import EncryptedError, MalformedError
from caj2pdf_py.core.inspect import InspectOptions, inspect
from caj2pdf_py.core.iosrc import NEVER_CANCEL, BytesSource, FileSource
from caj2pdf_py.core.limits import Limits
from caj2pdf_py.core.pdf import PdfIndex, PdfRange, TtknResponse
from caj2pdf_py.core.pdf.types import is_malformed_pdf

Corpus = tuple[list[MatrixSample], dict[str, Path]]


@pytest.fixture(scope="module")
def rust_repo() -> Path:
    repo = oracle.configured("rust_repo")
    if repo is None or not repo.is_dir():
        pytest.skip("caj2pdf-rust clone is unavailable")
    return repo


@pytest.fixture(scope="module")
def corpus() -> Corpus:
    samples = load_matrix()
    if samples is None:
        pytest.skip("caj2pdf-rust clone is unavailable")
    paths = locate(samples)
    pdf_kdh = [s for s in samples if s.detected_type in ("PDF", "KDH")]
    missing = [s.id for s in pdf_kdh if s.sha256 not in paths]
    if missing:
        pytest.skip(f"missing PDF/KDH corpus samples: {missing}")
    return samples, paths


def _verify_pdf_readable(pdf_bytes: bytes, expected_pages: int, label: str) -> None:
    reader = pypdf.PdfReader(io.BytesIO(pdf_bytes))
    assert len(reader.pages) == expected_pages, f"pypdf page count mismatch for {label}"

    doc = pdfium.PdfDocument(pdf_bytes)
    try:
        assert len(doc) == expected_pages, f"pdfium page count mismatch for {label}"
        for page_idx in {0, len(doc) - 1}:
            w, h = doc[page_idx].get_size()
            assert w > 0 and h > 0, (label, page_idx)
    finally:
        doc.close()

    reindexed = PdfIndex.open(
        BytesSource(pdf_bytes), PdfRange(0, len(pdf_bytes)), Limits(), NEVER_CANCEL
    )
    assert len(reindexed.pages) == expected_pages, label
    assert reindexed.repair_objects == [], label
    assert reindexed.stream_separator_patches == [], label
    assert reindexed.gap_patches == [], label


def test_clean_pdf_fixtures_are_byte_for_byte_identical(rust_repo: Path, tmp_path: Path) -> None:
    fixtures = rust_repo / "tests" / "fixtures"
    for name in ("valid_nested_outline.pdf", "valid_out_of_order_objects.pdf"):
        src_path = fixtures / name
        expected = src_path.read_bytes()
        out_path = tmp_path / name
        stderr = io.BytesIO()
        code = run(
            parse(["convert", str(src_path), "-o", str(out_path)]),
            None,
            io.BytesIO(),
            stderr,
            NEVER_CANCEL,
        )
        assert code == EXIT_SUCCESS, stderr.getvalue().decode("utf-8", errors="replace")
        assert out_path.read_bytes() == expected, name


def test_five_damaged_pdfs_fail_located_with_no_output_file(
    rust_repo: Path, tmp_path: Path
) -> None:
    fixtures = rust_repo / "tests" / "fixtures"
    damaged = (
        "invalid_stream_length.pdf",
        "invalid_xref_offset.pdf",
        "invalid_page_count.pdf",
        "duplicate_object.pdf",
        "truncated_xref.pdf",
    )
    for name in damaged:
        src_path = fixtures / name
        buf = io.BytesIO()
        with FileSource(src_path) as source:
            with pytest.raises(MalformedError) as exc:
                convert(source, buf, Limits())
        assert is_malformed_pdf(exc.value), (name, exc.value)
        assert exc.value.offset is not None, name
        assert "PDF at byte " in str(exc.value), (name, exc.value)
        assert buf.getvalue() == b"", name

        out_path = tmp_path / f"out-{name}"
        stderr = io.BytesIO()
        code = run(
            parse(["convert", str(src_path), "-o", str(out_path)]),
            None,
            io.BytesIO(),
            stderr,
            NEVER_CANCEL,
        )
        assert code == EXIT_FAILURE, name
        assert not out_path.exists(), f"{name} left an output file behind"
        assert not list(tmp_path.glob("*.caj2pdf.tmp")), f"{name} left a temp file behind"
        err_text = stderr.getvalue().decode("utf-8", errors="replace")
        assert "PDF at byte " in err_text, (name, err_text)


def test_real_corpus_pdf_samples_inspect_and_convert(corpus: Corpus) -> None:
    samples, paths = corpus
    pdfs = sorted((s for s in samples if s.detected_type == "PDF"), key=lambda s: s.id)
    assert len(pdfs) == 2
    for sample in pdfs:
        path = paths[sample.sha256]
        assert sample.page_count is not None
        with FileSource(path) as source:
            info = inspect(source, Limits())
        assert info.format is InputFormat.PDF
        assert info.page_count == sample.page_count, sample.id
        assert info.has_outline == (sample.outline_count != 0), sample.id

        out = io.BytesIO()
        with FileSource(path) as source:
            report = convert(source, out, Limits())
        assert report.format is InputFormat.PDF
        assert report.pages_converted == sample.page_count, sample.id
        pdf_bytes = out.getvalue()
        assert report.output_bytes_written == len(pdf_bytes)
        _verify_pdf_readable(pdf_bytes, sample.page_count, sample.id)


def test_real_corpus_kdh_samples_inspect_and_convert(corpus: Corpus) -> None:
    samples, paths = corpus
    kdhs = sorted((s for s in samples if s.detected_type == "KDH"), key=lambda s: s.id)
    assert len(kdhs) == 3
    seen_pages: dict[str, int] = {}
    for sample in kdhs:
        path = paths[sample.sha256]
        assert sample.page_count is not None
        with FileSource(path) as source:
            info = inspect(source, Limits(), options=InspectOptions(structure=True))
        assert info.format is InputFormat.KDH
        assert info.page_count == sample.page_count, sample.id
        assert info.has_outline == (sample.outline_count != 0), sample.id

        out = io.BytesIO()
        with FileSource(path) as source:
            report = convert(source, out, Limits())
        assert report.format is InputFormat.KDH
        assert report.pages_converted == sample.page_count, sample.id
        pdf_bytes = out.getvalue()
        assert report.output_bytes_written == len(pdf_bytes)
        _verify_pdf_readable(pdf_bytes, sample.page_count, sample.id)
        seen_pages[sample.id.split("/", 1)[0]] = sample.page_count

    assert seen_pages == {"issue-21": 6, "issue-34": 67, "issue-48": 1}


def test_ttkn_api_and_cli_decrypt_and_protect_secret(rust_repo: Path, tmp_path: Path) -> None:
    ttkn_dir = rust_repo / "crates" / "caj2pdf-core" / "tests" / "fixtures" / "ttkn"
    authored = ttkn_dir / "authored.pdf"
    response_file = ttkn_dir / "response.txt"
    expected_content = (ttkn_dir / "content.txt").read_bytes().replace(b"\r\n", b"\n")
    secret = response_file.read_bytes().strip()

    # Core API
    buf = io.BytesIO()
    with FileSource(authored) as source:
        report = convert_with_ttkn_response(source, buf, TtknResponse(secret), Limits())
    assert report.format is InputFormat.PDF
    assert report.pages_converted == 1
    api_pdf = buf.getvalue()
    _verify_pdf_readable(api_pdf, 1, "ttkn/authored.pdf")
    s0 = api_pdf.index(b"stream\n") + len(b"stream\n")
    s1 = api_pdf.index(b"\nendstream", s0)
    assert zlib.decompress(api_pdf[s0:s1]) == expected_content

    # CLI happy path
    out_pdf = tmp_path / "decrypted.pdf"
    stderr = io.BytesIO()
    cmd = parse(
        ["convert", str(authored), "-o", str(out_pdf), "--ttkn-response-file", str(response_file)]
    )
    assert run(cmd, None, io.BytesIO(), stderr, NEVER_CANCEL) == EXIT_SUCCESS
    assert out_pdf.read_bytes() == api_pdf

    # CLI rejects '-' , empty path, and repeated --ttkn-response-file
    with pytest.raises(Exception, match="nonempty file path"):
        parse(["convert", str(authored), "-o", str(out_pdf), "--ttkn-response-file", "-"])
    with pytest.raises(Exception, match="nonempty file path"):
        parse(["convert", str(authored), "-o", str(out_pdf), "--ttkn-response-file", ""])
    with pytest.raises(Exception, match="more than once"):
        parse(
            [
                "convert",
                str(authored),
                "-o",
                str(out_pdf),
                "--ttkn-response-file",
                str(response_file),
                "--ttkn-response-file",
                str(response_file),
            ]
        )

    # CLI protects response file from overwrite (both without and with --force)
    local_resp = tmp_path / "resp.txt"
    local_resp.write_bytes(secret + b"\n")
    stderr_noforce = io.BytesIO()
    code_noforce = run(
        parse(
            [
                "convert",
                str(authored),
                "-o",
                str(local_resp),
                "--ttkn-response-file",
                str(local_resp),
            ]
        ),
        None,
        io.BytesIO(),
        stderr_noforce,
        NEVER_CANCEL,
    )
    assert code_noforce == EXIT_FAILURE
    assert "same file" in stderr_noforce.getvalue().decode("utf-8", errors="replace")
    stderr2 = io.BytesIO()
    code_same = run(
        parse(
            [
                "convert",
                str(authored),
                "-o",
                str(local_resp),
                "--force",
                "--ttkn-response-file",
                str(local_resp),
            ]
        ),
        None,
        io.BytesIO(),
        stderr2,
        NEVER_CANCEL,
    )
    assert code_same == EXIT_FAILURE
    assert local_resp.read_bytes() == secret + b"\n"

    # Wrong response via CLI never writes output or leaks secret
    wrong_secret = secret.upper()
    wrong_resp = tmp_path / "wrong.txt"
    wrong_resp.write_bytes(wrong_secret)
    bad_out = tmp_path / "bad.pdf"
    stderr3 = io.BytesIO()
    code_bad = run(
        parse(
            [
                "convert",
                str(authored),
                "-o",
                str(bad_out),
                "--ttkn-response-file",
                str(wrong_resp),
            ]
        ),
        None,
        io.BytesIO(),
        stderr3,
        NEVER_CANCEL,
    )
    assert code_bad == EXIT_FAILURE
    assert not bad_out.exists()
    err_msg = stderr3.getvalue().decode("utf-8", errors="replace")
    assert wrong_secret.decode("ascii") not in err_msg
    assert secret.decode("ascii") not in err_msg

    # Non-PDF input with TTKN response fails cleanly
    with pytest.raises(MalformedError, match="PDF input"):
        convert_with_ttkn_response(BytesSource(b"TEB12345"), io.BytesIO(), TtknResponse(secret))
    with pytest.raises(EncryptedError):
        convert_with_ttkn_response(
            BytesSource(authored.read_bytes()), io.BytesIO(), TtknResponse(wrong_secret)
        )
    assert EXIT_USAGE == 2
