"""File acquisition adapters for desktop (native dialogs/local paths) and browser (uploads).

Desktop mode and browser mode differ in only two places (`HANDOVER.md` section 9):
acquiring input files (this module) and delivering results (`delivery.py`).
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Collection, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from ..batch.engine import BatchEngine
from ..batch.models import SUPPORTED_EXTENSIONS, Job
from ..batch.naming import sanitize_filename

if TYPE_CHECKING:
    from nicegui.elements.upload_files import FileUpload

UPLOAD_CHUNK_BYTES = 64 * 1024


@dataclass(frozen=True)
class IntakeResult:
    """Summary of one file-addition action."""

    added: list[Job]
    rejected: list[str]


def scan_directory(
    directory: str | Path,
    *,
    extensions: Collection[str] | None = SUPPORTED_EXTENSIONS,
) -> list[Path]:
    """Recursively collect supported documents in `directory` in deterministic order.

    Hidden directories (starting with `.`) and staged `.caj2pdf.tmp` files are
    always skipped.  Pass `extensions=None` to include every regular file.
    """
    root = Path(directory).expanduser().resolve()
    if not root.is_dir():
        return []
    allowed = (
        None
        if extensions is None
        else frozenset(ext.lower() for ext in extensions)
    )
    collected: list[Path] = []
    for current_root, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        for filename in sorted(filenames):
            if filename.startswith(".") or filename.endswith(".caj2pdf.tmp"):
                continue
            full_path = Path(current_root) / filename
            if not full_path.is_file():
                continue
            if allowed is not None and full_path.suffix.lower() not in allowed:
                continue
            collected.append(full_path)
    return collected


class DesktopFileIntake:
    """Acquires local files and folders in desktop mode (`pywebview` + local filesystem)."""

    is_browser: bool = False

    def __init__(self, engine: BatchEngine) -> None:
        self.engine = engine

    async def pick_files_dialog(self) -> IntakeResult | None:
        """Open the native pywebview multi-file picker, returning `None` if unavailable."""
        from nicegui import app

        main_window = getattr(app.native, "main_window", None)
        if main_window is None:
            return None
        import webview

        file_types = (
            "CNKI & PDF Documents (*.caj;*.hn;*.kdh;*.c8;*.nh;*.teb;*.pdf;*.caa)",
            "All files (*.*)",
        )
        selected = await main_window.create_file_dialog(
            webview.FileDialog.OPEN,
            allow_multiple=True,
            file_types=file_types,
        )
        if not selected:
            return IntakeResult(added=[], rejected=[])
        return self.add_paths([str(item) for item in selected])

    async def pick_folder_dialog(self) -> IntakeResult | None:
        """Open the native pywebview folder picker, returning `None` if unavailable."""
        from nicegui import app

        main_window = getattr(app.native, "main_window", None)
        if main_window is None:
            return None
        import webview

        selected = await main_window.create_file_dialog(webview.FileDialog.FOLDER)
        if not selected:
            return IntakeResult(added=[], rejected=[])
        folder = str(selected[0]) if isinstance(selected, (list, tuple)) else str(selected)
        return self.add_folder(folder)

    def add_paths(self, raw_paths: Sequence[str | Path]) -> IntakeResult:
        """Enqueue local files or recursively expand local directories."""
        files_to_add: list[Path] = []
        rejected: list[str] = []
        for raw in raw_paths:
            text = str(raw).strip().strip('"')
            if not text:
                continue
            candidate = Path(text).expanduser()
            if not candidate.exists():
                rejected.append(f"路径不存在：{text}")
                continue
            if candidate.is_dir():
                found = scan_directory(candidate)
                if not found:
                    rejected.append(f"文件夹中未找到支持的文档：{candidate.name}")
                else:
                    files_to_add.extend(found)
            elif candidate.is_file():
                files_to_add.append(candidate.resolve())
            else:
                rejected.append(f"不支持的路径类型：{text}")

        added = self.engine.enqueue_files(files_to_add, is_uploaded=False) if files_to_add else []
        return IntakeResult(added=added, rejected=rejected)

    def add_folder(
        self,
        folder: str | Path,
        *,
        include_all_extensions: bool = False,
    ) -> IntakeResult:
        """Scan `folder` and enqueue discovered documents."""
        target = Path(folder).expanduser()
        if not target.exists():
            return IntakeResult(added=[], rejected=[f"文件夹不存在：{folder}"])
        if not target.is_dir():
            return IntakeResult(added=[], rejected=[f"不是文件夹：{folder}"])
        exts = None if include_all_extensions else SUPPORTED_EXTENSIONS
        files = scan_directory(target, extensions=exts)
        if not files:
            return IntakeResult(
                added=[],
                rejected=[f"文件夹中未找到支持的知网/PDF 文档：{target}"],
            )
        added = self.engine.enqueue_files(files, is_uploaded=False)
        return IntakeResult(added=added, rejected=[])


class WebFileIntake:
    """Acquires uploaded files in browser mode with streaming size enforcement."""

    is_browser: bool = True

    def __init__(self, engine: BatchEngine) -> None:
        self.engine = engine

    async def save_upload(self, upload: FileUpload) -> IntakeResult:
        """Stream one browser `FileUpload` to `<uploads_dir>/<job_id>/` and enqueue it."""
        settings = self.engine.get_settings()
        max_bytes = settings.max_upload_mb * 1024 * 1024
        raw_name = Path(upload.name or "document.caj").name
        safe_name = sanitize_filename(raw_name)

        declared_size = upload.size()
        if declared_size > max_bytes:
            return IntakeResult(
                added=[],
                rejected=[
                    f"{raw_name} 超过上传大小上限（{settings.max_upload_mb} MB）"
                ],
            )

        job_id = uuid.uuid4().hex
        job_dir = self.engine.uploads_dir / job_id
        dest_path = job_dir / safe_name

        made_dir = False
        created = False
        queued = False
        written = 0
        try:
            job_dir.mkdir(parents=True, exist_ok=False)
            made_dir = True
            with open(dest_path, "xb") as handle:
                created = True
                async for chunk in upload.iterate(chunk_size=UPLOAD_CHUNK_BYTES):
                    written += len(chunk)
                    if written > max_bytes:
                        raise ValueError(
                            f"{raw_name} 超过上传大小上限（{settings.max_upload_mb} MB）"
                        )
                    handle.write(chunk)
            added = self.engine.enqueue_files(
                [dest_path],
                is_uploaded=True,
                display_names=[raw_name],
                job_ids=[job_id],
            )
            queued = True
            return IntakeResult(added=added, rejected=[])
        except ValueError as exc:
            return IntakeResult(added=[], rejected=[str(exc)])
        except OSError as exc:
            return IntakeResult(
                added=[], rejected=[f"保存上传文件失败（{raw_name}）：{exc.strerror or exc}"]
            )
        finally:
            # A cancelled upload owns only its own partial file. A directory
            # collision, or another file added meanwhile, must remain untouched.
            if created and not queued:
                self.engine.store.discard_partial_upload(job_id, dest_path)
            elif made_dir and not created:
                with suppress(OSError):
                    job_dir.rmdir()
