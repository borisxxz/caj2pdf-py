"""Optional end-to-end checks for a trusted local Windows build.

Run explicitly after building the portable ZIP. All inputs are synthetic.
"""

import io
import struct
import subprocess
from pathlib import Path

import pypdf
import pypdfium2 as pdfium
import pytest
from portable_smoke import _portable_env, _unpack_cli
from test_caj_convert import _build_caj
from test_hnc8_jpeg import base_jpeg
from test_hnc8_native_page import _labelled_font, _mixed_page
from test_hnc8_placement_compose import _build_hnb_container


@pytest.fixture(scope="module")
def package(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, str]:
    return _unpack_cli(tmp_path_factory.mktemp("portable"))


@pytest.fixture
def launch(package: tuple[Path, str], tmp_path: Path):
    cli, _ = package
    env = _portable_env()

    def run(*args: str, expected: int = 0, data: bytes | None = None) -> bytes:
        proc = subprocess.run(
            [str(cli), *args], cwd=tmp_path, env=env, input=data, capture_output=True, timeout=90
        )
        assert proc.returncode == expected, proc.stderr.decode("utf-8", errors="replace")
        assert b"Traceback" not in proc.stderr
        if expected:
            assert not proc.stdout
            return proc.stderr
        return proc.stdout

    yield run
    assert not list(tmp_path.glob("*.caj2pdf.tmp"))


def test_commands(launch, package: tuple[Path, str]) -> None:
    _, version = package
    assert launch("--version").strip() == f"caj2pdf-py {version}".encode()
    assert b"add-bookmarks" in launch("--help")


def _two_pages(*, text_on_second: bool) -> bytes:
    text = struct.pack("<8H", 0x8001, 60, 0x8002, 0x1084, 30, 0xD6D0, 0x8004, 39)
    return _build_hnb_container(
        [[(2, base_jpeg(1))]] * 2, mode=1, texts=[b"", text if text_on_second else b""]
    )


@pytest.mark.parametrize("kind", ["hn", "c8"])
def test_mixed_page_and_failed_overwrites(launch, tmp_path: Path, kind: str) -> None:
    source = f"混排 文档.{kind}"
    inputs = {
        source: _mixed_page(kind),
        "后页.hn": _two_pages(text_on_second=True),
        "模式0.hn": _mixed_page("hn", mode=0),
        "中文.ttf": _labelled_font([0x42, 0x4E2D]),
        "Latin A.ttf": _labelled_font([0x41, 0x4E2E]),
    }
    for name, data in inputs.items():
        (tmp_path / name).write_bytes(data)

    target = tmp_path / "测试 结果.pdf"
    output = ["-o", target.name, "--no-system-fonts"]
    fonts = ["--font-cjk", "中文.ttf", "--font-latin", "Latin A.ttf"]
    assert b"fonts" in launch("convert", source, *output, expected=1)
    assert not target.exists()
    launch("convert", source, *output, *fonts)
    result = target.read_bytes()
    reader = pypdf.PdfReader(io.BytesIO(result), strict=True)
    with pdfium.PdfDocument(result) as doc:
        assert len(doc) == len(reader.pages) == 1
        assert "".join(reader.pages[0].extract_text().split()) == "A中"
        page = doc[0]
        assert "".join(page.get_textpage().get_text_bounded().split()) == "A中"
        (image,) = page.get_objects(filter=[pdfium.raw.FPDF_PAGEOBJ_IMAGE])
        assert bytes(image.get_data()) == base_jpeg(1)

    for name, args in (("后页.hn", []), ("后页.hn", fonts), ("模式0.hn", fonts), (source, [])):
        error = launch("convert", name, *output, "--force", *args, expected=1)
        if name == "后页.hn":
            assert b"unsupported HN-B" in error
        assert target.read_bytes() == result
    for name, data in inputs.items():
        assert (tmp_path / name).read_bytes() == data


def test_binary_pipe(launch) -> None:
    args = ["convert", "-", "-o", "-", "--no-system-fonts"]
    result = launch(*args, data=_two_pages(text_on_second=False))
    assert len(pypdf.PdfReader(io.BytesIO(result), strict=True).pages) == 2
    error = launch(*args, data=_two_pages(text_on_second=True), expected=1)
    assert b"unsupported HN-B" in error


def test_bookmark_round_trip(launch, tmp_path: Path) -> None:
    outline = [
        ("第一章", 1, 1),
        ("第一节", 2, 2),
        ("细目 A", 3, 3),
        ("第二节", 4, 2),
        ("附录", 5, 1),
    ]
    rows = [
        (i, f"{i} 0 obj\n<< /Type /Page /Parent 8 0 R /Resources << >> >>\nendobj\n".encode())
        for i in range(3, 8)
    ]
    original = _build_caj(rows, bookmarks=outline)
    source = tmp_path / "原稿.caj"
    source.write_bytes(original)
    launch(source.name, "--no-bookmarks")
    plain = source.with_suffix(".pdf")
    data = plain.read_bytes()
    reader = pypdf.PdfReader(io.BytesIO(data), strict=True)
    assert len(reader.pages) == len(outline) and not reader.outline

    def check(pdf: bytes) -> None:
        with pdfium.PdfDocument(pdf) as doc:
            assert len(doc) == len(outline)
            assert [
                (e.get_title(), e.get_dest().get_index() + 1, e.level + 1) for e in doc.get_toc()
            ] == outline

    target = tmp_path / "带目录.pdf"
    args = ["add-bookmarks", source.name]
    launch(*args, plain.name, "-o", target.name)
    result = target.read_bytes()
    check(result)
    launch(*args, plain.name, "-o", target.name, expected=1)
    launch(*args, target.name, "-o", "重复.pdf", expected=1)
    assert not (tmp_path / "重复.pdf").exists()
    check(launch(*args, "-", "-o", "-", data=data))
    assert plain.read_bytes() == data and target.read_bytes() == result
    assert source.read_bytes() == original
