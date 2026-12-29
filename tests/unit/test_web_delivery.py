"""Unit tests for browser-mode PDF and batch ZIP result delivery (`ui/delivery.py`)."""

from __future__ import annotations

import asyncio
import io
import uuid
import zipfile
from pathlib import Path
from urllib.parse import quote

import pytest
from starlette.requests import Request
from starlette.routing import Route
from starlette.testclient import TestClient
from starlette.types import Message, Scope

from caj2pdf_py.batch.engine import BatchEngine
from caj2pdf_py.batch.models import Job, JobStatus
from caj2pdf_py.ui.delivery import (
    WebResultDelivery,
    build_batch_zip,
    build_content_disposition,
    resolve_downloadable_output,
    unique_archive_names,
)


def _make_job(
    job_id: str,
    output_path: Path | None,
    *,
    status: JobStatus = JobStatus.COMPLETED,
    is_uploaded: bool = True,
) -> Job:
    return Job(
        id=job_id,
        created_at=1.0,
        updated_at=1.0,
        source_name="示例.caj",
        source_path="/tmp/示例.caj",
        source_size=10,
        is_uploaded=is_uploaded,
        output_path=None if output_path is None else str(output_path),
        status=status,
    )


def test_content_disposition_handles_unicode_and_control_chars() -> None:
    hdr = build_content_disposition("小型双频带通滤波器.pdf")
    assert hdr.startswith('attachment; filename="')
    assert f"filename*=UTF-8''{quote('小型双频带通滤波器.pdf', safe='')}" in hdr
    assert "\r" not in hdr and "\n" not in hdr

    safe = build_content_disposition('bad\r\n"name;.pdf')
    assert "\r" not in safe and "\n" not in safe
    assert safe.startswith('attachment; filename="')


def test_resolve_output_enforces_root_boundary_and_status(tmp_path: Path) -> None:
    root = tmp_path / "outputs"
    root.mkdir()
    inside = root / "ok.pdf"
    inside.write_bytes(b"%PDF-1.7\n")
    outside = tmp_path / "secret.pdf"
    outside.write_bytes(b"%PDF-1.7\n")

    resolved, err = resolve_downloadable_output(_make_job("1", inside), allowed_root=root)
    assert resolved == inside.resolve() and err == ""

    bad_path, err2 = resolve_downloadable_output(_make_job("2", outside), allowed_root=root)
    assert bad_path is None and "超出允许" in err2

    pending, err3 = resolve_downloadable_output(
        _make_job("3", inside, status=JobStatus.QUEUED), allowed_root=root
    )
    assert pending is None and "尚未生成" in err3

    missing, err4 = resolve_downloadable_output(
        _make_job("4", root / "gone.pdf"), allowed_root=root
    )
    assert missing is None and "不存在" in err4


def test_unique_archive_names_and_batch_zip(tmp_path: Path) -> None:
    root = tmp_path / "outputs"
    (root / "a").mkdir(parents=True)
    (root / "b").mkdir(parents=True)
    f1 = root / "a" / "论文.pdf"
    f2 = root / "b" / "论文.pdf"
    f1.write_bytes(b"%PDF-1")
    f2.write_bytes(b"%PDF-2")

    entries = unique_archive_names(
        [_make_job("1", f1), _make_job("2", f2)],
        outputs_root=root,
    )
    assert [name for _, name in entries] == ["论文.pdf", "论文 (1).pdf"]

    zpath = build_batch_zip(entries, root)
    try:
        with zipfile.ZipFile(zpath, "r") as zf:
            assert zf.namelist() == ["论文.pdf", "论文 (1).pdf"]
            assert zf.read("论文.pdf") == b"%PDF-1"
            assert zf.read("论文 (1).pdf") == b"%PDF-2"
    finally:
        zpath.unlink(missing_ok=True)


def test_batch_zip_owns_only_its_new_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "source.pdf"
    source.write_bytes(b"original")
    entries = [(source, "source.pdf")]
    missing = (tmp_path / "missing.pdf", "missing.pdf")
    with pytest.raises(FileNotFoundError):
        build_batch_zip([*entries, missing], tmp_path)
    assert list(tmp_path.iterdir()) == [source]

    fixed = uuid.UUID(int=17)
    monkeypatch.setattr(uuid, "uuid4", lambda: fixed)
    first = build_batch_zip(entries, tmp_path)
    original = first.read_bytes()
    with pytest.raises(FileExistsError):
        build_batch_zip([*entries, missing], tmp_path)
    assert first.read_bytes() == original
    assert source.read_bytes() == b"original"


def test_http_download_routes_auth_unicode_and_zip_cleanup(tmp_path: Path) -> None:
    from nicegui import app

    authorized = {"ok": False}
    with BatchEngine(tmp_path / "state", auto_inspect=False) as engine:
        pdf_a = engine.outputs_dir / "中文报告.pdf"
        pdf_b = engine.outputs_dir / "sub" / "中文报告.pdf"
        pdf_b.parent.mkdir(parents=True)
        pdf_a.write_bytes(b"%PDF-A")
        pdf_b.write_bytes(b"%PDF-B")
        job_a = _make_job("job-a", pdf_a)
        job_b = _make_job("job-b", pdf_b)
        engine.store.add_job(job_a)
        engine.store.add_job(job_b)

        WebResultDelivery.register_routes(engine, is_authorized=lambda _req: authorized["ok"])
        client = TestClient(app)

        # Unauthenticated requests are rejected with 401.
        assert client.get("/api/download/job-a").status_code == 401
        assert client.get("/api/download-all").status_code == 401

        # Authenticated single-file PDF download carries UTF-8 filename and security headers.
        authorized["ok"] = True
        resp = client.get("/api/download/job-a")
        assert resp.status_code == 200
        assert resp.content == b"%PDF-A"
        assert resp.headers["content-type"] == "application/pdf"
        assert resp.headers["cache-control"] == "no-store"
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert quote("中文报告.pdf", safe="") in resp.headers["content-disposition"]

        # Unknown job id returns 404.
        assert client.get("/api/download/does-not-exist").status_code == 404

        # Batch ZIP download serves both disambiguated files and cleans up temp zip.
        zresp = client.get("/api/download-all")
        assert zresp.status_code == 200
        assert zresp.headers["content-type"] == "application/zip"
        with zipfile.ZipFile(io.BytesIO(zresp.content), "r") as zf:
            assert sorted(zf.namelist()) == ["中文报告 (1).pdf", "中文报告.pdf"]
            assert {zf.read(n) for n in zf.namelist()} == {b"%PDF-A", b"%PDF-B"}
        assert not list(engine.outputs_dir.glob("*.caj2pdf.zip.tmp"))

        for header, expected in [
            ("bytes=0-1", 206),
            ("chars=0-1", 400),
            ("bytes=999999-", 416),
        ]:
            response = client.get("/api/download-all", headers={"Range": header})
            assert response.status_code == expected
            if expected == 206:
                assert response.content == b"PK"
            assert not list(engine.outputs_dir.glob("*.caj2pdf.zip.tmp"))

        # Fail after headers, when FileResponse has opened the archive.
        route = next(
            r for r in app.router.routes if isinstance(r, Route) and r.path == "/api/download-all"
        )
        scope: Scope = {
            "type": "http",
            "method": "GET",
            "headers": [],
            "asgi": {"spec_version": "2.4"},
        }

        async def receive() -> Message:
            return {"type": "http.disconnect"}

        async def interrupt(error: type[BaseException]) -> None:
            async def send(message: Message) -> None:
                if message["type"] == "http.response.body":
                    assert message["body"].startswith(b"PK")
                    raise error()

            response = route.endpoint(Request(scope))
            await response(scope, receive, send)

        for failure in (OSError, asyncio.CancelledError):
            with pytest.raises(failure):
                asyncio.run(interrupt(failure))
            assert not list(engine.outputs_dir.glob("*.caj2pdf.zip.tmp"))
        assert pdf_a.read_bytes() == b"%PDF-A"
        assert pdf_b.read_bytes() == b"%PDF-B"


def test_default_data_dir_portable_mode(tmp_path: Path, monkeypatch: object) -> None:
    import sys

    from caj2pdf_py.batch.models import default_data_dir

    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    monkeypatch.delenv("CAJ2PDF_DATA_DIR", raising=False)
    fake_exe = tmp_path / "caj2pdf-py.exe"
    fake_exe.write_bytes(b"")
    (tmp_path / "portable.flag").write_text("portable\n", encoding="utf-8")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(fake_exe))
    assert default_data_dir() == tmp_path.resolve() / "data"

    # Explicit env var still overrides portable.flag.
    custom = tmp_path / "override"
    monkeypatch.setenv("CAJ2PDF_DATA_DIR", str(custom))
    assert default_data_dir() == custom.resolve()
