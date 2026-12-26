"""Data models and settings for persistent batch inspection and conversion."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

SUPPORTED_EXTENSIONS: frozenset[str] = frozenset(
    {".caj", ".hn", ".kdh", ".c8", ".nh", ".teb", ".pdf", ".caa"}
)
"""Document extensions collected when scanning a folder."""


class JobStatus(StrEnum):
    """Lifecycle state of a queued document task."""

    PENDING = "pending"
    """Enqueued, waiting for metadata inspection."""

    INSPECTING = "inspecting"
    """Currently inspecting format, page count and outline metadata."""

    QUEUED = "queued"
    """Inspected and convertible; waiting for conversion to start."""

    RUNNING = "running"
    """Currently converting to a staged temporary PDF file."""

    COMPLETED = "completed"
    """Converted and atomically moved to its final output path."""

    SKIPPED = "skipped"
    """Skipped because the destination PDF already exists."""

    UNSUPPORTED = "unsupported"
    """Recognized format that has no conversion route in this build."""

    FAILED = "failed"
    """Inspection or conversion failed with an error; retryable."""

    CANCELLED = "cancelled"
    """Cancelled by the user; any temporary file was removed; retryable."""

    def label_zh(self) -> str:
        """Human-readable Chinese status text for the UI."""
        return _STATUS_LABELS[self]

    @property
    def is_active(self) -> bool:
        return self in (JobStatus.INSPECTING, JobStatus.RUNNING)

    @property
    def is_waiting(self) -> bool:
        return self in (JobStatus.PENDING, JobStatus.QUEUED)

    @property
    def is_terminal(self) -> bool:
        return self in (
            JobStatus.COMPLETED,
            JobStatus.SKIPPED,
            JobStatus.UNSUPPORTED,
            JobStatus.FAILED,
            JobStatus.CANCELLED,
        )


_STATUS_LABELS: dict[JobStatus, str] = {
    JobStatus.PENDING: "待检查",
    JobStatus.INSPECTING: "检查中",
    JobStatus.QUEUED: "等待",
    JobStatus.RUNNING: "转换中",
    JobStatus.COMPLETED: "完成",
    JobStatus.SKIPPED: "已跳过",
    JobStatus.UNSUPPORTED: "暂不支持",
    JobStatus.FAILED: "失败",
    JobStatus.CANCELLED: "已取消",
}


class OutputMode(StrEnum):
    """Where converted PDFs are written in desktop mode."""

    SOURCE_DIR = "source_dir"
    """Beside the input document (falls back to managed output dir for uploads)."""

    CUSTOM_DIR = "custom_dir"
    """Inside the configured `output_dir`."""


class ConflictPolicy(StrEnum):
    """How an existing destination PDF is handled before conversion."""

    SKIP = "skip"
    """Skip conversion and keep the existing file untouched (default)."""

    OVERWRITE = "overwrite"
    """Atomically replace the existing file once conversion succeeds."""

    RENAME = "rename"
    """Choose a numbered sibling name such as `paper (1).pdf`."""


class ThemeMode(StrEnum):
    """Color theme preference for the UI."""

    LIGHT = "light"
    DARK = "dark"
    AUTO = "auto"


def default_data_dir() -> Path:
    """Default directory for `queue.db`, uploaded inputs and browser outputs.

    Order of precedence:
    1. `CAJ2PDF_DATA_DIR` environment variable override.
    2. Portable frozen bundle (`portable.flag` next to the executable) -> `<exe_dir>/data`.
    3. Per-user OS application data directory (`%LOCALAPPDATA%\\caj2pdf-py` on Windows).
    """
    override = os.environ.get("CAJ2PDF_DATA_DIR", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        if (exe_dir / "portable.flag").is_file():
            return exe_dir / "data"
    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app_data:
            return Path(local_app_data) / "caj2pdf-py"
    xdg_data = os.environ.get("XDG_DATA_HOME", "").strip()
    if xdg_data:
        return Path(xdg_data) / "caj2pdf-py"
    return Path.home() / ".local" / "share" / "caj2pdf-py"


def detect_default_font_dir() -> str:
    """Locate an installed CAJViewer `Resource/cajfonts` directory if present.

    No fonts are bundled with the application; this only checks standard local
    installation paths on the user's machine when fonts are needed.
    """
    candidates: list[Path] = []
    if sys.platform == "win32":
        roots = [
            os.environ.get("ProgramFiles", r"C:\Program Files"),
            os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
            os.environ.get("LOCALAPPDATA", ""),
            r"D:\Program Files",
            r"D:\Program Files (x86)",
        ]
        for raw_root in roots:
            if not raw_root:
                continue
            ttkn = Path(raw_root) / "TTKN"
            try:
                if not ttkn.is_dir():
                    continue
                subdirs = sorted(ttkn.iterdir(), reverse=True)
            except OSError:
                continue
            for entry in subdirs:
                if entry.name.upper().startswith("CAJVIEWER"):
                    candidates.append(entry / "Resource" / "cajfonts")
    from ..core.bundled_fonts import RESOURCE_SPECS

    required = {spec.filename.lower() for spec in RESOURCE_SPECS[:10]}
    for font_dir in candidates:
        try:
            if not font_dir.is_dir():
                continue
            present = {p.name.lower() for p in font_dir.iterdir() if p.is_file()}
            if required.issubset(present):
                return str(font_dir)
        except OSError:
            continue
    return ""


def resolve_font_dir(configured: str = "") -> str:
    """Use the user's explicit selection, otherwise discover fonts at conversion time."""
    from ..fonts import find_env_font_dir

    return configured.strip() or find_env_font_dir() or detect_default_font_dir()


@dataclass
class BatchSettings:
    """User-configurable batch processing and LAN/web options."""

    output_mode: OutputMode = OutputMode.SOURCE_DIR
    output_dir: str = ""
    naming_pattern: str = "{stem}.pdf"
    conflict_policy: ConflictPolicy = ConflictPolicy.SKIP
    keep_bookmarks: bool = True
    allow_damaged: bool = False
    font_dir: str = ""
    concurrency: int = 2
    theme: ThemeMode = ThemeMode.LIGHT
    access_password: str = ""
    max_upload_mb: int = 200
    retention_days: int = 7

    def normalized(self) -> BatchSettings:
        """Clamp numeric ranges and ensure a valid `.pdf` naming pattern."""
        pattern = self.naming_pattern.strip() or "{stem}.pdf"
        if "{stem}" not in pattern:
            pattern = "{stem}_" + pattern
        if not pattern.lower().endswith(".pdf"):
            pattern += ".pdf"
        concurrency = max(1, min(16, int(self.concurrency)))
        max_upload_mb = max(1, min(4096, int(self.max_upload_mb)))
        retention_days = max(1, min(365, int(self.retention_days)))
        return BatchSettings(
            output_mode=OutputMode(self.output_mode),
            output_dir=self.output_dir.strip(),
            naming_pattern=pattern,
            conflict_policy=ConflictPolicy(self.conflict_policy),
            keep_bookmarks=bool(self.keep_bookmarks),
            allow_damaged=bool(self.allow_damaged),
            font_dir=self.font_dir.strip(),
            concurrency=concurrency,
            theme=ThemeMode(self.theme),
            access_password=self.access_password,
            max_upload_mb=max_upload_mb,
            retention_days=retention_days,
        )


@dataclass
class Job:
    """One document item persisted in the local batch queue."""

    id: str
    created_at: float
    updated_at: float
    source_name: str
    source_path: str
    source_size: int
    is_uploaded: bool = False
    output_path: str | None = None
    temp_path: str | None = None
    format: str | None = None
    variant: str | None = None
    page_count: int | None = None
    has_outline: bool | None = None
    bookmark_count: int | None = None
    warning_count: int = 0
    warnings: list[str] = field(default_factory=list)
    doi: str | None = None
    url: str | None = None
    note_count: int | None = None
    status: JobStatus = JobStatus.PENDING
    progress: float = 0.0
    error_message: str | None = None
    unsupported_reason: str | None = None
    attempts: int = 0
    expires_at: float | None = None

    @property
    def display_format(self) -> str:
        if self.format is None:
            return "—"
        if self.variant and self.variant != self.format:
            return f"{self.format} ({self.variant})"
        return self.format

    @property
    def display_pages(self) -> str:
        if self.page_count is None:
            return "未知" if self.format is not None else "—"
        return str(self.page_count)

    @property
    def display_bookmarks(self) -> str:
        if self.bookmark_count is not None:
            return str(self.bookmark_count)
        if self.has_outline is False:
            return "0"
        return "未知" if self.format is not None else "—"


@dataclass(frozen=True)
class JobLog:
    """Timestamped log entry attached to a queued task."""

    id: int
    job_id: str
    created_at: float
    level: str
    message: str


@dataclass(frozen=True)
class QueueStats:
    """Aggregated counts across the queue for sidebar cards and progress bar."""

    total: int = 0
    active: int = 0
    waiting: int = 0
    completed: int = 0
    skipped: int = 0
    unsupported: int = 0
    failed: int = 0
    cancelled: int = 0

    @property
    def finished(self) -> int:
        return self.completed + self.skipped + self.unsupported + self.failed + self.cancelled

    @property
    def overall_fraction(self) -> float:
        if self.total <= 0:
            return 0.0
        return min(1.0, max(0.0, self.finished / self.total))
