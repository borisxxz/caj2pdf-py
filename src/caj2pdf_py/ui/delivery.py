"""Result delivery adapters for desktop (OS open / Explorer reveal) and browser (download).

Desktop mode and browser mode differ in only two places (`HANDOVER.md` section 9):
acquiring input files (`intake.py`) and delivering results (this module).
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from ..batch.models import Job, JobStatus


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
    """Delivers converted PDFs to browser users via HTTP download."""

    is_browser: bool = True

    def download_output(self, job: Job) -> tuple[bool, str]:
        """Trigger a browser file download for a completed PDF."""
        if job.status is not JobStatus.COMPLETED or not job.output_path:
            return False, "该任务尚未生成可下载的 PDF 文件"
        target = Path(job.output_path)
        if not target.is_file():
            return False, "输出文件不存在或已超过保留期被清理"
        from nicegui import ui

        ui.download(target, filename=target.name, media_type="application/pdf")
        return True, f"已开始下载：{target.name}"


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
