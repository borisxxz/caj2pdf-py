"""Exercise system discovery with synthetic OpenType fixtures only."""

from __future__ import annotations

import io
import os
import struct
from pathlib import Path

import pypdf
import pytest
from _font_fixture import build_collection, entry_offset, finish_checksums, get32, named_font, put16
from test_fonts_cli import _make_native_doc

from caj2pdf_py import system_fonts as sf
from caj2pdf_py.batch import models
from caj2pdf_py.batch.engine import default_converter
from caj2pdf_py.cli import EXIT_FAILURE, EXIT_SUCCESS, parse, run
from caj2pdf_py.core.error import OperationCancelledError
from caj2pdf_py.core.iosrc import NEVER_CANCEL, CancelAfter
from caj2pdf_py.core.limits import Limits


def test_platform_roots(tmp_path: Path) -> None:
    root = str(tmp_path)
    env = {"LOCALAPPDATA": root, "WINDIR": "relative", "SystemRoot": root, "HOME": root}
    assert sf.font_roots("win32", env) == [tmp_path / "Microsoft/Windows/Fonts", tmp_path / "Fonts"]
    assert sf.font_roots("darwin", env)[0] == tmp_path / "Library/Fonts"
    assert sf.font_roots("linux", env)[:2] == [tmp_path / ".local/share/fonts", tmp_path / ".fonts"]
    if os.name != "nt":
        assert sf.font_roots("darwin", {}) == [
            Path("/Library/Fonts"),
            Path("/System/Library/Fonts"),
        ]
        assert sf.font_roots("linux", {}) == [
            Path("/usr/local/share/fonts"),
            Path("/usr/share/fonts"),
        ]
    env.update(XDG_DATA_HOME=root, XDG_DATA_DIRS=os.pathsep.join([root, "rel", root]))
    assert sf.font_roots("linux", env) == [tmp_path / "fonts", tmp_path / ".fonts"]
    env["CAJ2PDF_FONT_DIRS"] = os.pathsep.join([root, "relative", "", root])
    assert sf.font_roots("win32", env) == [tmp_path]
    env["CAJ2PDF_FONT_DIRS"] = ""
    assert sf.font_roots("linux", env) == []


@pytest.fixture
def pair(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    monkeypatch.setattr(models, "detect_default_font_dir", lambda: "")
    cjk = tmp_path / "a" / "nested" / "SIMSUN.TTC"
    latin = tmp_path / "b" / "times.ttf"
    cjk.parent.mkdir(parents=True)
    latin.parent.mkdir()
    cjk.write_bytes(build_collection([named_font("NotSimSun"), named_font("SimSun")], [0, 1]))
    latin.write_bytes(named_font("TimesNewRomanPSMT"))
    monkeypatch.setenv(
        "CAJ2PDF_FONT_DIRS", os.pathsep.join([str(tmp_path / "a"), str(latin.parent)])
    )
    return cjk, latin


def test_priority_validation_and_release(pair: tuple[Path, Path]) -> None:
    cjk, latin = pair
    bad = cjk.parent.parent / "simsun.ttc"
    bad.write_bytes(named_font("OtherFont"))
    (latin.parent / "FreeSerif.ttf").write_bytes(b"broken")
    (latin.parent / "msyh.ttf").write_bytes(named_font("MicrosoftYaHei"))
    restricted = named_font("DejaVuSans")
    put16(restricted, get32(restricted, entry_offset(restricted, b"OS/2") + 8) + 8, 2)
    finish_checksums(restricted)
    (latin.parent / "DejaVuSans.ttf").write_bytes(restricted)
    opened = sf.open_installed_fonts(Limits(), NEVER_CANCEL)
    assert opened is not None
    with opened:
        assert [source.face for source in opened.fonts.sources] == [1, 0]
        handles = [h for _, h in opened.protected]
        assert [Path(h.name) for h in handles] == [cjk, latin]
    assert all(h.closed for h in handles)
    preferred = latin.parent / "FreeSerif.otf"
    preferred.write_bytes(named_font("FreeSerif"))
    opened = sf.open_installed_fonts(Limits(), NEVER_CANCEL)
    assert opened is not None
    with opened:
        assert Path(opened.protected[1][1].name) == preferred


def test_search_bounds(pair: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    cjk, latin = pair
    with pytest.raises(OperationCancelledError):
        sf.open_installed_fonts(Limits(), CancelAfter(2))
    monkeypatch.setattr(sf, "MAX_ENTRIES", 2)
    assert sf.open_installed_fonts(Limits(), NEVER_CANCEL) is None
    monkeypatch.setattr(sf, "MAX_ENTRIES", 20_000)
    monkeypatch.setattr(sf, "MAX_DEPTH", 0)
    assert sf.open_installed_fonts(Limits(), NEVER_CANCEL) is None
    monkeypatch.setattr(sf, "MAX_DEPTH", 6)
    monkeypatch.setattr(sf, "MAX_FACES", 1)
    assert sf.open_installed_fonts(Limits(), NEVER_CANCEL) is None
    assert sf._candidates([cjk.parent, cjk.parent], NEVER_CANCEL) == {"SimSun": [cjk]}
    latin.unlink()
    monkeypatch.setattr(sf, "MAX_FACES", 64)
    assert sf.open_installed_fonts(Limits(), NEVER_CANCEL) is None
    cjk.unlink()  # Windows refuses to unlink files that are still held open.


@pytest.mark.parametrize("variant", [b"C8", b"HN"])
def test_cli_and_batch(pair: tuple[Path, Path], tmp_path: Path, variant: bytes) -> None:
    src = tmp_path / "native.caj"
    recs = struct.pack("<HHHHHHHH", 0x8001, 500, 0x8002, 0x10A5, 300, 0xD6D0, 0x8004, 0)
    src.write_bytes(_make_native_doc(variant, recs, compact=variant == b"HN"))
    out = tmp_path / "result.pdf"

    def convert(dest: Path, *extra: str) -> int:
        cmd = parse(["convert", str(src), "-o", str(dest), "--force", *extra])
        return run(cmd, None, io.BytesIO(), io.BytesIO(), NEVER_CANCEL)

    assert convert(out, "--no-system-fonts") == EXIT_FAILURE
    assert convert(out, "--fonts", str(tmp_path / "absent")) == EXIT_FAILURE
    assert not out.exists()
    for font in pair:
        original = font.read_bytes()
        assert convert(font) == EXIT_FAILURE
        assert font.read_bytes() == original
    assert convert(out) == EXIT_SUCCESS
    assert "中" in pypdf.PdfReader(io.BytesIO(out.read_bytes())).pages[0].extract_text()
    job = models.Job(
        id="j1",
        source_path=str(src),
        source_name=src.name,
        source_size=src.stat().st_size,
        format=variant.decode(),
        created_at="2026-01-01",
        updated_at="2026-01-01",
    )
    result = tmp_path / "batch.pdf"
    default_converter(job, result, Limits(), NEVER_CANCEL, lambda _: None)
    assert result.read_bytes() == out.read_bytes()


def test_cli_reports_only_validated_installed_faces(
    pair: tuple[Path, Path], tmp_path: Path
) -> None:
    cjk, latin = pair
    src = tmp_path / "native.caj"
    recs = struct.pack("<HHHHHHHH", 0x8001, 500, 0x8002, 0x10A5, 300, 0xD6D0, 0x8004, 0)
    src.write_bytes(_make_native_doc(b"C8", recs))
    baseline = None
    for flag in ("-o-", "-qo-"):
        out = io.BytesIO()
        err = io.BytesIO()
        assert run(parse([str(src), flag]), None, out, err, NEVER_CANCEL) == EXIT_SUCCESS
        assert b"warning: C8/HN-B bookmarks" in err.getvalue()
        if flag == "-o-":
            baseline = out.getvalue()
            assert baseline.startswith(b"%PDF")
            assert b"using installed CJK font " in err.getvalue()
            assert b"SIMSUN.TTC#1 (SimSun)" in err.getvalue()
            assert b"using installed Latin font " in err.getvalue()
            assert b"times.ttf (TimesNewRomanPSMT)" in err.getvalue()
        else:
            assert b"using installed" not in err.getvalue()
            assert out.getvalue() == baseline
    for path in (cjk, latin):
        original = path.read_bytes()
        cmd = parse([str(src), "-qfo", str(path)])
        err = io.BytesIO()
        assert run(cmd, None, io.BytesIO(), err, NEVER_CANCEL) == EXIT_FAILURE
        assert b"same file" in err.getvalue()
        assert path.read_bytes() == original
    assert not list(tmp_path.glob("*.tmp"))


def test_font_search_reports_missing_face_and_limit(
    pair: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, latin = pair
    monkeypatch.setattr(sf, "MAX_ENTRIES", 2)
    report = sf.FontSearchReport()
    assert sf.open_installed_fonts(Limits(), NEVER_CANCEL, report=report) is None
    assert report.missing == "Latin"
    assert report.stopped_after == 2
    assert latin.exists()


@pytest.mark.skipif(os.name == "nt", reason="No symbolic links in Windows verification")
def test_no_descent_into_directory_links(tmp_path: Path) -> None:
    root = tmp_path / "fonts"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (outside / "simsun.ttc").write_bytes(b"not collected")
    (root / "loop").symlink_to(root, target_is_directory=True)
    (root / "other").symlink_to(outside, target_is_directory=True)
    (root / "times.ttf").symlink_to(outside / "absent")
    assert sf._candidates([root], NEVER_CANCEL) == {}


def test_cancel_during_second_font_closes_both(
    pair: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    match = sf._match

    def cancel_second(
        source: sf.FileSource, name: str, limits: Limits, cancel: sf.Cancellation
    ) -> int | None:
        if name == "TimesNewRomanPSMT":
            raise OperationCancelledError()
        return match(source, name, limits, cancel)

    monkeypatch.setattr(sf, "_match", cancel_second)
    with pytest.raises(OperationCancelledError):
        sf.open_installed_fonts(Limits(), NEVER_CANCEL)
    for path in pair:
        path.unlink()
