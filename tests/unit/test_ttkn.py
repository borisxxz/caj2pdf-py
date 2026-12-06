"""Unit and fixture tests for TTKN encrypted PDF decryption.

Ports tests from `ttkn/wrapper.rs`, `ttkn/source.rs`, and `tests/ttkn_pdf.rs`.
"""

from __future__ import annotations

import io
import json
import os
import zlib
from pathlib import Path

import pytest

from caj2pdf_py.core.error import (
    Caj2pdfError,
    EncryptedError,
    IoFailureError,
    LimitExceededError,
    MalformedError,
    OperationCancelledError,
)
from caj2pdf_py.core.iosrc import NEVER_CANCEL, BytesSource, CancelAfter
from caj2pdf_py.core.limits import Limits
from caj2pdf_py.core.pdf import PdfRange, TtknResponse, convert_ttkn, copy_pdf
from caj2pdf_py.core.pdf.input.ttkn.source import check_filters, rewrite_strings
from caj2pdf_py.core.pdf.input.ttkn.wrapper import (
    decimal,
    decode_base64,
    encrypt_field,
    parse_metadata,
)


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
_TTKN_DIR = (
    (_REPO / "crates" / "caj2pdf-core" / "tests" / "fixtures" / "ttkn")
    if _REPO is not None
    else Path("__missing__")
)


class _ShortSource:
    """Returns at most `max_read` bytes per `read_at` call."""

    def __init__(self, data: bytes, max_read: int) -> None:
        self._data = data
        self._max_read = max_read

    def size(self) -> int:
        return len(self._data)

    def read_at(self, offset: int, length: int) -> bytes:
        take = min(length, self._max_read, max(0, len(self._data) - offset))
        return self._data[offset : offset + take]


class _FailingSink:
    def write(self, data: bytes, /) -> int | None:
        raise OSError("disk full")


def test_ttkn_response_validation_and_redaction() -> None:
    secret = b"db75f102e62f4ec0de1516d0ede69e28"
    resp = TtknResponse(secret)
    assert "db75" not in repr(resp)
    assert "db75" not in str(resp)
    resp.clear()
    assert bytes(resp.raw_bytes()) == b"\x00" * 32

    for bad in (
        b"",
        b"0" * 31,
        b"0" * 33,
        b"g" * 32,
        secret + b"\n",
    ):
        with pytest.raises(MalformedError):
            TtknResponse(bad)


def test_xml_fields_are_unique_bounded_and_never_resolve_entities() -> None:
    xml = (
        b'<right-meta><version>2.0</version><protect><auth type="1">'
        b'<permit type="3"><password>AAAA</password></permit>'
        b"<iv>BBBB</iv></auth></protect><rights>CCCC</rights></right-meta>"
    )
    fields = parse_metadata(xml)
    assert fields.password is not None
    assert fields.iv is not None
    assert fields.rights is not None
    assert xml[fields.password[0] : fields.password[1]] == b"AAAA"
    assert xml[fields.iv[0] : fields.iv[1]] == b"BBBB"
    assert xml[fields.rights[0] : fields.rights[1]] == b"CCCC"

    for needle, replacement in (
        (b"<rights>CCCC</rights>", b"<rights>CCCC</rights><rights>DDDD</rights>"),
        (b"<password>AAAA</password>", b"<password>AAAA</password><password>BBBB</password>"),
        (b"<iv>BBBB</iv>", b"<iv>BBBB</iv><iv>CCCC</iv>"),
        (b"<version>2.0</version>", b"<version>2.0</version><version>2.0</version>"),
        (b"<version>2.0</version>", b"<version>3.0</version>"),
        (b'type="1"', b'type="2"'),
        (b"<rights>CCCC</rights>", b"<rights>&external;</rights>"),
    ):
        with pytest.raises(Caj2pdfError):
            parse_metadata(xml.replace(needle, replacement))

    for prefix in (
        b"<!DOCTYPE right-meta SYSTEM 'https://example.invalid/'>",
        b"<?xml version='1.0' encoding='UTF-16'?>",
        b"<?xml version='1.0'?><?xml version='1.0'?>",
    ):
        with pytest.raises(Caj2pdfError):
            parse_metadata(prefix + xml)

    parse_metadata(b"<?xml version='1.0' encoding='utf-8'?>" + xml)
    # Unrelated attribute carrying '&' is ignored without unescaping, matching quick-xml.
    parse_metadata(xml.replace(b"<protect>", b'<protect note="a&amp;b">'))
    # Out-of-order XML declaration attributes, bare '&', unclosed DOCTYPE, and '--->' -> Malformed.
    from caj2pdf_py.core.error import UnsupportedFormatError

    with pytest.raises(MalformedError):
        parse_metadata(b"<?xml encoding='utf-8' version='1.0'?>" + xml)
    with pytest.raises(MalformedError):
        parse_metadata(xml.replace(b"CCCC", b"CC&CC"))
    with pytest.raises(UnsupportedFormatError):
        parse_metadata(xml.replace(b"CCCC", b"&external;"))
    with pytest.raises(MalformedError):
        parse_metadata(b"<!-- bad --->" + xml)
    with pytest.raises(MalformedError):
        parse_metadata(b"<!DOCTYPE unclosed")
    with pytest.raises(MalformedError):
        parse_metadata(b"<!DOCTYPE unclosed" + xml)
    with pytest.raises(UnsupportedFormatError):
        parse_metadata(b"<!DOCTYPE right-meta [<!ENTITY x 'y'>]>" + xml)
    with pytest.raises(MalformedError):
        parse_metadata(b"<!-bad->" + xml)
    nested = b"<rights>" + b"<x>" * 32 + b"<encrypt>00</encrypt>" + b"</x>" * 32 + b"</rights>"
    with pytest.raises(Caj2pdfError):
        encrypt_field(nested)
    with pytest.raises(Caj2pdfError):
        encrypt_field(b"<rights><encrypt>a</encrypt><encrypt>b</encrypt></rights>")
    with pytest.raises(MalformedError):
        decode_base64(b"@AAA")
    with pytest.raises(MalformedError):
        decimal(b"18446744073709551616")


def test_crypt_filter_and_string_rewrite_helpers() -> None:
    for accepted in (b"/FlateDecode", b"[/FlateDecode /DCTDecode]", b"[]"):
        check_filters(accepted)
    for refused in (
        b"/Crypt",
        b"/Cr#79pt",
        b"[/FlateDecode /Cr#79pt]",
        b"9 0 R",
        b"[/FlateDecode 9 0 R]",
        b"[/FlateDecode",
        b"/FlateDecode /DCTDecode",
    ):
        with pytest.raises(Caj2pdfError):
            check_filters(refused)

    raw = b"<</Empty() /Name/Cr#79pt % (comment) <00>\n/Array[() < >]>>"
    assert (
        rewrite_strings(raw, b"\x00" * 16, Limits())
        == b"<</Empty<> /Name/Cr#79pt % (comment) <00>\n/Array[<> <>]>>"
    )
    with pytest.raises(EncryptedError):
        rewrite_strings(b"(short)", b"\x00" * 16, Limits())


@pytest.mark.skipif(not _TTKN_DIR.is_dir(), reason="TTKN reference fixture unavailable")
def test_authored_ttkn_fixture_decrypts_and_matches_plaintext() -> None:
    pdf_bytes = (_TTKN_DIR / "authored.pdf").read_bytes()
    response_bytes = (_TTKN_DIR / "response.txt").read_bytes().strip()
    expected_content = (_TTKN_DIR / "content.txt").read_bytes().replace(b"\r\n", b"\n")

    resp = TtknResponse(response_bytes)
    out = io.BytesIO()
    summary = convert_ttkn(
        BytesSource(pdf_bytes),
        out,
        PdfRange(0, len(pdf_bytes)),
        resp,
        Limits(),
        NEVER_CANCEL,
    )
    plain_pdf = out.getvalue()
    assert summary.pages_converted == 1
    assert summary.bookmarks_written == 0
    assert summary.output_bytes_written == len(plain_pdf)
    assert b"/Encrypt" not in plain_pdf
    assert b"FEFF004100750074" in plain_pdf  # UTF-16BE "Aut..." from "Authored outline 3"

    # Extract Flate stream and verify exact recorded plaintext content.
    stream_marker = plain_pdf.index(b"stream\n") + len(b"stream\n")
    end_marker = plain_pdf.index(b"\nendstream", stream_marker)
    assert zlib.decompress(plain_pdf[stream_marker:end_marker]) == expected_content

    # Short reads and tiny io_chunk_bytes produce byte-identical output.
    for chunk in (1, 7, 31, 257):
        short_out = io.BytesIO()
        short_summary = convert_ttkn(
            _ShortSource(pdf_bytes, 3),
            short_out,
            PdfRange(0, len(pdf_bytes)),
            resp,
            Limits(io_chunk_bytes=chunk),
            NEVER_CANCEL,
        )
        assert short_out.getvalue() == plain_pdf
        assert short_summary.output_bytes_written == len(plain_pdf)
        assert short_summary.input_bytes_read > 0


@pytest.mark.skipif(not _TTKN_DIR.is_dir(), reason="TTKN reference fixture unavailable")
def test_authored_ttkn_wrong_credentials_mutations_and_limits() -> None:
    pdf_bytes = (_TTKN_DIR / "authored.pdf").read_bytes()
    response_bytes = (_TTKN_DIR / "response.txt").read_bytes().strip()

    # Plain copy_pdf refuses wrapped TTKN PDF without writing any output bytes.
    plain_out = io.BytesIO()
    with pytest.raises(Caj2pdfError):
        copy_pdf(BytesSource(pdf_bytes), plain_out)
    assert plain_out.getvalue() == b""

    # Wrong and uppercased credentials fail with EncryptedError and never leak the secret.
    for wrong in (b"0" * 32, response_bytes.upper()):
        out = io.BytesIO()
        with pytest.raises(EncryptedError) as exc:
            convert_ttkn(
                BytesSource(pdf_bytes),
                out,
                PdfRange(0, len(pdf_bytes)),
                TtknResponse(wrong),
                Limits(),
                NEVER_CANCEL,
            )
        assert out.getvalue() == b""
        msg = str(exc.value)
        assert wrong.decode("ascii") not in msg
        assert response_bytes.decode("ascii") not in msg

    resp = TtknResponse(response_bytes)
    for cut in (0, 8, 100, len(pdf_bytes) - 100, len(pdf_bytes) - 1):
        with pytest.raises(Caj2pdfError):
            convert_ttkn(
                BytesSource(pdf_bytes[:cut]),
                io.BytesIO(),
                PdfRange(0, cut),
                resp,
                Limits(),
                NEVER_CANCEL,
            )

    for old, new in (
        (b"<version>2.0", b"<version>3.0"),
        (b'auth type="1"', b'auth type="2"'),
        (b"WebFastLoad\x00", b"WebFastLoaX\x00"),
        (b"<password>", b"<password>!"),
    ):
        mutated = pdf_bytes.replace(old, new, 1)
        assert mutated != pdf_bytes
        with pytest.raises(Caj2pdfError):
            convert_ttkn(
                BytesSource(mutated),
                io.BytesIO(),
                PdfRange(0, len(mutated)),
                resp,
                Limits(),
                NEVER_CANCEL,
            )

    # Flip last ciphertext byte of the stream -> EncryptedError (bad padding).
    endstm = pdf_bytes.index(b"\nendstream")
    corrupted = bytearray(pdf_bytes)
    corrupted[endstm - 1] ^= 0x01
    with pytest.raises(EncryptedError):
        convert_ttkn(
            BytesSource(bytes(corrupted)),
            io.BytesIO(),
            PdfRange(0, len(corrupted)),
            resp,
            Limits(),
            NEVER_CANCEL,
        )

    # Limits, cancellation, and sink failure propagate cleanly.
    for bad_limits in (
        Limits(max_input_bytes=64),
        Limits(max_output_bytes=64),
        Limits(max_allocation_bytes=256, io_chunk_bytes=64),
    ):
        with pytest.raises(LimitExceededError):
            convert_ttkn(
                BytesSource(pdf_bytes),
                io.BytesIO(),
                PdfRange(0, len(pdf_bytes)),
                resp,
                bad_limits,
                NEVER_CANCEL,
            )

    cancel_out = io.BytesIO()
    with pytest.raises(OperationCancelledError):
        convert_ttkn(
            BytesSource(pdf_bytes),
            cancel_out,
            PdfRange(0, len(pdf_bytes)),
            resp,
            Limits(),
            CancelAfter.always(),
        )
    assert cancel_out.getvalue() == b""

    with pytest.raises(IoFailureError):
        convert_ttkn(
            BytesSource(pdf_bytes),
            _FailingSink(),
            PdfRange(0, len(pdf_bytes)),
            resp,
            Limits(),
            NEVER_CANCEL,
        )
