"""SQLite-backed persistent store for queue items, logs and user settings."""

from __future__ import annotations

import json
import shutil
import sqlite3
import threading
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

from .models import (
    BatchSettings,
    ConflictPolicy,
    Job,
    JobLog,
    JobStatus,
    OutputMode,
    QueueStats,
    ThemeMode,
)
from .naming import remove_temp_file

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    source_name TEXT NOT NULL,
    source_path TEXT NOT NULL,
    source_size INTEGER NOT NULL,
    is_uploaded INTEGER NOT NULL DEFAULT 0,
    output_path TEXT,
    temp_path TEXT,
    format TEXT,
    variant TEXT,
    page_count INTEGER,
    has_outline INTEGER,
    bookmark_count INTEGER,
    warning_count INTEGER NOT NULL DEFAULT 0,
    warnings_json TEXT NOT NULL DEFAULT '[]',
    doi TEXT,
    url TEXT,
    note_count INTEGER,
    status TEXT NOT NULL,
    progress REAL NOT NULL DEFAULT 0.0,
    error_message TEXT,
    unsupported_reason TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    expires_at REAL
);

CREATE INDEX IF NOT EXISTS idx_jobs_created_at ON jobs (created_at ASC);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs (status);

CREATE TABLE IF NOT EXISTS job_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    created_at REAL NOT NULL,
    level TEXT NOT NULL,
    message TEXT NOT NULL,
    FOREIGN KEY (job_id) REFERENCES jobs (id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_job_logs_job_id ON job_logs (job_id, id ASC);
"""


class BatchStore:
    """Thread-safe SQLite store for settings, queued documents and per-job logs."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.executescript(_SCHEMA_SQL)
            self._conn.commit()
            self._recover_interrupted_jobs()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> BatchStore:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _recover_interrupted_jobs(self) -> int:
        """Clean up stale temporary files and restore interrupted active tasks on startup."""
        now = time.time()
        rows = self._conn.execute(
            "SELECT id, status, temp_path FROM jobs "
            "WHERE status IN (?, ?) OR temp_path IS NOT NULL",
            (JobStatus.INSPECTING.value, JobStatus.RUNNING.value),
        ).fetchall()
        recovered = 0
        for row in rows:
            job_id = str(row["id"])
            status = str(row["status"])
            temp_path = row["temp_path"]
            if temp_path:
                remove_temp_file(str(temp_path))
            if status == JobStatus.INSPECTING.value:
                self._conn.execute(
                    "UPDATE jobs SET status = ?, temp_path = NULL, progress = 0.0, updated_at = ? "
                    "WHERE id = ?",
                    (JobStatus.PENDING.value, now, job_id),
                )
                self._insert_log_unlocked(job_id, "INFO", "程序重新启动，恢复为待检查状态", now)
                recovered += 1
            elif status == JobStatus.RUNNING.value:
                self._conn.execute(
                    "UPDATE jobs SET status = ?, temp_path = NULL, progress = 0.0, updated_at = ? "
                    "WHERE id = ?",
                    (JobStatus.QUEUED.value, now, job_id),
                )
                self._insert_log_unlocked(
                    job_id, "WARN", "程序上次退出时转换未完成，已清理临时文件并恢复为等待状态", now
                )
                recovered += 1
            elif temp_path:
                self._conn.execute(
                    "UPDATE jobs SET temp_path = NULL, updated_at = ? WHERE id = ?",
                    (now, job_id),
                )
        if rows:
            self._conn.commit()
        return recovered

    # --- Settings ---

    def load_settings(self) -> BatchSettings:
        with self._lock:
            rows = self._conn.execute("SELECT key, value FROM settings").fetchall()
        raw = {str(r["key"]): str(r["value"]) for r in rows}
        defaults = BatchSettings()
        try:
            settings = BatchSettings(
                output_mode=OutputMode(raw.get("output_mode", defaults.output_mode.value)),
                output_dir=raw.get("output_dir", defaults.output_dir),
                naming_pattern=raw.get("naming_pattern", defaults.naming_pattern),
                conflict_policy=ConflictPolicy(
                    raw.get("conflict_policy", defaults.conflict_policy.value)
                ),
                keep_bookmarks=raw.get("keep_bookmarks", "1") not in ("0", "false", "False"),
                allow_damaged=raw.get("allow_damaged", "0") in ("1", "true", "True"),
                font_dir=raw.get("font_dir", defaults.font_dir),
                concurrency=int(raw.get("concurrency", str(defaults.concurrency))),
                theme=ThemeMode(raw.get("theme", defaults.theme.value)),
                access_password=raw.get("access_password", defaults.access_password),
                max_upload_mb=int(raw.get("max_upload_mb", str(defaults.max_upload_mb))),
                retention_days=int(raw.get("retention_days", str(defaults.retention_days))),
            )
        except (ValueError, TypeError):
            return defaults.normalized()
        return settings.normalized()

    def save_settings(self, settings: BatchSettings) -> BatchSettings:
        normalized = settings.normalized()
        pairs = [
            ("output_mode", normalized.output_mode.value),
            ("output_dir", normalized.output_dir),
            ("naming_pattern", normalized.naming_pattern),
            ("conflict_policy", normalized.conflict_policy.value),
            ("keep_bookmarks", "1" if normalized.keep_bookmarks else "0"),
            ("allow_damaged", "1" if normalized.allow_damaged else "0"),
            ("font_dir", normalized.font_dir),
            ("concurrency", str(normalized.concurrency)),
            ("theme", normalized.theme.value),
            ("access_password", normalized.access_password),
            ("max_upload_mb", str(normalized.max_upload_mb)),
            ("retention_days", str(normalized.retention_days)),
        ]
        with self._lock:
            self._conn.executemany(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                pairs,
            )
            self._conn.commit()
        return normalized

    # --- Jobs ---

    def add_job(self, job: Job, initial_log: str | None = None) -> Job:
        self.add_jobs([(job, initial_log)])
        return job

    def add_jobs(self, entries: Sequence[tuple[Job, str | None]]) -> None:
        """Expose a whole selection to the scheduler in one transaction."""
        with self._lock, self._conn:
            self._conn.executemany(
                """
                INSERT INTO jobs (
                    id, created_at, updated_at, source_name, source_path, source_size,
                    is_uploaded, output_path, temp_path, format, variant, page_count,
                    has_outline, bookmark_count, warning_count, warnings_json,
                    doi, url, note_count, status, progress, error_message,
                    unsupported_reason, attempts, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (_job_params(job) for job, _ in entries),
            )
            for job, initial_log in entries:
                if initial_log:
                    self._insert_log_unlocked(job.id, "INFO", initial_log, job.created_at)

    @contextmanager
    def protected_inputs(self) -> Iterator[set[Path]]:
        """Keep queue membership stable through the final file replacement."""
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            # Enqueue stores absolute, resolved paths. Path comparison also handles
            # Windows case variants without SQLite's ASCII-only NOCASE collation.
            rows = self._conn.execute("SELECT source_path FROM jobs")
            yield {Path(row[0]) for row in rows}

    def update_job(self, job: Job, log_entry: tuple[str, str] | None = None) -> Job:
        now = time.time()
        job.updated_at = now
        with self._lock:
            self._conn.execute(
                """
                UPDATE jobs SET
                    updated_at = ?, source_name = ?, source_path = ?, source_size = ?,
                    is_uploaded = ?, output_path = ?, temp_path = ?, format = ?, variant = ?,
                    page_count = ?, has_outline = ?, bookmark_count = ?, warning_count = ?,
                    warnings_json = ?, doi = ?, url = ?, note_count = ?, status = ?,
                    progress = ?, error_message = ?, unsupported_reason = ?, attempts = ?,
                    expires_at = ?
                WHERE id = ?
                """,
                (
                    job.updated_at,
                    job.source_name,
                    job.source_path,
                    job.source_size,
                    1 if job.is_uploaded else 0,
                    job.output_path,
                    job.temp_path,
                    job.format,
                    job.variant,
                    job.page_count,
                    None if job.has_outline is None else (1 if job.has_outline else 0),
                    job.bookmark_count,
                    job.warning_count,
                    json.dumps(job.warnings, ensure_ascii=False),
                    job.doi,
                    job.url,
                    job.note_count,
                    job.status.value,
                    job.progress,
                    job.error_message,
                    job.unsupported_reason,
                    job.attempts,
                    job.expires_at,
                    job.id,
                ),
            )
            if log_entry is not None:
                self._insert_log_unlocked(job.id, log_entry[0], log_entry[1], now)
            self._conn.commit()
        return job

    def get_job(self, job_id: str) -> Job | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return None if row is None else _row_to_job(row)

    def list_jobs(self) -> list[Job]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM jobs ORDER BY created_at ASC, rowid ASC"
            ).fetchall()
        return [_row_to_job(row) for row in rows]

    def delete_job(self, job_id: str, *, remove_uploaded_files: bool = True) -> bool:
        with self._lock:
            row = self._conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                return False
            job = _row_to_job(row)
            self._conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
            self._conn.commit()
        if job.temp_path:
            remove_temp_file(job.temp_path)
        if remove_uploaded_files and job.is_uploaded:
            _cleanup_uploaded_job_files(job)
        return True

    def clear_finished(self, *, remove_uploaded_files: bool = False) -> int:
        """Delete completed, skipped, unsupported and cancelled tasks from the queue."""
        removable = (
            JobStatus.COMPLETED.value,
            JobStatus.SKIPPED.value,
            JobStatus.UNSUPPORTED.value,
            JobStatus.CANCELLED.value,
        )
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM jobs WHERE status IN (?, ?, ?, ?)", removable
            ).fetchall()
            if not rows:
                return 0
            jobs = [_row_to_job(row) for row in rows]
            self._conn.execute("DELETE FROM jobs WHERE status IN (?, ?, ?, ?)", removable)
            self._conn.commit()
        for job in jobs:
            if job.temp_path:
                remove_temp_file(job.temp_path)
            if remove_uploaded_files and job.is_uploaded:
                _cleanup_uploaded_job_files(job)
        return len(jobs)

    def cleanup_expired(self, now: float | None = None) -> int:
        """Delete expired uploaded tasks and their server-side files (`retention_days`)."""
        cutoff = time.time() if now is None else now
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM jobs WHERE expires_at IS NOT NULL AND expires_at <= ? "
                "AND status NOT IN (?, ?)",
                (cutoff, JobStatus.INSPECTING.value, JobStatus.RUNNING.value),
            ).fetchall()
            if not rows:
                return 0
            jobs = [_row_to_job(row) for row in rows]
            ids = [(job.id,) for job in jobs]
            self._conn.executemany("DELETE FROM jobs WHERE id = ?", ids)
            self._conn.commit()
        for job in jobs:
            if job.temp_path:
                remove_temp_file(job.temp_path)
            _cleanup_uploaded_job_files(job)
        return len(jobs)

    # --- Logs & Stats ---

    def add_log(self, job_id: str, level: str, message: str) -> None:
        now = time.time()
        with self._lock:
            exists = self._conn.execute(
                "SELECT 1 FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if exists is None:
                return
            self._insert_log_unlocked(job_id, level, message, now)
            self._conn.commit()

    def list_logs(self, job_id: str, limit: int = 200) -> list[JobLog]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, job_id, created_at, level, message FROM job_logs "
                "WHERE job_id = ? ORDER BY id ASC LIMIT ?",
                (job_id, limit),
            ).fetchall()
        return [
            JobLog(
                id=int(r["id"]),
                job_id=str(r["job_id"]),
                created_at=float(r["created_at"]),
                level=str(r["level"]),
                message=str(r["message"]),
            )
            for r in rows
        ]

    def stats(self) -> QueueStats:
        with self._lock:
            rows = self._conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM jobs GROUP BY status"
            ).fetchall()
        counts = {str(r["status"]): int(r["cnt"]) for r in rows}
        active = counts.get(JobStatus.INSPECTING.value, 0) + counts.get(
            JobStatus.RUNNING.value, 0
        )
        waiting = counts.get(JobStatus.PENDING.value, 0) + counts.get(
            JobStatus.QUEUED.value, 0
        )
        completed = counts.get(JobStatus.COMPLETED.value, 0)
        skipped = counts.get(JobStatus.SKIPPED.value, 0)
        unsupported = counts.get(JobStatus.UNSUPPORTED.value, 0)
        failed = counts.get(JobStatus.FAILED.value, 0)
        cancelled = counts.get(JobStatus.CANCELLED.value, 0)
        total = active + waiting + completed + skipped + unsupported + failed + cancelled
        return QueueStats(
            total=total,
            active=active,
            waiting=waiting,
            completed=completed,
            skipped=skipped,
            unsupported=unsupported,
            failed=failed,
            cancelled=cancelled,
        )

    def _insert_log_unlocked(
        self, job_id: str, level: str, message: str, created_at: float
    ) -> None:
        self._conn.execute(
            "INSERT INTO job_logs (job_id, created_at, level, message) VALUES (?, ?, ?, ?)",
            (job_id, created_at, level, message),
        )


def _job_params(job: Job) -> tuple[object, ...]:
    return (
        job.id,
        job.created_at,
        job.updated_at,
        job.source_name,
        job.source_path,
        job.source_size,
        1 if job.is_uploaded else 0,
        job.output_path,
        job.temp_path,
        job.format,
        job.variant,
        job.page_count,
        None if job.has_outline is None else (1 if job.has_outline else 0),
        job.bookmark_count,
        job.warning_count,
        json.dumps(job.warnings, ensure_ascii=False),
        job.doi,
        job.url,
        job.note_count,
        job.status.value,
        job.progress,
        job.error_message,
        job.unsupported_reason,
        job.attempts,
        job.expires_at,
    )


def _row_to_job(row: sqlite3.Row) -> Job:
    has_outline_raw = row["has_outline"]
    has_outline = None if has_outline_raw is None else bool(int(has_outline_raw))
    try:
        warnings = json.loads(str(row["warnings_json"] or "[]"))
        if not isinstance(warnings, list):
            warnings = []
    except json.JSONDecodeError:
        warnings = []
    return Job(
        id=str(row["id"]),
        created_at=float(row["created_at"]),
        updated_at=float(row["updated_at"]),
        source_name=str(row["source_name"]),
        source_path=str(row["source_path"]),
        source_size=int(row["source_size"]),
        is_uploaded=bool(int(row["is_uploaded"])),
        output_path=None if row["output_path"] is None else str(row["output_path"]),
        temp_path=None if row["temp_path"] is None else str(row["temp_path"]),
        format=None if row["format"] is None else str(row["format"]),
        variant=None if row["variant"] is None else str(row["variant"]),
        page_count=None if row["page_count"] is None else int(row["page_count"]),
        has_outline=has_outline,
        bookmark_count=None if row["bookmark_count"] is None else int(row["bookmark_count"]),
        warning_count=int(row["warning_count"]),
        warnings=[str(w) for w in warnings],
        doi=None if row["doi"] is None else str(row["doi"]),
        url=None if row["url"] is None else str(row["url"]),
        note_count=None if row["note_count"] is None else int(row["note_count"]),
        status=JobStatus(str(row["status"])),
        progress=float(row["progress"]),
        error_message=None if row["error_message"] is None else str(row["error_message"]),
        unsupported_reason=(
            None if row["unsupported_reason"] is None else str(row["unsupported_reason"])
        ),
        attempts=int(row["attempts"]),
        expires_at=None if row["expires_at"] is None else float(row["expires_at"]),
    )


def _cleanup_uploaded_job_files(job: Job) -> None:
    """Remove uploaded input folder and managed output folder for a web job."""
    source_parent = Path(job.source_path).parent
    if source_parent.name == job.id and source_parent.exists():
        shutil.rmtree(source_parent, ignore_errors=True)
    if job.output_path:
        output_parent = Path(job.output_path).parent
        if output_parent.name == job.id and output_parent.exists():
            shutil.rmtree(output_parent, ignore_errors=True)
