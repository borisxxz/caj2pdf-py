"""The CLI, browser and desktop should identify the same build."""

from __future__ import annotations

import sys
import tomllib
from pathlib import Path

import pytest

from caj2pdf_py import version
from caj2pdf_py.cli import main


def test_cli_and_ui_match_source_version(capsys: pytest.CaptureFixture[str]) -> None:
    from caj2pdf_py.ui.app import _APP_TITLE

    project = Path(__file__).resolve().parents[2] / "pyproject.toml"
    expected = tomllib.loads(project.read_text(encoding="utf-8"))["project"]["version"]
    assert main(["--version"]) == 0
    assert capsys.readouterr().out.strip() == f"caj2pdf-py {expected}"
    assert _APP_TITLE == f"知网文档转换 v{expected}"


def test_editable_and_frozen_versions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_source = tmp_path / "src" / "caj2pdf_py" / "version.py"
    monkeypatch.setattr(version, "__file__", str(fake_source))
    monkeypatch.setattr(version.metadata, "version", lambda name: "0.9.0")
    project = tmp_path / "pyproject.toml"
    project.write_text('[project]\nname="caj2pdf-py"\nversion="1.2.3"\n', encoding="utf-8")
    assert version.app_version() == "1.2.3"
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert version.app_version() == "0.9.0"
    monkeypatch.setattr(sys, "frozen", False)
    project.write_text('[project]\nname="unrelated"\nversion="9.9.9"\n', encoding="utf-8")
    assert version.app_version() == "0.9.0"
    monkeypatch.setattr(version, "__file__", str(tmp_path / "site-packages" / "version.py"))
    assert version.app_version() == "0.9.0"
