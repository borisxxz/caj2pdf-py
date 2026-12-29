"""Result delivery adapters for desktop (OS open / Explorer reveal) and browser (download).

Desktop mode and browser mode differ in only two places (`HANDOVER.md` section 9):
acquiring input files (`intake.py`) and delivering results (this module).
"""

from __future__ import annotations

import datetime as dt
import os
import subprocess
import sys
import uuid
import zipfile
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote

from starlette.requests import Request
from starlette.responses import FileResponse, PlainTextResponse, Response
from starlette.types import Receive, Scope, Send

from ..batch.models import Job, JobStatus
from ..batch.naming import sanitize_filename

if TYPE_CHECKING:
    from ..batch.engine import BatchEngine

_SECURITY_HEADERS: dict[str, str] = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
}
_DOWNLOAD_ROUTE_PREFIX = "/api/download"


def build_content_disposition(filename: str) -> str:
    """Build an RFC 5987 `attachment` header safe for ASCII and Unicode filenames."""
    clean = sanitize_filename(Path(filename).name or "document.pdf")
    clean = clean.replace("\r", "").replace("\n", "").replace('"', "'")
    ascii_fallback = "".join(
        ch if 0x20 <= ord(ch) <= 0x7E and ch not in ('"', "\\", ";") else "_" for ch in clean
    ).strip(" ._")
    if not ascii_fallback:
        suffix = Path(clean).suffix
        safe_suffix = suffix if suffix.isascii() and len(suffix) <= 10 else ".pdf"
        ascii_fallback = f"document{safe_suffix}"
    encoded = quote(clean, safe="")
    return f'attachment; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded}'


def resolve_downloadable_output(
    job: Job,
    *,
    allowed_root: Path | None = None,
) -> tuple[Path | None, str]:
    """Validate and resolve a completed job's PDF output path for safe HTTP delivery."""
    if job.status is not JobStatus.COMPLETED or not job.output_path:
        return None, "该任务尚未生成可下载的 PDF 文件"
    target = Path(job.output_path).resolve(strict=False)
    if allowed_root is not None:
        root = allowed_root.resolve(strict=False)
        if not target.is_relative_to(root):
            return None, "输出路径超出允许的下载目录范围"
    if not target.is_file():
        return None, "输出文件不存在或已超过保留期被清理"
    return target, ""


def unique_archive_names(
    jobs: Sequence[Job],
    *,
    outputs_root: Path | None = None,
) -> list[tuple[Path, str]]:
    """Collect downloadable PDFs paired with collision-free archive basenames."""
    entries: list[tuple[Path, str]] = []
    seen_lower: set[str] = set()
    for job in jobs:
        root = outputs_root if (outputs_root is not None and job.is_uploaded) else None
        target, _ = resolve_downloadable_output(job, allowed_root=root)
        if target is None:
            continue
        base_name = sanitize_filename(target.name)
        stem = Path(base_name).stem or "document"
        suffix = Path(base_name).suffix or ".pdf"
        candidate = f"{stem}{suffix}"
        counter = 1
        while candidate.lower() in seen_lower:
            candidate = f"{stem} ({counter}){suffix}"
            counter += 1
        seen_lower.add(candidate.lower())
        entries.append((target, candidate))
    return entries


def build_batch_zip(entries: Sequence[tuple[Path, str]], temp_dir: Path) -> Path:
    """Pack `(source_path, archive_name)` pairs into a temporary uncompressed ZIP file.

    PDF content streams and embedded images are already compressed (Flate / DCT),
    so `ZIP_STORED` streams quickly with minimal CPU and memory overhead.
    """
    temp_dir.mkdir(parents=True, exist_ok=True)
    zip_path = temp_dir / f".batch-{uuid.uuid4().hex[:12]}.caj2pdf.zip.tmp"
    # Only a successfully created archive belongs to this request. A collision
    # must neither truncate another download nor unlink it during error cleanup.
    archive = zipfile.ZipFile(zip_path, mode="x", compression=zipfile.ZIP_STORED)
    try:
        with archive:
            for source_path, arcname in entries:
                archive.write(source_path, arcname=arcname)
    except BaseException:
        _unlink_quietly(zip_path)
        raise
    return zip_path


def _unlink_quietly(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


class _BatchZipResponse(FileResponse):
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # FileResponse can return early for invalid ranges or raise while sending,
        # bypassing background tasks. Only the temporary batch ZIP is disposable.
        try:
            await super().__call__(scope, receive, send)
        finally:
            _unlink_quietly(Path(self.path))


class DesktopResultDelivery:
    """Delivers results locally by opening PDFs or revealing files in the file manager."""

    is_browser: bool = False

    def open_output(self, job: Job) -> tuple[bool, str]:
        """Open the converted PDF in the system's default viewer."""
        if job.status is not JobStatus.COMPLETED or not job.output_path:
            return False, "该任务尚未生成可打开的 PDF 文件"
        target = Path(job.output_path)
        if not target.is_file():
            return False, f"找不到输出文件：{target}"
        return _open_with_os(target)

    def reveal_in_folder(self, job: Job) -> tuple[bool, str]:
        """Reveal the output PDF (if present) or the input document in the file manager."""
        candidate = (
            Path(job.output_path)
            if job.output_path and Path(job.output_path).exists()
            else Path(job.source_path)
        )
        if not candidate.exists():
            return False, f"文件或目录已不存在：{candidate}"
        return _reveal_with_os(candidate)


class WebResultDelivery:
    """Delivers converted PDFs to browser users via authenticated HTTP downloads."""

    is_browser: bool = True

    @staticmethod
    def download_url(job: Job) -> str:
        """Return the relative HTTP route serving one completed PDF."""
        return f"{_DOWNLOAD_ROUTE_PREFIX}/{quote(job.id, safe='')}"

    @staticmethod
    def download_all_url() -> str:
        """Return the relative HTTP route serving all completed PDFs as a ZIP archive."""
        return f"{_DOWNLOAD_ROUTE_PREFIX}-all"

    def download_output(
        self,
        job: Job,
        *,
        allowed_root: Path | None = None,
    ) -> tuple[bool, str]:
        """Trigger a browser file download for a completed PDF."""
        root = allowed_root if (allowed_root is not None and job.is_uploaded) else None
        target, err = resolve_downloadable_output(job, allowed_root=root)
        if target is None:
            return False, err
        from nicegui import ui

        ui.download(self.download_url(job))
        return True, f"已开始下载：{target.name}"

    def download_all(
        self,
        jobs: Sequence[Job],
        *,
        outputs_root: Path | None = None,
    ) -> tuple[bool, str]:
        """Trigger a browser ZIP download of all currently available completed PDFs."""
        entries = unique_archive_names(jobs, outputs_root=outputs_root)
        if not entries:
            return False, "当前没有可打包下载的已完成 PDF 文件"
        from nicegui import ui

        ui.download(self.download_all_url())
        return True, f"正在打包下载 {len(entries)} 份 PDF..."

    @staticmethod
    def register_routes(
        engine: BatchEngine,
        *,
        is_authorized: Callable[[Request], bool],
    ) -> None:
        """Register `/api/download/{job_id}` and `/api/download-all` on NiceGUI's FastAPI app."""
        from nicegui import app

        # Replace prior routes cleanly when `register_ui` is re-invoked in tests.
        target_paths = {f"{_DOWNLOAD_ROUTE_PREFIX}/{{job_id}}", f"{_DOWNLOAD_ROUTE_PREFIX}-all"}
        app.router.routes[:] = [
            route for route in app.router.routes if getattr(route, "path", None) not in target_paths
        ]

        @app.get(f"{_DOWNLOAD_ROUTE_PREFIX}/{{job_id}}", response_model=None)
        def _download_single(job_id: str, request: Request) -> Response:
            if not is_authorized(request):
                return PlainTextResponse("Unauthorized", status_code=401, headers=_SECURITY_HEADERS)
            job = engine.get_job(job_id)
            if job is None:
                return PlainTextResponse("Not Found", status_code=404, headers=_SECURITY_HEADERS)
            root = engine.outputs_dir if job.is_uploaded else None
            target, err = resolve_downloadable_output(job, allowed_root=root)
            if target is None:
                return PlainTextResponse(err, status_code=404, headers=_SECURITY_HEADERS)
            headers = {
                **_SECURITY_HEADERS,
                "Content-Disposition": build_content_disposition(target.name),
            }
            return FileResponse(path=target, media_type="application/pdf", headers=headers)

        @app.get(f"{_DOWNLOAD_ROUTE_PREFIX}-all", response_model=None)
        def _download_all(request: Request) -> Response:
            if not is_authorized(request):
                return PlainTextResponse("Unauthorized", status_code=401, headers=_SECURITY_HEADERS)
            entries = unique_archive_names(engine.list_jobs(), outputs_root=engine.outputs_dir)
            if not entries:
                return PlainTextResponse(
                    "No completed PDF files available",
                    status_code=404,
                    headers=_SECURITY_HEADERS,
                )
            stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
            archive_name = f"caj2pdf-results-{stamp}.zip"
            zip_path = build_batch_zip(entries, engine.outputs_dir)
            headers = {
                **_SECURITY_HEADERS,
                "Content-Disposition": build_content_disposition(archive_name),
            }
            return _BatchZipResponse(
                path=zip_path,
                media_type="application/zip",
                headers=headers,
            )


def _open_with_os(path: Path) -> tuple[bool, str]:
    try:
        if sys.platform == "win32":
            os.startfile(str(path))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path)])
        return True, f"已打开：{path.name}"
    except OSError as exc:
        return False, f"无法打开文件：{exc.strerror or exc}"


def _reveal_with_os(path: Path) -> tuple[bool, str]:
    try:
        if sys.platform == "win32":
            subprocess.Popen(["explorer.exe", f"/select,{path.resolve()}"])
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", str(path.resolve())])
        else:
            folder = path if path.is_dir() else path.parent
            subprocess.Popen(["xdg-open", str(folder.resolve())])
        return True, f"已在文件夹中定位：{path.name}"
    except OSError as exc:
        return False, f"无法打开所在文件夹：{exc.strerror or exc}"
