"""The command line: argument rules, exit statuses, reports and diagnostics.

Ported from the inspect parts of the argument-parsing and process tests of
caj2pdf-rust `crates/caj2pdf-cli/src/tests.rs:136-294` and
`crates/caj2pdf-cli/tests/cli.rs:349-356, 640-712, 1017-1075, 1162-1214`
(MIT licence).  The synthetic HN-A, HN-B, C8, KDH, PDF, TEB and CAA inputs are
built here from the layouts of those tests.  The commands run in process with
captured streams; one test runs `python -m caj2pdf_py` as a process to check
the entry point and the UTF-8 bytes it writes.
"""

from __future__ import annotations

import io
import subprocess
import sys
from pathlib import Path

import pytest
from test_inspect import application_info, hn_b, image_c8, image_hn_with_bookmarks, put_u32

from caj2pdf_py.cli import (
    EXIT_FAILURE,
    EXIT_SUCCESS,
    EXIT_USAGE,
    ConvertCommand,
    GuiCommand,
    Help,
    InspectCommand,
    UsageError,
    Version,
    WebCommand,
    main,
    parse,
    run,
)
from caj2pdf_py.core.detect import InputFormat
from caj2pdf_py.core.hnc8 import Variant
from caj2pdf_py.core.inspect import KDH_HEADER_SIGNATURE, inspect
from caj2pdf_py.core.iosrc import CancelAfter
from caj2pdf_py.core.limits import Limits

CAA_DESCRIPTOR = b"[TARGET]\nA1=1\nA2=ABC+/=\nB1=0\nB2=\nC1=0\nC2=\nD1=2\nD2=X\nDOCTYPE=NH\n"
"""A CAA target descriptor in the observed profile."""


def write(tmp_path: Path, name: str, data: bytes) -> Path:
    path = tmp_path / name
    path.write_bytes(data)
    return path


def kdh(data: bytes) -> bytes:
    """A KDH wrapper around XOR-obfuscated `data` (cli.rs:198-206)."""
    bytes_ = bytearray(254)
    bytes_[:32] = KDH_HEADER_SIGNATURE
    bytes_[0x28:0x2C] = bytes([0, 0, 2, 0])
    key = b"FZHMEI"
    for index, byte in enumerate(data):
        bytes_.append(byte ^ key[index % 6])
    return bytes(bytes_)


def test_parse_accepts_the_documented_forms() -> None:
    assert parse(["inspect", "a.caj"]) == InspectCommand("a.caj")
    assert parse(["inspect", "--json", "a.caj", "--pages"]) == InspectCommand(
        "a.caj", json=True, pages=True
    )
    assert parse(["inspect", "--bookmarks", "a.caj", "--bookmarks"]) == InspectCommand(
        "a.caj", bookmarks=True
    )
    assert parse(["inspect", "-"]) == InspectCommand("-")
    assert parse(["inspect", "--", "-x"]) == InspectCommand("-x")
    assert isinstance(parse(["inspect", "--help"]), Help)
    assert isinstance(parse(["inspect", "--version"]), Version)
    assert isinstance(parse(["--help"]), Help)
    assert isinstance(parse(["--version"]), Version)
    # clap reacts to a short flag before it looks at attached text, so `-h=x`
    # prints the help and `-V=x` the version like the bare flags.
    assert isinstance(parse(["inspect", "-h=x"]), Help)
    assert isinstance(parse(["inspect", "-V=x"]), Version)
    assert isinstance(parse(["-h=x"]), Help)
    assert isinstance(parse(["-V=x"]), Version)


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["inspect"], "missing INPUT"),
        (["inspect", "a", "-o", "x"], "unrecognized option '-o'"),
        # clap names an unknown option without the value attached with `=`.
        (["inspect", "a", "--output=x"], "unrecognized option '--output'"),
        (["inspect", "a", "-f=x"], "unrecognized option '-f'"),
        (["inspect", "a", "b"], "unexpected argument 'b'"),
        (["inspect", "a", "--force"], "unrecognized option '--force'"),
        (["inspect", ""], "empty path argument"),
        (
            ["inspect", "--json=x", "a"],
            "unexpected value 'x' for '--json' found; no more were expected",
        ),
        (
            ["inspect", "--help=x", "a"],
            "unexpected value 'x' for '--help' found; no more were expected",
        ),
        (
            ["inspect", "a", "--version=x"],
            "unexpected value 'x' for '--version' found; no more were expected",
        ),
        (
            ["inspect", "a", "--help="],
            "unexpected value '' for '--help' found; no more were expected",
        ),
        (
            ["--help=x"],
            "unexpected value 'x' for '--help' found; no more were expected",
        ),
        (
            ["--version=x"],
            "unexpected value 'x' for '--version' found; no more were expected",
        ),
        (["-q", "inspect", "a"], "unexpected argument 'a'"),
        (["a.caj", "-oa", "-ob"], "option '--output' was given more than once"),
        (["a.pdf"], "specify a distinct PDF output with -o"),
        ([], "expected INPUT or a command: convert, add-bookmarks, inspect, gui or web"),
        (["web", "--port", "abc"], "invalid port 'abc'"),
        (["web", "--port", "70000"], "port '70000' out of range 1..65535"),
        (["web", "--host"], "a value is required for '--host' but none was supplied"),
        (["gui", "--unknown"], "unrecognized option '--unknown'"),
        (["gui", "extra"], "unexpected argument 'extra'"),
    ],
)
def test_parse_reports_usage_errors_like_the_reference(args: list[str], message: str) -> None:
    with pytest.raises(UsageError) as caught:
        parse(args)
    assert caught.value.message == message


def test_usage_errors_exit_two_with_the_hint(capsys) -> None:
    assert main(["inspect"]) == EXIT_USAGE
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == (
        "caj2pdf: error: missing INPUT\nTry 'caj2pdf --help' for more information.\n"
    )
    assert main(["inspect", "a", "b"]) == EXIT_USAGE
    assert "unexpected argument 'b'" in capsys.readouterr().err
    # A long help or version flag with a value is a usage error, as clap reports.
    assert main(["inspect", "--help=x"]) == EXIT_USAGE
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == (
        "caj2pdf: error: unexpected value 'x' for '--help' found; no more were expected\n"
        "Try 'caj2pdf --help' for more information.\n"
    )
    assert main(["--version=x"]) == EXIT_USAGE
    assert "unexpected value 'x' for '--version'" in capsys.readouterr().err


def test_help_and_version_exit_zero(capsys) -> None:
    assert main(["inspect", "--help"]) == EXIT_SUCCESS
    captured = capsys.readouterr()
    assert captured.err == ""
    assert "caj2pdf inspect INPUT [--json] [--bookmarks] [--pages]" in captured.out
    assert "Print document metadata" in captured.out
    assert main(["--version"]) == EXIT_SUCCESS
    captured = capsys.readouterr()
    assert captured.out.startswith("caj2pdf-py ") and captured.out.endswith("\n")
    assert main(["--help"]) == EXIT_SUCCESS
    assert "inspect" in capsys.readouterr().out


def test_the_help_text_states_what_this_build_does(capsys) -> None:
    """The top-level help states the Stage 7 scope: PDF, CAJ, KDH, and HN/C8
    (image and native text pages) convert, and PDF/CAJ/KDH/HN/C8 metadata is read."""
    assert main(["--help"]) == EXIT_SUCCESS
    # The help wraps its lines; compare it with the line breaks removed.
    out = " ".join(capsys.readouterr().out.split())
    assert "converts PDF" in out
    assert "CAJ, KDH, and HN/C8 (image and native text pages with external OpenType fonts)" in out
    assert "--fonts DIR" in out
    assert (
        "reads the metadata of PDF, CAJ, KDH, HN and C8 documents and the outline of CAJ and "
        "HN-A documents" in out
    )
    assert "outlines of HN and C8" not in out
    assert "caj2pdf convert INPUT -o OUTPUT" in out
    assert "--allow-damaged" in out
    assert "--ttkn-response-file FILE" in out


def test_allow_damaged_flag_is_repeatable_and_rejects_value() -> None:
    cmd = parse(["convert", "in.caj", "-o", "out.pdf", "--allow-damaged", "--allow-damaged"])
    assert isinstance(cmd, ConvertCommand)
    assert cmd.allow_damaged is True
    with pytest.raises(UsageError):
        parse(["convert", "in.caj", "-o", "out.pdf", "--allow-damaged=true"])


def test_inspect_prints_text_and_json(tmp_path: Path, capsys, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    path = write(tmp_path, "input.hn", image_hn_with_bookmarks(2))
    assert main(["inspect", "input.hn", "--bookmarks"]) == EXIT_SUCCESS
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out == (
        "Format: HN\nVariant: HN-A\nConversion: experimental\nPages: 1\nOutline: yes\n"
        "Bookmarks: 2\n  - Root (page 1)\n    - Leaf (page 1)\n"
    )
    assert main(["inspect", "--json", "--bookmarks", str(path)]) == EXIT_SUCCESS
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out == (
        '{"schema_version":1,"format":"HN","variant":"HN-A","conversion_supported":true,'
        '"page_count":1,"has_outline":true,"bookmark_count":2,"bookmarks":['
        '{"title":"Root","page":1,"children":[{"title":"Leaf","page":1,"children":[]}]}],'
        '"outline_warnings":0}\n'
    )
    # Without --bookmarks the outline is counted but not listed.
    assert main(["inspect", str(path)]) == EXIT_SUCCESS
    captured = capsys.readouterr()
    assert captured.out.endswith("Bookmarks: 2\n")
    assert "- Root" not in captured.out
    assert main(["inspect", "--json", str(path)]) == EXIT_SUCCESS
    assert (
        '"bookmark_count":2,"outline_warnings":0}'
        in capsys.readouterr().out
    )


def _valid_minimal_pdf() -> bytes:
    buf = bytearray(b"%PDF-1.4\n")
    offs = []
    for num, body in (
        (1, b"<< /Type /Catalog /Pages 2 0 R >>"),
        (2, b"<< /Type /Pages /Count 1 /Kids [3 0 R] /MediaBox [0 0 100 100] >>"),
        (3, b"<< /Type /Page /Parent 2 0 R >>"),
    ):
        offs.append(len(buf))
        buf.extend(f"{num} 0 obj\n".encode("ascii") + body + b"\nendobj\n")
    xref_at = len(buf)
    buf.extend(b"xref\n0 4\n0000000000 65535 f \n")
    for off in offs:
        buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.extend(f"trailer\n<< /Size 4 /Root 1 0 R >>\nstartxref\n{xref_at}\n%%EOF\n".encode("ascii"))
    return bytes(buf)


def _valid_minimal_kdh() -> bytes:
    from caj2pdf_py.core.kdh import HEADER_SIGNATURE, PDF_START, xor_bytes

    header = bytearray(PDF_START)
    header[: len(HEADER_SIGNATURE)] = HEADER_SIGNATURE
    header[0x28:0x2C] = b"\x00\x00\x02\x00"
    return bytes(header) + xor_bytes(0, _valid_minimal_pdf())


def test_inspect_reports_every_recognized_format(tmp_path: Path, capsys) -> None:
    write(tmp_path, "doc.pdf", _valid_minimal_pdf())
    write(tmp_path, "doc.kdh", _valid_minimal_kdh())
    write(tmp_path, "doc.c8", image_c8())
    write(tmp_path, "doc.hn", hn_b(2))
    write(tmp_path, "doc.teb", b"TEB" + bytes(64))
    write(tmp_path, "doc.caa", CAA_DESCRIPTOR)
    common = '"conversion_supported":'
    for name, expected in [
        (
            "doc.caa",
            '{"schema_version":1,"format":"CAA","variant":null,'
            f'{common}false,"page_count":null,"has_outline":null,"bookmark_count":null,'
            '"bookmarks":null,"outline_warnings":null,"unsupported_reason":"target-descriptor"}',
        ),
        (
            "doc.pdf",
            '{"schema_version":1,"format":"PDF","variant":null,'
            f'{common}true,"page_count":1,"has_outline":false,"bookmark_count":null,'
            '"bookmarks":null,"outline_warnings":null}',
        ),
        (
            "doc.kdh",
            '{"schema_version":1,"format":"KDH","variant":null,'
            f'{common}true,"page_count":1,"has_outline":false,"bookmark_count":null,'
            '"bookmarks":null,"outline_warnings":null}',
        ),
        (
            "doc.c8",
            '{"schema_version":1,"format":"C8","variant":"C8",'
            f'{common}true,"page_count":1,"has_outline":null,"bookmark_count":null,'
            '"bookmarks":null,"outline_warnings":null}',
        ),
        (
            "doc.hn",
            '{"schema_version":1,"format":"HN","variant":"HN-B",'
            f'{common}true,"page_count":2,"has_outline":null,"bookmark_count":null,'
            '"bookmarks":null,"outline_warnings":null}',
        ),
        (
            "doc.teb",
            '{"schema_version":1,"format":"TEB","variant":null,'
            f'{common}false,"page_count":null,"has_outline":null,"bookmark_count":null,'
            '"bookmarks":null,"outline_warnings":null,"unsupported_reason":"not-implemented"}',
        ),
    ]:
        assert main(["inspect", "--json", "--bookmarks", str(tmp_path / name)]) == EXIT_SUCCESS
        captured = capsys.readouterr()
        assert captured.err == ""
        assert captured.out == expected + "\n", name
    assert main(["inspect", str(tmp_path / "doc.hn")]) == EXIT_SUCCESS
    captured = capsys.readouterr()
    assert captured.out == (
        "Format: HN\nVariant: HN-B\nConversion: experimental\nPages: 2\nOutline: unknown\n"
    )
    assert main(["inspect", str(tmp_path / "doc.caa")]) == EXIT_SUCCESS
    assert "target descriptor; obtain the referenced document" in capsys.readouterr().out


def test_inspect_failures_exit_one(tmp_path: Path, capsys, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    write(tmp_path, "empty", b"")
    write(tmp_path, "bad.hn", b"HN")
    write(tmp_path, "unknown", b"\x00\x01\x02\x03")
    (tmp_path / "dir").mkdir()
    for name, message in [
        ("empty", "cannot inspect 'empty': input is empty"),
        ("bad.hn", "truncated HN/C8 at byte 0: signature: expected 4 bytes, available 2"),
        ("unknown", "unrecognized input format"),
        ("missing", "cannot read 'missing': "),
        ("dir", "'dir' is a directory"),
    ]:
        assert main(["inspect", name]) == EXIT_FAILURE, name
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err.startswith("caj2pdf: error: "), name
        assert message in captured.err, name
        assert captured.err.count("\n") == 1
    assert main(["inspect", "missing"]) == EXIT_FAILURE
    assert "No such file or directory" in capsys.readouterr().err


def test_an_unrecognized_input_is_refused_after_detection(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    monkeypatch.chdir(tmp_path)
    path = write(tmp_path, "late.pdf", b" " * 1020 + b"%PDF-1.4\n")
    del path
    assert main(["inspect", "late.pdf"]) == EXIT_FAILURE
    captured = capsys.readouterr()
    assert captured.err == "caj2pdf: error: cannot inspect 'late.pdf': unrecognized input format\n"
    # A cancelled operation fails before the family is known.
    stdout, stderr = io.BytesIO(), io.BytesIO()
    assert run(InspectCommand("late.pdf"), io.BytesIO(), stdout, stderr, CancelAfter(0)) == 1
    assert stdout.getvalue() == b""
    assert stderr.getvalue() == b"caj2pdf: error: cannot inspect 'late.pdf': operation cancelled\n"


def test_a_cancelled_operation_fails_with_status_one(tmp_path: Path) -> None:
    path = write(tmp_path, "input.hn", image_hn_with_bookmarks(1))
    stdout, stderr = io.BytesIO(), io.BytesIO()
    code = run(InspectCommand(str(path)), io.BytesIO(), stdout, stderr, CancelAfter(0))
    assert code == EXIT_FAILURE and stdout.getvalue() == b""
    assert stderr.getvalue() == (
        f"caj2pdf: error: cannot inspect '{path}': operation cancelled\n".encode()
    )


def test_inspect_reads_standard_input(capsys, monkeypatch) -> None:
    monkeypatch.setattr(sys, "stdin", type("Stdin", (), {"buffer": io.BytesIO(hn_b(1))})())
    assert main(["inspect", "--json", "-"]) == EXIT_SUCCESS
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out == (
        '{"schema_version":1,"format":"HN","variant":"HN-B","conversion_supported":true,'
        '"page_count":1,"has_outline":null,"bookmark_count":null,"outline_warnings":null}\n'
    )
    monkeypatch.setattr(sys, "stdin", type("Stdin", (), {"buffer": io.BytesIO(b"\x00")})())
    assert main(["inspect", "-"]) == EXIT_FAILURE
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == (
        "caj2pdf: error: cannot inspect standard input: unrecognized input format\n"
    )


def test_standard_input_beyond_the_limit_is_refused(monkeypatch) -> None:
    monkeypatch.setattr(sys, "stdin", type("Stdin", (), {"buffer": io.BytesIO(b"x" * 20)})())
    real_limits = Limits

    def small_limits() -> Limits:
        return real_limits(max_input_bytes=10)

    monkeypatch.setattr("caj2pdf_py.cli.Limits", small_limits)
    stdout, stderr = io.BytesIO(), io.BytesIO()
    code = run(InspectCommand("-"), sys.stdin.buffer, stdout, stderr, CancelAfter(99))
    assert code == EXIT_FAILURE and stdout.getvalue() == b""
    assert stderr.getvalue() == (
        b"caj2pdf: error: standard input exceeds the 10-byte input limit\n"
    )
    # A file larger than the input limit is refused by the container reader.
    monkeypatch.setattr(sys, "stdin", type("Stdin", (), {"buffer": io.BytesIO(b"")})())
    stdout, stderr = io.BytesIO(), io.BytesIO()
    path = Path(__file__)
    code = run(InspectCommand(str(path)), sys.stdin.buffer, stdout, stderr, CancelAfter(99))
    assert code == EXIT_FAILURE
    assert b"input bytes limit exceeded" in stderr.getvalue()


def test_pages_reports_the_structure(tmp_path: Path, capsys) -> None:
    path = write(tmp_path, "input.hn", image_hn_with_bookmarks(1))
    assert main(["inspect", "--pages", str(path)]) == EXIT_SUCCESS
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out.endswith(
        f"Page index: {0x15C + 308}+20 (20-byte rows)\nNative mode: unknown\n"
        "Native origin: unknown\nPage size: 100 200\nApplication info: none\n"
        f"Page 1: text {0x15C + 308 + 20}+32, images [type 0 at {0x15C + 308 + 64}+49], "
        "framing raw (2 records)\n"
    )
    assert main(["inspect", "--pages", "--json", str(path)]) == EXIT_SUCCESS
    captured = capsys.readouterr()
    assert captured.out.endswith(
        f'"structure":{{"page_index_offset":{0x15C + 308},"page_index_length":20,'
        '"page_row_bytes":20,"native_mode":null,"native_origin":null,'
        '"page_size":[100,200],"application_info":null},"pages":['
        f'{{"page":1,"text_offset":{0x15C + 308 + 20},"text_length":32,"image_count":1,'
        f'"images":[{{"type":0,"offset":{0x15C + 308 + 64},"length":49}}],'
        '"text_framing":"raw","text_records":2,"text_decoded_length":null,'
        '"text_error":null,"error":null}]}\n'
    )
    teb = write(tmp_path, "doc.teb", b"TEB" + bytes(64))
    assert main(["inspect", "--pages", str(teb)]) == EXIT_SUCCESS
    assert capsys.readouterr().out.endswith("Page structure: not available for TEB input\n")
    assert main(["inspect", "--pages", "--json", str(teb)]) == EXIT_SUCCESS
    assert capsys.readouterr().out.endswith(
        ',"unsupported_reason":"not-implemented","structure":null,"pages":null}\n'
    )


def test_outline_defects_are_warnings_on_stderr(tmp_path: Path, capsys) -> None:
    # Root, Leaf (level 4: skips a parent), Leaf (page 9 of 1: skipped).
    defective = bytearray(image_hn_with_bookmarks(3))
    put_u32(defective, 0x15C + 308 + 304, 4)
    defective[0x15C + 616 + 280] = ord("9")
    path = write(tmp_path, "bad.hn", bytes(defective))
    warnings = (
        "caj2pdf: warning: re-parented HN-A bookmark at byte 960: level skips a parent\n"
        "caj2pdf: warning: skipped HN-A bookmark at byte 1244: "
        "destination is outside source pages\n"
    )
    assert main(["inspect", "--json", "--bookmarks", str(path)]) == EXIT_SUCCESS
    captured = capsys.readouterr()
    assert captured.err == warnings
    assert captured.out.endswith(
        '"has_outline":true,"bookmark_count":2,"bookmarks":[{"title":"Root","page":1,'
        '"children":[{"title":"Leaf","page":1,"children":[]}]}],"outline_warnings":2}\n'
    )
    assert main(["inspect", str(path)]) == EXIT_SUCCESS
    captured = capsys.readouterr()
    assert captured.err == warnings
    assert captured.out.endswith("Bookmarks: 2\nOutline warnings: 2\n")
    clean = write(tmp_path, "clean.hn", image_hn_with_bookmarks(2))
    assert main(["inspect", "--json", str(clean)]) == EXIT_SUCCESS
    captured = capsys.readouterr()
    assert captured.err == "" and captured.out.endswith(
        '"bookmark_count":2,"outline_warnings":0}\n'
    )


def test_c8_application_info_is_reported_or_warned_about(tmp_path: Path, capsys) -> None:
    start = len(image_c8())
    xml = (
        b"<Package><Note-Package><NoteItems><Item/></NoteItems></Note-Package>"
        b"<FileProperty-Package><DOI>INVENTED:1</DOI><DURL>http://example.invalid/x</DURL>"
        b"</FileProperty-Package></Package>"
    )
    write(tmp_path, "plain.c8", image_c8())
    write(tmp_path, "info.c8", image_c8(application_info(start, xml, len(xml))))
    write(tmp_path, "broken.c8", image_c8(application_info(start, xml, len(xml) + 1)))
    assert main(["inspect", "--json", str(tmp_path / "info.c8")]) == EXIT_SUCCESS
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out.endswith(
        ',"application_info":{"doi":"INVENTED:1","url":"http://example.invalid/x",'
        '"note_count":1}}\n'
    )
    assert main(["inspect", str(tmp_path / "info.c8")]) == EXIT_SUCCESS
    assert capsys.readouterr().out.endswith(
        "DOI: INVENTED:1\nURL: http://example.invalid/x\nNotes: 1\n"
    )
    warning = (
        f"caj2pdf: warning: ignored C8 application-info package at byte "
        f"{start + 8 + len(xml) + 11}: application-info zlib stream: "
        "stream ends before the declared lengths\n"
    )
    assert main(["inspect", "--json", str(tmp_path / "broken.c8")]) == EXIT_SUCCESS
    captured = capsys.readouterr()
    assert captured.err == warning
    assert "application_info" not in captured.out
    assert main(["inspect", "--json", str(tmp_path / "plain.c8")]) == EXIT_SUCCESS
    captured = capsys.readouterr()
    assert captured.err == "" and "application_info" not in captured.out


class Failing:
    """A standard output that accepts `remaining` bytes, then fails."""

    def __init__(self, remaining: int) -> None:
        self.remaining = remaining
        self.accepted = bytearray()

    def write(self, data: bytes, /) -> int:
        if self.remaining == 0:
            raise OSError(32, "Broken pipe")
        accepted = min(len(data), self.remaining)
        self.remaining -= accepted
        self.accepted += data[:accepted]
        return accepted


def test_a_failed_standard_output_is_reported(tmp_path: Path) -> None:
    path = write(tmp_path, "input.hn", image_hn_with_bookmarks(1))
    report = (
        "Format: HN\nVariant: HN-A\nConversion: experimental\nPages: 1\nOutline: yes\n"
        "Bookmarks: 1\n"
    )
    for remaining in range(len(report.encode())):
        stdout, stderr = Failing(remaining), io.BytesIO()
        code = run(InspectCommand(str(path)), io.BytesIO(), stdout, stderr, CancelAfter(99))
        assert code == EXIT_FAILURE, remaining
        assert stderr.getvalue() == (
            b"caj2pdf: error: cannot write standard output: Broken pipe (os error 32)\n"
        ), remaining

    stdout, stderr = Failing(10_000), io.BytesIO()
    assert run(InspectCommand(str(path)), io.BytesIO(), stdout, stderr, CancelAfter(99)) == 0


def test_a_failed_page_report_write_is_a_standard_output_failure(tmp_path: Path) -> None:
    """A standard output that fails inside the per-page report is reported as
    `cannot write standard output`, not as the inspection error that carries the
    failure (document.rs:217-219): the kept write error comes first."""
    path = write(tmp_path, "input.hn", image_hn_with_bookmarks(1))
    for json in (False, True):
        whole = io.BytesIO()
        assert (
            run(
                InspectCommand(str(path), pages=True, json=json),
                io.BytesIO(),
                whole,
                io.BytesIO(),
                CancelAfter(99),
            )
            == EXIT_SUCCESS
        )
        report = whole.getvalue()
        # The per-page report follows the document report; both are cut short.
        pages_start = report.index(b'"pages":[' if json else b"Page 1:")
        assert 0 < pages_start < len(report)
        for remaining in range(len(report)):
            stdout, stderr = Failing(remaining), io.BytesIO()
            code = run(
                InspectCommand(str(path), pages=True, json=json),
                io.BytesIO(),
                stdout,
                stderr,
                CancelAfter(99),
            )
            assert code == EXIT_FAILURE, (json, remaining)
            assert stderr.getvalue() == (
                b"caj2pdf: error: cannot write standard output: Broken pipe (os error 32)\n"
            ), (json, remaining)
            assert stdout.accepted == report[:remaining], (json, remaining)


@pytest.mark.parametrize("json", [False, True])
def test_an_input_that_shrinks_during_the_page_report_is_an_inspection_error(
    tmp_path: Path, monkeypatch, json: bool
) -> None:
    """The per-page report takes the input's size anew, as `write_pages` builds a new
    source (cli/tests.rs:1243-1271).  A two-page HN-B file truncated to one page
    row after the document report is refused by the container reader with exit
    status 1; against the stale size, page 2 would be reported and the status 0."""
    path = write(tmp_path, "two.hn", hn_b(2))

    def shrinking(source, limits, cancellation, options=None):
        """Inspect, then truncate the file to one page row before the page report."""
        info = inspect(source, limits, cancellation, options)
        with open(path, "r+b") as handle:
            handle.truncate(0xD8 + 20)
        return info

    monkeypatch.setattr("caj2pdf_py.cli.inspect", shrinking)
    stdout, stderr = io.BytesIO(), io.BytesIO()
    code = run(
        InspectCommand(str(path), pages=True, json=json),
        io.BytesIO(),
        stdout,
        stderr,
        CancelAfter(99),
    )
    assert code == EXIT_FAILURE
    assert stderr.getvalue() == (
        f"caj2pdf: error: cannot inspect '{path}': truncated HN/C8 HN-B at byte 216: "
        "page index: expected 40 bytes, available 20\n"
    ).encode()
    # The document report was written before the refusal; no page follows it,
    # so the report on standard output is incomplete, as the reference's is.
    written = stdout.getvalue()
    if json:
        assert written.endswith(b',"pages":[')
    else:
        assert written.endswith(b"Application info: none\n")
    assert b'"page":1' not in written and b"page row" not in written


def test_the_module_entry_point_writes_utf8_bytes(tmp_path: Path) -> None:
    # "中文" in GB18030: the title must come out as UTF-8 whatever the console is.
    data = bytearray(image_hn_with_bookmarks(1))
    data[0x15C : 0x15C + 4] = b"\xd6\xd0\xce\xc4"
    path = write(tmp_path, "input.hn", bytes(data))
    completed = subprocess.run(
        [sys.executable, "-m", "caj2pdf_py", "inspect", "--json", "--bookmarks", str(path)],
        capture_output=True,
        check=False,
    )
    assert completed.returncode == EXIT_SUCCESS, completed.stderr
    assert completed.stderr == b""
    assert (
        completed.stdout
        == (
            '{"schema_version":1,"format":"HN","variant":"HN-A","conversion_supported":true,'
            '"page_count":1,"has_outline":true,"bookmark_count":1,'
            '"bookmarks":[{"title":"中文","page":1,"children":[]}],'
            '"outline_warnings":0}\n'
        ).encode()
    )
    completed = subprocess.run(
        [sys.executable, "-m", "caj2pdf_py", "inspect", str(tmp_path / "missing.caj")],
        capture_output=True,
        check=False,
    )
    assert completed.returncode == EXIT_FAILURE
    assert completed.stdout == b""
    assert completed.stderr.startswith(b"caj2pdf: error: cannot read '")
    completed = subprocess.run(
        [sys.executable, "-m", "caj2pdf_py", "inspect"], capture_output=True, check=False
    )
    assert completed.returncode == EXIT_USAGE
    assert completed.stderr.endswith(b"Try 'caj2pdf --help' for more information.\n")


def test_variant_names_match_the_reference() -> None:
    assert Variant.HN_A.as_str() == "HN-A" and InputFormat.HN.name == "HN"


def test_parse_gui_and_web_subcommands(monkeypatch: pytest.MonkeyPatch) -> None:
    assert parse(["gui"]) == GuiCommand(data_dir=None)
    assert parse(["gui", "--data-dir", "/tmp/caj"]) == GuiCommand(data_dir="/tmp/caj")
    assert parse(["gui", "--data-dir=/tmp/caj"]) == GuiCommand(data_dir="/tmp/caj")
    assert isinstance(parse(["gui", "--help"]), Help)
    assert isinstance(parse(["gui", "--version"]), Version)

    assert parse(["web"]) == WebCommand()
    assert parse(
        [
            "web",
            "--host",
            "0.0.0.0",
            "--port=9000",
            "--no-open",
            "--data-dir",
            "d",
            "--password",
            "s",
        ]
    ) == WebCommand(
        host="0.0.0.0",
        port=9000,
        open_browser=False,
        data_dir="d",
        password="s",
    )
    assert isinstance(parse(["web", "--help"]), Help)
    assert isinstance(parse(["web", "--version"]), Version)

    # Windowed mode (`pythonw.exe`) sets sys.stdout / sys.stderr to None.
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    assert main(["--version"]) == EXIT_SUCCESS


def test_parse_convert_subcommand_and_errors() -> None:
    assert parse(["convert", "in.caj", "-o", "out.pdf"]) == ConvertCommand(
        input="in.caj", output="out.pdf", bookmarks=True, force=False
    )
    assert parse(
        ["convert", "--output=out.pdf", "--no-bookmarks", "-f", "--", "-in.caj"]
    ) == ConvertCommand(input="-in.caj", output="out.pdf", bookmarks=False, force=True)
    assert parse(["convert", "-", "-o", "out.pdf", "--force"]) == ConvertCommand(
        input="-", output="out.pdf", bookmarks=True, force=True
    )
    assert isinstance(parse(["convert", "--help"]), Help)
    assert isinstance(parse(["convert", "--version"]), Version)

    for bad_args, expected_msg in [
        (["convert"], "missing INPUT"),
        (["convert", "in.caj"], "missing --output FILE"),
        (["convert", "", "-o", "out.pdf"], "empty path argument"),
        (["convert", "in.caj", "-o", ""], "empty path argument"),
        (["convert", "in.caj", "-o"], "a value is required for '-o' but none was supplied"),
        (["convert", "in.caj", "extra", "-o", "out.pdf"], "unexpected argument 'extra'"),
        (["convert", "in.caj", "-o", "out.pdf", "--bogus"], "unrecognized option '--bogus'"),
        (
            ["convert", "in.caj", "-o", "out.pdf", "--no-bookmarks=1"],
            "unexpected value '1' for '--no-bookmarks' found; no more were expected",
        ),
    ]:
        with pytest.raises(UsageError) as caught:
            parse(bad_args)
        assert caught.value.message == expected_msg


def test_convert_command_end_to_end_and_overwrite_guards(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    import pypdf
    from test_hnc8_placement_compose import (
        _build_hna_container,
        _build_hnb_container,
        _minimal_jpeg,
        _raw_tagged_text,
    )

    page_text = _raw_tagged_text([(0, 0, 742, 742)])
    hna_bytes = _build_hna_container(
        [(page_text, [(2, _minimal_jpeg(8, 8))])],
        header_size=(742, 742),
        bookmarks=[("Chapter 1", 1, 1), ("Section 1.1", 1, 2)],
    )
    src = write(tmp_path, "sample.hn", hna_bytes)
    out = tmp_path / "result.pdf"

    # Normal conversion preserves bookmarks and leaves no temp files.
    assert main(["convert", str(src), "-o", str(out)]) == EXIT_SUCCESS
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == ""
    assert out.is_file()
    reader = pypdf.PdfReader(str(out))
    assert len(reader.pages) == 1
    assert len(reader.outline) == 2  # [Chapter 1, [Section 1.1]]
    assert list(tmp_path.glob("*.tmp")) == []

    # Default refuses to overwrite an existing file.
    original_bytes = out.read_bytes()
    assert main(["convert", str(src), "-o", str(out)]) == EXIT_FAILURE
    assert "already exists" in capsys.readouterr().err
    assert out.read_bytes() == original_bytes
    assert list(tmp_path.glob("*.tmp")) == []

    # `--force --no-bookmarks` replaces the file and drops the outline.
    assert main(["convert", str(src), "-o", str(out), "--force", "--no-bookmarks"]) == EXIT_SUCCESS
    assert capsys.readouterr().err == ""
    reader_no_bm = pypdf.PdfReader(str(out))
    assert len(reader_no_bm.pages) == 1
    assert reader_no_bm.outline == []
    assert list(tmp_path.glob("*.tmp")) == []

    # Same-file overwrite is refused even with `--force`.
    assert main(["convert", str(src), "-o", str(src), "--force"]) == EXIT_FAILURE
    assert "same file" in capsys.readouterr().err
    assert src.read_bytes() == hna_bytes

    # Standard input (`-`) works cleanly.
    stdin_out = tmp_path / "from_stdin.pdf"
    monkeypatch.setattr(sys, "stdin", type("Stdin", (), {"buffer": io.BytesIO(hna_bytes)})())
    assert main(["convert", "-", "-o", str(stdin_out)]) == EXIT_SUCCESS
    assert len(pypdf.PdfReader(str(stdin_out)).pages) == 1

    # Unsupported native-text HN-B fails cleanly without creating output or temp files.
    hnb = write(tmp_path, "native.hn", _build_hnb_container([[]]))
    bad_out = tmp_path / "should_not_exist.pdf"
    assert main(["convert", str(hnb), "-o", str(bad_out)]) == EXIT_FAILURE
    assert "cannot convert" in capsys.readouterr().err
    assert not bad_out.exists()
    assert list(tmp_path.glob("*.tmp")) == []


def _binary_main(args, *, stdout, stdin=None):
    from caj2pdf_py.core.iosrc import NEVER_CANCEL

    return run(parse(args), stdin, stdout, io.BytesIO(), NEVER_CANCEL)


@pytest.mark.parametrize(
    ("args", "reason"),
    [
        (["src"], "add-bookmarks requires SOURCE_CAJ and INPUT_PDF"),
        (["src", "pdf", "extra"], "unexpected argument 'extra'"),
        (["src", "pdf"], "add-bookmarks requires -o OUTPUT_PDF"),
        (["-", "-", "-o", "out"], "only one input can be read from standard input"),
    ],
)
def test_bookmark_usage_contract(args: list[str], reason: str) -> None:
    with pytest.raises(UsageError) as err:
        parse(["add-bookmarks", *args])
    assert err.value.message == reason


def test_compact_options_only_apply_in_option_position() -> None:
    for flag in ("-V", "--version"):
        assert isinstance(parse(["add-bookmarks", flag]), Version)
    assert parse(["-qfo=out.pdf", "src"]) == parse(["src", "-f", "--quiet", "-oout.pdf"])
    assert parse(["-fq", "src", "-o", "-qf"]) == ConvertCommand(
        "src", "-qf", force=True, quiet=True
    )
    assert parse(["-oout.pdf", "--", "-qf"]) == ConvertCommand("-qf", "out.pdf")
    assert parse(["add-bookmarks", "a", "b", "-foout"]) == parse(
        ["add-bookmarks", "a", "b", "--force", "-o", "out"]
    )
    with pytest.raises(UsageError):
        parse(["-qfx", "src"])
    with pytest.raises(UsageError):
        parse(["add-bookmarks", "a", "b", "-qfoout"])


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        (CAA_DESCRIPTOR, b"obtain the referenced document and convert that file"),
        (b"TEB" + bytes(64), b"TEB input is recognized, but TEB conversion is not supported"),
        (b"not a document", b"unrecognized input format"),
    ],
)
def test_conversion_format_advice_preserves_existing_output(
    tmp_path: Path, payload: bytes, message: bytes
) -> None:
    from caj2pdf_py.core.iosrc import NEVER_CANCEL

    src = write(tmp_path, "input.bin", payload)
    out = write(tmp_path, "old.pdf", b"old data")
    err = io.BytesIO()
    command = parse(["-qfo", str(out), str(src)])
    assert run(command, None, io.BytesIO(), err, NEVER_CANCEL) == EXIT_FAILURE
    assert message in err.getvalue()
    assert src.read_bytes() == payload
    assert out.read_bytes() == b"old data"
    assert not list(tmp_path.glob("*.tmp"))


def test_terminal_progress_keeps_binary_output_and_errors_separate(tmp_path: Path) -> None:
    from pypdf import PdfWriter

    from caj2pdf_py.core.iosrc import NEVER_CANCEL

    class Terminal(io.BytesIO):
        def isatty(self) -> bool:
            return True

    class BrokenTerminal(Terminal):
        def write(self, data: bytes) -> int:
            raise BrokenPipeError

    buf = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    writer.write(buf)
    src = write(tmp_path, "source.pdf", buf.getvalue())
    for stderr, flags in [
        (Terminal(), []),
        (Terminal(), ["-q"]),
        (io.BytesIO(), []),
        (BrokenTerminal(), []),
    ]:
        stdout = io.BytesIO()
        cmd = parse([str(src), "-o-", *flags])
        assert run(cmd, None, stdout, stderr, NEVER_CANCEL) == EXIT_SUCCESS
        assert stdout.getvalue() == buf.getvalue()
        if type(stderr) is Terminal and not flags:
            assert b"\rcaj2pdf: reading input " in stderr.getvalue()
            assert stderr.getvalue().endswith(b"\r" + b" " * 30 + b"\r")
        else:
            assert stderr.getvalue() == b""
    for option in ("-fo", "-qfo"):
        stderr = Terminal()
        cmd = parse([str(src), option, str(src)])
        assert run(cmd, None, io.BytesIO(), stderr, NEVER_CANCEL) == EXIT_FAILURE
        assert b"same file" in stderr.getvalue()
    assert src.read_bytes() == buf.getvalue()
    assert not list(tmp_path.glob("*.tmp"))


def test_implicit_and_binary_output(tmp_path: Path) -> None:
    from pypdf import PdfWriter

    assert parse(["a.caj"]) == parse(["convert", "a.caj", "-o", "a.pdf"])
    assert parse(["-q", "a.caj", "-ox.pdf"]) == parse(["a.caj", "-o=x.pdf", "--quiet"])
    buf = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    writer.write(buf)
    original = write(tmp_path, "source.pdf", buf.getvalue())
    dest = io.BytesIO()
    assert _binary_main([str(original), "-o-"], stdout=dest) == EXIT_SUCCESS
    assert dest.getvalue() == original.read_bytes()
    with original.open("r+b") as out:
        assert _binary_main([str(original), "-o-"], stdout=out) == EXIT_FAILURE
    assert original.read_bytes() == buf.getvalue()
    broken = write(tmp_path, "broken", b"bad")
    assert _binary_main([str(broken), "-o-"], stdout=dest) == EXIT_FAILURE
    with original.open("rb") as stream:
        args = ["-", "-o", str(original), "--force"]
        assert _binary_main(args, stdin=stream, stdout=io.BytesIO()) == EXIT_FAILURE
    assert original.read_bytes() == buf.getvalue()
    assert dest.getvalue() == original.read_bytes()


def test_add_bookmarks_and_atomic_publication(tmp_path: Path, monkeypatch) -> None:
    from pypdf import PdfReader, PdfWriter
    from test_caj_convert import _build_caj

    from caj2pdf_py import cli

    buf = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    writer.write(buf)
    pdf = write(tmp_path, "source.pdf", buf.getvalue())
    raw = _build_caj([(1, b"page")], [("章节", 1, 1)])
    caj = write(tmp_path, "source.caj", raw)
    output = tmp_path / "result.pdf"
    args = ["add-bookmarks", str(caj), str(pdf), "-o"]
    for path in (pdf, caj):
        assert main([*args, str(path), "--force"]) == EXIT_FAILURE
    assert pdf.read_bytes() == buf.getvalue() and caj.read_bytes() == raw
    assert main([*args, str(output)]) == EXIT_SUCCESS
    reader = PdfReader(io.BytesIO(output.read_bytes()))
    assert reader.outline[0].title == "章节"
    assert reader.get_destination_page_number(reader.outline[0]) == 0
    assert _binary_main([*args[:2], str(output), "-o", "-"], stdout=io.BytesIO()) == EXIT_FAILURE
    contender = tmp_path / "new.pdf"
    commit = cli.commit_temp_file

    def race(stage, target, *, allow_overwrite):
        target.write_bytes(b"another writer")
        commit(stage, target, allow_overwrite=allow_overwrite)

    monkeypatch.setattr(cli, "commit_temp_file", race)
    assert main([*args, str(contender)]) == EXIT_FAILURE
    assert contender.read_bytes() == b"another writer"
    assert not list(tmp_path.glob("*.caj2pdf.tmp"))


def test_add_bookmarks_standard_streams_and_bad_page(tmp_path: Path) -> None:
    from pypdf import PdfReader, PdfWriter
    from test_caj_convert import _build_caj

    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    pdf = tmp_path / "one.pdf"
    writer.write(str(pdf))
    args = ["add-bookmarks", "-", str(pdf), "-o", "-"]
    dest = io.BytesIO()
    rows = [(1, b"p1"), (2, b"p2")]
    for outline in ([], [("overflow", 2, 1)]):
        source = io.BytesIO(_build_caj(rows, outline))
        assert _binary_main(args, stdin=source, stdout=dest) == EXIT_FAILURE
        assert dest.getvalue() == b""
    source = io.BytesIO(_build_caj(rows[:1], [("chapter", 1, 1)]))
    assert _binary_main(args, stdin=source, stdout=dest) == EXIT_SUCCESS
    assert PdfReader(dest).outline[0].title == "chapter"
    with pytest.raises(UsageError):
        parse(["add-bookmarks", "-", "-", "-o", "-"])

    class Terminal(io.BytesIO):
        def isatty(self) -> bool:
            return True

    terminal = Terminal()
    assert _binary_main([str(pdf), "-o-"], stdout=terminal) == EXIT_FAILURE
    assert not terminal.getvalue()
