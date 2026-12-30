"""Unit tests for external font loading, CLI font flags, warnings, and batch wiring."""

from __future__ import annotations

import io
import os
import struct
from pathlib import Path

import pypdf
import pytest
from _font_fixture import (
    collection_font,
    drawing_font,
    entry_offset,
    finish_checksums,
    get32,
    put32,
)

from caj2pdf_py.batch.engine import default_converter
from caj2pdf_py.batch.models import Job
from caj2pdf_py.cli import (
    EXIT_FAILURE,
    EXIT_SUCCESS,
    ConvertCommand,
    UsageError,
    parse,
    run,
)
from caj2pdf_py.core.error import MalformedError, UnsupportedFormatError
from caj2pdf_py.core.hnc8.compose_native import C8FontSource, C8FontSources, convert_c8_native_pdf
from caj2pdf_py.core.hnc8.native_glyphs import NativeFontGlyphAlias, validate_aliases
from caj2pdf_py.core.hnc8.native_page import C8PageFonts
from caj2pdf_py.core.hnc8.placement import _round_half_away_pos
from caj2pdf_py.core.iosrc import NEVER_CANCEL, BytesSource
from caj2pdf_py.core.limits import Limits
from caj2pdf_py.core.pdf import FontEmbedding
from caj2pdf_py.core.pdf.document_text import _format_f32_decimal, _format_utf16be_hex
from caj2pdf_py.fonts import (
    FontLoadError,
    font_source_issue,
    open_fonts_from_dir,
    parse_bmp_char,
    parse_font_identity,
    parse_font_path_and_face,
)


def test_font_path_feedback_distinguishes_missing_roles_and_invalid_packs(tmp_path: Path) -> None:
    empty = tmp_path / "not-yet-created"
    assert "不存在" in font_source_issue(empty)
    empty.mkdir()
    assert "cjk.* 和 latin.*" in font_source_issue(empty)
    (empty / "cjk.ttf").write_bytes(bytes(drawing_font()))
    assert "缺少 latin.*" in font_source_issue(empty)
    (empty / "latin.ttf").write_bytes(bytes(drawing_font()))
    assert font_source_issue(empty) is None
    assert "字体包" in font_source_issue(empty / "cjk.ttf")
    (tmp_path / "HGSS_CNKI.TTF").write_bytes(b"partial")
    assert "CAJViewer 字体目录缺少" in font_source_issue(tmp_path)


@pytest.mark.parametrize("role", ["cjk", "latin"])
def test_damaged_role_font_is_retryable_and_not_reported_as_document_damage(
    tmp_path: Path, role: str
) -> None:
    from caj2pdf_py.batch import BatchEngine, BatchSettings, ConflictPolicy, JobStatus

    records = struct.pack("<HHHHHHHH", 0x8001, 500, 0x8002, 0x10A5, 300, 0xD6D0, 0x8004, 0)
    original = _make_native_doc(b"C8", records)
    source = tmp_path / "sample.c8"
    source.write_bytes(original)
    target = tmp_path / "sample.pdf"
    target.write_bytes(b"keep existing result")
    fonts = tmp_path / "fonts"
    fonts.mkdir()
    for name in ("cjk", "latin"):
        (fonts / f"{name}.ttf").write_bytes(bytes(drawing_font()))
    broken = fonts / f"{role}.ttf"
    broken.write_bytes(b"invalid")
    command = parse(["convert", str(source), "-o", str(target), "--fonts", str(fonts), "--force"])
    errors = io.BytesIO()
    assert run(command, None, io.BytesIO(), errors, NEVER_CANCEL) == EXIT_FAILURE
    assert f"external {role} font" in errors.getvalue().decode()
    with BatchEngine(tmp_path / "data") as engine:
        engine.update_settings(
            BatchSettings(font_dir=str(fonts), conflict_policy=ConflictPolicy.OVERWRITE)
        )
        item = engine.enqueue_files([source])[0]
        engine.start()
        assert engine.wait_idle(15)
        failed = engine.get_job(item.id)
        assert failed.status == JobStatus.FAILED
        assert f"无法读取 {role} 字体" in failed.error_message
        assert "重试" in failed.error_message and str(fonts) not in failed.error_message
        assert target.read_bytes() == b"keep existing result"
        broken.write_bytes(bytes(drawing_font()))
        assert engine.retry_job(item.id)
        assert engine.wait_idle(15)
        assert engine.get_job(item.id).status == JobStatus.COMPLETED
        assert "中" in pypdf.PdfReader(target).pages[0].extract_text()
        assert source.read_bytes() == original
        assert not list(tmp_path.glob("*.tmp"))


def _make_native_doc(variant: bytes, recs: bytes, *, compact: bool = False) -> bytes:
    if variant == b"C8":
        count_off, index_start, row_size = 0x08, 0x50, 20
        hdr = bytearray(index_start)
        hdr[0:4] = b"\xc8\x00\x00\x00"
    else:
        count_off, index_start = 0x90, 0xD8
        row_size = 12 if compact else 20
        hdr = bytearray(index_start)
        hdr[0:8] = b"HN\x00\x00\xc8\x00\x00\x00"
        struct.pack_into("<I", hdr, 0x88, 0 if compact else 1)
    struct.pack_into("<II", hdr, count_off, 1, 2)
    struct.pack_into("<HH", hdr, count_off + 20, 100, 100)
    struct.pack_into("<HH", hdr, count_off + 24, 6120, 7920)
    row = bytearray(row_size)
    struct.pack_into("<II", row, 0, index_start + row_size, len(recs))
    return bytes(hdr + row + recs)


def _labelled_font(code0: int, code1: int) -> bytes:
    buf = drawing_font()
    cmap_off = get32(buf, entry_offset(buf, b"cmap") + 8)
    for i, cp in enumerate((code0, code1)):
        put32(buf, cmap_off + 28 + i * 12, cp)
        put32(buf, cmap_off + 32 + i * 12, cp)
    finish_checksums(buf)
    return bytes(buf)


def test_font_flag_parsers() -> None:
    assert parse_bmp_char("A", "test") == "A"
    assert parse_bmp_char("U+25BA", "test") == "\u25ba"
    assert parse_font_path_and_face("a/b/simsun.ttc#1", "--font-cjk") == ("a/b/simsun.ttc", 1)
    assert parse_font_path_and_face("a/b/font.ttf", "--font-cjk") == ("a/b/font.ttf", 0)
    ident = parse_font_identity("HGFX_CNKI:9a2b73d3", "--symbol-font-identity")
    assert ident.postscript_name == "HGFX_CNKI" and ident.checksum_adjustment == 0x9A2B73D3

    with pytest.raises(UsageError, match="require --fonts or --font-\\*"):
        parse(["convert", "a.caj", "-o", "b.pdf", "--font-embedding", "full"])
    with pytest.raises(UsageError, match="invalid value"):
        parse(["convert", "a.caj", "-o", "b.pdf", "--fonts", "dir", "--font-embedding", "bad"])

    cmd = parse(
        [
            "convert",
            "in.caj",
            "-o",
            "out.pdf",
            "--font-cjk",
            "cjk.ttc#0",
            "--font-latin",
            "lat.ttf",
            "--font-embedding",
            "full",
            "--font-glyph",
            "latin:A=U+0041",
            "--no-system-fonts",
        ]
    )
    assert isinstance(cmd, ConvertCommand)
    assert cmd.font_spec.embedding is FontEmbedding.FULL


def test_cli_native_convert_role_dir_and_overwrite_guard(tmp_path: Path) -> None:
    fdir = tmp_path / "fonts"
    fdir.mkdir()
    cjk_path = fdir / "cjk.ttf"
    lat_path = fdir / "latin.ttf"
    cjk_path.write_bytes(bytes(drawing_font()))
    lat_path.write_bytes(bytes(drawing_font()))

    recs = struct.pack(
        "<HHHHHHHHHH", 0x8001, 500, 0x8002, 0x10A5, 300, 0xA0C1, 400, 0xD6D0, 0x8004, 0
    )
    in_file = tmp_path / "doc.caj"
    in_file.write_bytes(_make_native_doc(b"C8", recs))
    out_file = tmp_path / "doc.pdf"

    stderr = io.BytesIO()
    cmd = parse(["convert", str(in_file), "-o", str(out_file), "--fonts", str(fdir)])
    rc = run(cmd, None, io.BytesIO(), stderr, NEVER_CANCEL)
    assert rc == EXIT_SUCCESS
    assert b"C8/HN-B bookmarks are not verified" in stderr.getvalue()
    text = pypdf.PdfReader(str(out_file)).pages[0].extract_text()
    assert "A" in text and "中" in text

    # Refuses overwriting an open font file even with --force.
    stderr2 = io.BytesIO()
    cmd_overwrite = parse(
        [
            "convert",
            str(in_file),
            "-o",
            str(cjk_path),
            "--force",
            "--font-cjk",
            str(cjk_path),
            "--font-latin",
            str(lat_path),
        ]
    )
    assert run(cmd_overwrite, None, io.BytesIO(), stderr2, NEVER_CANCEL) == EXIT_FAILURE
    assert b"same file as input" in stderr2.getvalue()

    # Collection face syntax `FILE#0`.
    ttc_path = tmp_path / "coll.ttc"
    ttc_path.write_bytes(bytes(collection_font()))
    out_ttc = tmp_path / "ttc.pdf"
    cmd_ttc = parse(
        [
            "convert",
            str(in_file),
            "-o",
            str(out_ttc),
            "--no-bookmarks",
            "--font-cjk",
            f"{ttc_path}#0",
            "--font-latin",
            f"{ttc_path}#0",
        ]
    )
    assert run(cmd_ttc, None, io.BytesIO(), io.BytesIO(), NEVER_CANCEL) == EXIT_SUCCESS

    # Explicit fonts on a PDF report exact CLI wording.
    pdf_in = tmp_path / "plain.pdf"
    pdf_in.write_bytes(out_file.read_bytes())
    err_pdf = io.BytesIO()
    cmd_pdf = parse(
        ["convert", str(pdf_in), "-o", str(tmp_path / "p2.pdf"), "--fonts", str(fdir)]
    )
    assert run(cmd_pdf, None, io.BytesIO(), err_pdf, NEVER_CANCEL) == EXIT_FAILURE
    assert b"explicit native fonts require a C8 or HN-B document" in err_pdf.getvalue()

    # Missing required latin role without --fonts fails at parse time (exit 2).
    with pytest.raises(UsageError, match="require --font-cjk and --font-latin"):
        parse(
            ["convert", str(in_file), "-o", str(tmp_path / "bad.pdf"), "--font-cjk", str(cjk_path)]
        )

    # Empty --fonts dir fails at runtime (exit 1, not usage exit 2).
    empty_dir = tmp_path / "empty_fonts"
    empty_dir.mkdir()
    err_empty = io.BytesIO()
    cmd_empty = parse(
        ["convert", str(in_file), "-o", str(tmp_path / "bad2.pdf"), "--fonts", str(empty_dir)]
    )
    assert run(cmd_empty, None, io.BytesIO(), err_empty, NEVER_CANCEL) == EXIT_FAILURE

    # `-o .` returns EXIT_FAILURE cleanly instead of ValueError.
    err_dot = io.BytesIO()
    cmd_dot = parse(["convert", str(in_file), "-o", ".", "--fonts", str(fdir)])
    assert run(cmd_dot, None, io.BytesIO(), err_dot, NEVER_CANCEL) == EXIT_FAILURE


def test_cli_substituted_glyph_warning_exits_zero(tmp_path: Path) -> None:
    sub_font = tmp_path / "sub.ttf"
    sub_font.write_bytes(_labelled_font(0x0403, 0x4E2D))
    hnb_recs = struct.pack("<HHHHHHHH", 0x8001, 500, 0x8002, 0x10A5, 300, 0xA661, 0x8004, 0)
    in_file = tmp_path / "pua.caj"
    in_file.write_bytes(_make_native_doc(b"HN", hnb_recs, compact=True))
    out_file = tmp_path / "pua.pdf"
    stderr = io.BytesIO()
    cmd = parse(
        [
            "convert",
            str(in_file),
            "-o",
            str(out_file),
            "--no-bookmarks",
            "--font-cjk",
            str(sub_font),
            "--font-latin",
            str(sub_font),
        ]
    )
    assert run(cmd, None, io.BytesIO(), stderr, NEVER_CANCEL) == EXIT_SUCCESS
    assert (
        b"caj2pdf: warning: 1 private-use glyph(s) rendered with a visual substitute; "
        b"original private-use codes retained in PDF ActualText\n"
    ) == stderr.getvalue()


def test_batch_default_converter_wires_font_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from caj2pdf_py.batch import models

    # Isolate missing-font cases from the host operating system.
    monkeypatch.setenv("CAJ2PDF_FONT_DIRS", "")
    monkeypatch.setattr(models, "detect_default_font_dir", lambda: "")
    recs = struct.pack("<HHHHHHHH", 0x8001, 500, 0x8002, 0x10A5, 300, 0xD6D0, 0x8004, 0)
    in_file = tmp_path / "native.caj"
    in_file.write_bytes(_make_native_doc(b"C8", recs))
    job = Job(
        id="j1",
        source_path=str(in_file),
        source_name="native.caj",
        source_size=in_file.stat().st_size,
        format="C8",
        created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z",
    )
    tmp_out = tmp_path / "out.tmp"
    with pytest.raises(MalformedError, match="原生文字页需要外部字体目录"):
        default_converter(job, tmp_out, Limits(), NEVER_CANCEL, lambda _p: None, font_dir="")

    fdir = tmp_path / "rolefonts"
    fdir.mkdir()
    (fdir / "cjk.ttf").write_bytes(bytes(drawing_font()))
    (fdir / "latin.ttf").write_bytes(bytes(drawing_font()))
    default_converter(
        job, tmp_out, Limits(), NEVER_CANCEL, lambda _p: None, font_dir=str(fdir)
    )
    assert "中" in pypdf.PdfReader(str(tmp_out)).pages[0].extract_text()

    # Blank settings are dynamic. A valid environment entry wins over CAJViewer.
    monkeypatch.setattr(models, "detect_default_font_dir", lambda: str(tmp_path / "absent"))
    monkeypatch.setenv("CAJ2PDF_FONT_DIRS", f"{tmp_path / 'missing'}{os.pathsep}{fdir}")
    assert models.BatchSettings().font_dir == ""
    default_converter(job, tmp_out, Limits(), NEVER_CANCEL, lambda _p: None, font_dir="   ")
    assert "中" in pypdf.PdfReader(str(tmp_out)).pages[0].extract_text()
    with pytest.raises(MalformedError, match="字体目录或字体包不存在.*清空旧路径.*重试"):
        default_converter(
            job, tmp_out, Limits(), NEVER_CANCEL, lambda _p: None, font_dir=str(tmp_path / "bad")
        )

    monkeypatch.delenv("CAJ2PDF_FONT_DIRS")
    monkeypatch.setattr(models, "detect_default_font_dir", lambda: str(fdir))
    default_converter(job, tmp_out, Limits(), NEVER_CANCEL, lambda _p: None)
    assert "中" in pypdf.PdfReader(str(tmp_out)).pages[0].extract_text()


@pytest.mark.parametrize("variant", [b"C8", b"HN"])
def test_native_missing_fonts_guidance_and_opt_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, variant: bytes
) -> None:
    from caj2pdf_py.batch import models

    src = tmp_path / "原生文字.caj"
    recs = struct.pack("<HHHHHHHH", 0x8001, 500, 0x8002, 0x10A5, 300, 0xD6D0, 0x8004, 0)
    src.write_bytes(_make_native_doc(variant, recs, compact=variant == b"HN"))
    out = tmp_path / "result.pdf"
    out.write_bytes(b"existing result")
    args = ["convert", str(src), "-o", str(out), "--force"]
    # Isolate missing-font cases from the host operating system.
    monkeypatch.setenv("CAJ2PDF_FONT_DIRS", "")
    monkeypatch.setattr(models, "detect_default_font_dir", lambda: "")
    err = io.BytesIO()
    assert run(parse(args), None, io.BytesIO(), err, NEVER_CANCEL) == EXIT_FAILURE
    assert b"--fonts DIR" in err.getvalue() and b"CAJ2PDF_FONT_DIRS" in err.getvalue()

    for name in ("cjk.ttf", "latin.ttf"):
        (tmp_path / name).write_bytes(bytes(drawing_font()))
    monkeypatch.setenv("CAJ2PDF_FONT_DIRS", str(tmp_path))
    err = io.BytesIO()
    command = parse([*args, "--no-system-fonts"])
    assert run(command, None, io.BytesIO(), err, NEVER_CANCEL) == EXIT_FAILURE
    assert b"--no-system-fonts" in err.getvalue()
    assert out.read_bytes() == b"existing result"
    assert not list(tmp_path.glob("*.caj2pdf.tmp"))
    assert run(parse(args), None, io.BytesIO(), io.BytesIO(), NEVER_CANCEL) == EXIT_SUCCESS
    assert "中" in pypdf.PdfReader(str(out)).pages[0].extract_text()


def test_batch_retry_discovers_fonts_without_restarting_or_rewriting_pdf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_cli import _valid_minimal_pdf

    from caj2pdf_py.batch import models
    from caj2pdf_py.batch.engine import BatchEngine
    from caj2pdf_py.batch.models import BatchSettings, JobStatus, OutputMode

    # Isolate missing-font cases from the host operating system.
    monkeypatch.setenv("CAJ2PDF_FONT_DIRS", "")
    monkeypatch.setattr(models, "detect_default_font_dir", lambda: "")
    native = tmp_path / "原生文字.c8"
    recs = struct.pack("<HHHHHHHH", 0x8001, 500, 0x8002, 0x10A5, 300, 0xD6D0, 0x8004, 0)
    native.write_bytes(_make_native_doc(b"C8", recs))
    plain = tmp_path / "ordinary.pdf"
    plain.write_bytes(_valid_minimal_pdf())
    out = tmp_path / "out"
    out.mkdir()
    with BatchEngine(tmp_path / "state") as engine:
        engine.update_settings(
            BatchSettings(output_mode=OutputMode.CUSTOM_DIR, output_dir=str(out))
        )
        engine.enqueue_files([native, plain])
        assert engine.wait_idle(timeout=15)
        engine.start()
        assert engine.wait_idle(timeout=15)
        jobs = {job.source_name: job for job in engine.list_jobs()}
        assert jobs[native.name].status == JobStatus.FAILED
        assert "CAJ2PDF_FONT_DIRS" in jobs[native.name].error_message
        assert not (out / "原生文字.pdf").exists()
        assert jobs[plain.name].status == JobStatus.COMPLETED
        converted_plain = out / plain.name
        assert converted_plain.read_bytes() == plain.read_bytes()
        previous_mtime = converted_plain.stat().st_mtime_ns

        fonts = tmp_path / "外部字体"
        fonts.mkdir()
        for name in ("cjk.ttf", "latin.ttf"):
            (fonts / name).write_bytes(bytes(drawing_font()))
        monkeypatch.setenv("CAJ2PDF_FONT_DIRS", str(fonts))
        assert engine.retry_failed() == 1
        assert engine.wait_idle(timeout=15)
        assert engine.get_job(jobs[native.name].id).status == JobStatus.COMPLETED
        assert "中" in pypdf.PdfReader(str(out / "原生文字.pdf")).pages[0].extract_text()
        assert converted_plain.stat().st_mtime_ns == previous_mtime
        assert not list(out.glob("*.tmp"))


def test_stage7_parity_regressions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # M5: `--font-embedding subset` is accepted without explicit fonts; duplicates rejected.
    cmd_sub = parse(["convert", "a.caj", "-o", "b.pdf", "--font-embedding", "subset"])
    assert isinstance(cmd_sub, ConvertCommand)
    for bad_args in (
        ["convert", "a.caj", "-o", "b.pdf", "--fonts", "d1", "--fonts", "d2"],
        ["convert", "a.caj", "-o", "b.pdf", "--font-cjk", "a", "--font-cjk", "b"],
        [
            "convert",
            "a.caj",
            "-o",
            "b.pdf",
            "--fonts",
            "d",
            "--symbol-font-identity",
            "Foo:01234567",
        ],
        [
            "convert",
            "a.caj",
            "-o",
            "b.pdf",
            "--fonts",
            "d",
            "--decoration-font-identity",
            "Foo:01234567",
        ],
        [
            "convert",
            "a.caj",
            "-o",
            "b.pdf",
            "--font-cjk",
            "a",
            "--font-latin",
            "b",
            "--symbol-glyph",
            "A1B2=X",
        ],
        [
            "convert",
            "a.caj",
            "-o",
            "b.pdf",
            "--font-cjk",
            "a",
            "--font-latin",
            "b",
            "--decoration-glyph",
            "1=X",
        ],
    ):
        with pytest.raises(UsageError):
            parse(bad_args)

    # M5: strict `parse_bmp_char` uppercase U+XXXX and literal `--decoration-char`.
    with pytest.raises(FontLoadError):
        parse_bmp_char("u+0041", "test")
    with pytest.raises(FontLoadError):
        parse_bmp_char("U+41", "test")
    with pytest.raises(FontLoadError):
        parse_bmp_char("U+25BA", "--decoration-char", allow_escape=False)

    # M2: literal filename ending in `#1` is not split; u32 overflow is runtime (not usage).
    lit = tmp_path / "font#1"
    lit.write_bytes(b"x")
    assert parse_font_path_and_face(str(lit), "--font-cjk") == (str(lit), 0)
    with pytest.raises(FontLoadError) as exc_ovf:
        parse_font_path_and_face(str(tmp_path / "missing.ttc#4294967296"), "--font-cjk")
    assert exc_ovf.value.is_usage is False

    # H3: partial CAJViewer directory returns runtime error naming missing fonts.
    partial = tmp_path / "partial_caj"
    partial.mkdir()
    (partial / "HGSS_CNKI.TTF").write_bytes(b"stub")
    with pytest.raises(FontLoadError, match="missing required CAJViewer fonts") as exc_part:
        open_fonts_from_dir(partial, 2, Limits(), is_auto=True)
    assert exc_part.value.is_usage is False

    # M5: truncated font pack file reports pack size error instead of "does not exist".
    bad_pack = tmp_path / "caj2pdf-fonts-v1.bin"
    bad_pack.write_bytes(b"short")
    with pytest.raises(MalformedError):
        open_fonts_from_dir(bad_pack, 2, Limits())

    # H2: explicit `--fonts` pack file on a PDF reports exact C8/HN-B requirement (exit 1).
    recs = struct.pack("<HHHHHHHH", 0x8001, 500, 0x8002, 0x10A5, 300, 0xD6D0, 0x8004, 0)
    c8_in = tmp_path / "c8.caj"
    c8_in.write_bytes(_make_native_doc(b"C8", recs))
    role_dir = tmp_path / "roles"
    role_dir.mkdir()
    (role_dir / "cjk.ttf").write_bytes(bytes(drawing_font()))
    (role_dir / "latin.ttf").write_bytes(bytes(drawing_font()))
    pdf_file = tmp_path / "sample.pdf"
    assert (
        run(
            parse(["convert", str(c8_in), "-o", str(pdf_file), "--fonts", str(role_dir)]),
            None,
            io.BytesIO(),
            io.BytesIO(),
            NEVER_CANCEL,
        )
        == EXIT_SUCCESS
    )
    err_pack_pdf = io.BytesIO()
    assert (
        run(
            parse(
                [
                    "convert",
                    str(pdf_file),
                    "-o",
                    str(tmp_path / "o.pdf"),
                    "--fonts",
                    str(bad_pack),
                ]
            ),
            None,
            io.BytesIO(),
            err_pack_pdf,
            NEVER_CANCEL,
        )
        == EXIT_FAILURE
    )
    assert b"explicit native fonts require a C8 or HN-B document" in err_pack_pdf.getvalue()

    # M4: `CAJ2PDF_FONT_DIRS` enables auto-discovery for native text documents.
    monkeypatch.setenv("CAJ2PDF_FONT_DIRS", str(role_dir))
    env_out = tmp_path / "env.pdf"
    assert (
        run(
            parse(["convert", str(c8_in), "-o", str(env_out), "--no-bookmarks"]),
            None,
            io.BytesIO(),
            io.BytesIO(),
            NEVER_CANCEL,
        )
        == EXIT_SUCCESS
    )
    assert "中" in pypdf.PdfReader(str(env_out)).pages[0].extract_text()

    # H1: HN-B native composition rejects unsupported Type-0 and Type-1 image record types.
    for rec_type in (0, 1):
        hdr = bytearray(0xD8)
        hdr[0:8] = b"HN\x00\x00\xc8\x00\x00\x00"
        struct.pack_into("<I", hdr, 0x88, 0xC8)  # 20-byte HN-B page-index layout
        struct.pack_into("<II", hdr, 0x90, 1, 2)
        struct.pack_into("<HH", hdr, 0x90 + 20, 100, 100)
        struct.pack_into("<HH", hdr, 0x90 + 24, 6120, 7920)
        row = bytearray(20)
        text_off = 0xD8 + 20
        payload_off = text_off + len(recs) + 12
        struct.pack_into("<IIH", row, 0, text_off, len(recs), 1)
        img_hdr = struct.pack("<III", rec_type, payload_off, 4) + b"\x00\x00\x00\x00"
        doc_bytes = bytes(hdr + row + recs + img_hdr)
        fsrc = BytesSource(bytes(drawing_font()))
        fconf = C8FontSources(
            sources=[C8FontSource(fsrc, 0)],
            roles=C8PageFonts(cjk=0, latin=0),
        )
        with pytest.raises(UnsupportedFormatError, match="image record type"):
            convert_c8_native_pdf(BytesSource(doc_bytes), io.BytesIO(), fconf, limits=Limits())

    # L1, L3, L5: rounding edge case, surrogate rejection, f32 italicAngle display.
    assert _round_half_away_pos(0.5 - 2.0**-54) == 0
    assert _round_half_away_pos(0.5) == 1
    with pytest.raises(MalformedError):
        _format_utf16be_hex("\ud800")
    with pytest.raises(MalformedError):
        validate_aliases([NativeFontGlyphAlias(0, "\ud800", "A")], 1, Limits())
    angle = struct.unpack(">f", struct.pack(">f", -806093 / 65536.0))[0]
    assert _format_f32_decimal(angle) == "-12.300003"
    assert _format_f32_decimal(0.0) == "0"


def test_batch_allow_damaged_setting_and_warning_logs(tmp_path: Path) -> None:
    from caj2pdf_py.batch.engine import BatchEngine
    from caj2pdf_py.batch.models import BatchSettings, JobStatus

    state_dir = tmp_path / "state"
    fdir = tmp_path / "subfonts"
    fdir.mkdir()
    sub_bytes = _labelled_font(0x0403, 0x4E2D)
    (fdir / "cjk.ttf").write_bytes(sub_bytes)
    (fdir / "latin.ttf").write_bytes(sub_bytes)

    hnb_recs = struct.pack("<HHHHHHHH", 0x8001, 500, 0x8002, 0x10A5, 300, 0xA661, 0x8004, 0)
    src_file = tmp_path / "pua_batch.caj"
    src_file.write_bytes(_make_native_doc(b"HN", hnb_recs, compact=True))

    with BatchEngine(state_dir) as engine:
        assert engine.get_settings().allow_damaged is False
        engine.update_settings(
            BatchSettings(font_dir=str(fdir), allow_damaged=True, concurrency=1)
        )
        added = engine.enqueue_files([src_file])
        assert engine.wait_idle(timeout=15.0)
        engine.start()
        assert engine.wait_idle(timeout=15.0)
        done = engine.get_job(added[0].id)
        assert done is not None and done.status is JobStatus.COMPLETED
        assert any("视觉替代渲染" in w for w in done.warnings)
        assert done.warning_count >= 1
        logs = engine.list_logs(done.id)
        assert any(entry.level == "WARN" and "视觉替代渲染" in entry.message for entry in logs)

    # Confirm `allow_damaged` persists across SQLite reopen.
    with BatchEngine(state_dir) as reopened:
        assert reopened.get_settings().allow_damaged is True
