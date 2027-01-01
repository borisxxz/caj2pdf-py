"""Explicit release test for this workspace's trusted Windows build only.

Run after building with "pytest tests/unit/portable_smoke.py". Never run a
downloaded ZIP here. The read-only verifier checks mirrors separately.
"""

from __future__ import annotations

import json
import os
import socket
import struct
import subprocess
import sys
import time
import tomllib
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from zipfile import ZipFile

from test_cli import _valid_minimal_pdf
from test_fonts_cli import _make_native_doc


def _unpack_cli(destination: Path) -> tuple[Path, str]:
    """Verify the workspace build before extracting its executables."""
    root = Path(__file__).resolve().parents[2]
    version = tomllib.loads((root / "pyproject.toml").read_text("utf-8"))["project"]["version"]
    archive = root / "dist" / f"caj2pdf-py-{version}-win64-portable.zip"
    subprocess.run([sys.executable, str(root / "packaging/verify_portable.py")], check=True)
    with ZipFile(archive) as bundle:
        bundle.extractall(destination)
    return destination / archive.stem / "caj2pdf-py.exe", version


def _portable_env() -> dict[str, str]:
    env = os.environ.copy()
    windows = Path(os.environ["SystemRoot"])
    env["PATH"] = os.pathsep.join([str(windows / "System32"), str(windows)])
    # The separate frozen process must start a real server, not NiceGUI's test fixture.
    env.pop("PYTEST_CURRENT_TEST", None)
    for key in ("PYTHONHOME", "PYTHONPATH", "VIRTUAL_ENV", "CAJ2PDF_FONT_DIRS", "CAJ2PDF_DATA_DIR"):
        env.pop(key, None)
    return env


def test_portable_cli(tmp_path: Path) -> None:
    cli, version = _unpack_cli(tmp_path)
    env = _portable_env()

    def launch(*args: str, expected: int = 0) -> subprocess.CompletedProcess[bytes]:
        result = subprocess.run(
            [str(cli), *args], cwd=tmp_path, env=env, capture_output=True, timeout=90
        )
        assert result.returncode == expected, result.stderr.decode("utf-8", errors="replace")
        return result

    assert launch("--version").stdout.strip() == f"caj2pdf-py {version}".encode()
    assert b"--fonts" in launch("convert", "--help").stdout
    source = tmp_path / "样例 文件.pdf"
    source.write_bytes(_valid_minimal_pdf())
    assert json.loads(launch("inspect", source.name, "--json").stdout)["page_count"] == 1
    output = tmp_path / "结果.pdf"
    launch("convert", source.name, "-o", output.name)
    assert output.read_bytes() == source.read_bytes()

    native = tmp_path / "文字.c8"
    recs = struct.pack("<HHHHHHHH", 0x8001, 500, 0x8002, 0x10A5, 300, 0xD6D0, 0x8004, 0)
    native.write_bytes(_make_native_doc(b"C8", recs))
    failure = launch(
        "convert", native.name, "-o", output.name, "--force", "--no-system-fonts", expected=1
    )
    assert b"--fonts DIR" in failure.stderr
    assert output.read_bytes() == source.read_bytes()

    # Loading --help alone does not import NiceGUI or load the bundled UI assets.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    log = tmp_path / "web.log"
    with log.open("wb") as streams:
        web = subprocess.Popen(
            [str(cli), "web", "--no-open", "--host", "127.0.0.1", "--port", str(port)],
            cwd=tmp_path,
            env=env,
            stdout=streams,
            stderr=subprocess.STDOUT,
        )
        try:
            deadline = time.monotonic() + 90
            while web.poll() is None and time.monotonic() < deadline:
                try:
                    with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as conn:
                        conn.request("GET", "/")
                        response = conn.getresponse()
                        assert response.status == 200
                        assert b"nicegui" in response.read().lower()
                        assert (cli.parent / "data").is_dir()
                        break
                except (ConnectionRefusedError, TimeoutError):
                    time.sleep(0.3)
            else:
                detail = log.read_text(encoding="utf-8", errors="replace")[-1500:]
                raise AssertionError(f"Packaged web startup failed: {detail}")
        finally:
            if web.poll() is None:
                web.terminate()
            web.wait(timeout=20)
