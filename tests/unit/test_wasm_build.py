"""Offline build checks that don't require Cargo, Node, or a source archive."""

import os
import runpy
import sys
from pathlib import Path

import pytest

BUILD = runpy.run_path(str(Path(__file__).resolve().parents[2] / "wasm/build.py"))


@pytest.mark.parametrize(
    ("plain", "encoded", "expected"),
    [
        ("", None, []),
        ("-C  opt-level=s", None, ["-C", "opt-level=s"]),
        ("ignored", "-C\x1flink-arg=with spaces", ["-C", "link-arg=with spaces"]),
    ],
)
def test_cargo_cache_remap_preserves_arguments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, plain, encoded, expected
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    monkeypatch.setenv("CARGO_HOME", "../缓存 folder")
    monkeypatch.setenv("RUSTFLAGS", plain)
    if encoded is None:
        monkeypatch.delenv("CARGO_ENCODED_RUSTFLAGS", raising=False)
    else:
        monkeypatch.setenv("CARGO_ENCODED_RUSTFLAGS", encoded)

    env = BUILD["cargo_environment"]()
    home = (tmp_path / "缓存 folder").resolve()
    assert env["CARGO_HOME"] == str(home)
    assert env["CARGO_ENCODED_RUSTFLAGS"].split("\x1f") == [
        *expected, f"--remap-path-prefix={home}=/cargo",
    ]
    assert os.environ["CARGO_HOME"] == "../缓存 folder"
    assert os.environ.get("CARGO_ENCODED_RUSTFLAGS") == encoded


def test_offline_build_rejects_bad_archive_and_leaves_existing_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    archive = tmp_path / "source.tar.gz"
    archive.write_bytes(b"not the pinned source")
    output = tmp_path / "pkg"
    args = ["build.py", "--offline", "--archive", str(archive), "--output", str(output)]
    monkeypatch.setattr(sys, "argv", args)
    with pytest.raises(ValueError, match="SHA-256"):
        BUILD["main"]()
    assert set(tmp_path.iterdir()) == {archive}

    output.mkdir()
    worker = output / "worker.mjs"
    worker.write_bytes(b"old")
    with pytest.raises(SystemExit) as exc:
        BUILD["main"]()
    assert exc.value.code == 2 and "Output already exists" in capsys.readouterr().err
    assert list(output.iterdir()) == [worker] and worker.read_bytes() == b"old"
