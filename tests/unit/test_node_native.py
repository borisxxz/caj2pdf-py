"""Offline Node/WASM integration using only generated document and font data."""

import json
import shutil
import struct
import subprocess
from pathlib import Path

import pypdf
import pytest
from _font_fixture import drawing_font
from test_hnc8_jpeg import base_jpeg

ROOT = Path(__file__).resolve().parents[2]
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(
    NODE is None or not (ROOT / "wasm/pkg/caj2pdf_wasm.wasm").is_file(),
    reason="requires Node.js 22+ and a local wasm/pkg build",
)


def _mixed_hnb() -> bytes:
    """Image, then two A glyphs. Adapted from upstream syntheticNativeHnbMixed (MIT)."""
    records = struct.pack(
        "<24H",
        0x800A, 0xD300, 0xC014, 40, 0xC050, 40, 0xC050, 0xC033,
        0xC037, 0xC000, 0xC06C, 0xC032, 0xC0F2, 0xC07A,
        0x8001, 60, 0x8002, 0x1084, 30, 0xA0C1, 45, 0xA0C1, 0x8004, 39,
    )
    jpeg = base_jpeg(1)
    header = bytearray(236)
    offset = len(header) + len(records) + 12
    struct.pack_into("<4sII", header, 0, b"HN", 200, 136)
    struct.pack_into("<IIII", header, 136, 0xC8, 0, 1, 2)
    struct.pack_into("<HH", header, 168, 100, 200)
    struct.pack_into("<5I", header, 216, len(header), len(records), 1, 0, offset + len(jpeg))
    return bytes(header) + records + struct.pack("<III", 2, offset, len(jpeg)) + jpeg


def test_node_mixed_hnb_protects_text_files_and_fonts(tmp_path: Path) -> None:
    assert NODE is not None
    source, target = tmp_path / "mixed.hn", tmp_path / "out.pdf"
    font = tmp_path / "local font.ttf"
    original = _mixed_hnb()
    source.write_bytes(original)
    args = ["--font-cjk", font.name, "--font-latin", font.name]

    def run(*options: str, output: str = target.name, pipe: bool = False):
        return subprocess.run(
            [
                NODE, ROOT / "node/example.mjs", "convert",
                "-" if pipe else source.name, output, *options,
            ],
            cwd=tmp_path,
            input=original if pipe else None,
            capture_output=True,
            timeout=30,
        )

    for pipe in (False, True):
        missing = run(pipe=pipe)
        assert missing.returncode == 1 and not missing.stdout
        assert b"--font-cjk" in missing.stderr and b"--font-latin" in missing.stderr
        assert not target.exists()
    font.write_bytes(b"invalid")
    assert run(*args).returncode == 1 and not target.exists()
    font.write_bytes(drawing_font())
    for path in (font, source):
        assert run(*args, output=path.name).returncode == 1
    assert source.read_bytes() == original and font.read_bytes() == drawing_font()
    assert set(tmp_path.iterdir()) == {source, font}

    completed = run(*args, "--no-bookmarks", pipe=True)
    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout)["pagesConverted"] == 1
    page = pypdf.PdfReader(target, strict=True).pages[0]
    assert "".join(page.extract_text().split()) == "AA"
    assert b"/Im0 Do" in page.get_contents().get_data()
    assert set(tmp_path.iterdir()) == {source, font, target}
