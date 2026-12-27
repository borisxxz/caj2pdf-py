"""SQLite-backed persistent store for queue items, logs and user settings."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager, suppress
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


class QueueInUseError(RuntimeError):
    """Raised when another process is already scheduling this queue."""

    def __init__(self) -> None:
        super().__init__(
            "此队列正在使用中。请先退出使用该队列的程序，"
            "或用 --data-dir 指定另一个数据目录。"
        )


def _claim_queue(path: Path) -> sqlite3.Connection | None:
    """Hold a separate SQLite writer lock until close or process exit.

    No data is written to this sidecar. Its existence alone is never a lock,
    so an interrupted instance cannot block startup recovery.
    """
    lock = sqlite3.connect(str(path) + ".lock", timeout=0, check_same_thread=False)
    try:
        lock.execute("BEGIN IMMEDIATE")
    except sqlite3.Error as exc:
        lock.close()
        if exc.sqlite_errorcode in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            return None
        raise
    return lock


class BatchStore:
    """Persistent queue. A second store can inspect, but must not recover live work."""

    def __init__(self, db_path: str | Path, *, require_owner: bool = False) -> None:
        self.db_path = Path(db_path).resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._lease = _claim_queue(self.db_path)
        if self._lease is None:
            if require_owner:
                raise QueueInUseError()
            self._conn = sqlite3.connect(
                self.db_path.as_uri() + "?mode=ro", uri=True, check_same_thread=False
            )
            self._conn.row_factory = sqlite3.Row
            return
        try:
            self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=30.0)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.executescript(_SCHEMA_SQL)
            self._conn.commit()
            with self._conn:
                self._conn.execute("BEGIN IMMEDIATE")
                self._recover_interrupted_jobs()
        except BaseException:
            if hasattr(self, "_conn"):
                self._conn.close()
            self._lease.close()
            raise

    def close(self) -> None:
        with self._lock:
            self._conn.close()
            if self._lease is not None:
                self._lease.close()

    def __enter__(self) -> BatchStore:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _recover_interrupted_jobs(self) -> int:
        """Clean up stale temporary files and restore interrupted active tasks on startup."""
        # A copied database can still point at a running worker's staging file.
        # Legacy queues lack this marker. In either case, recover the rows only.
        origin = self._conn.execute(
            "SELECT value FROM settings WHERE key = '_queue_origin'"
        ).fetchone()
        same_queue = origin is not None and Path(origin[0]) == self.db_path
        if not same_queue:
            self._conn.execute(
                "INSERT OR REPLACE INTO settings (key, value) VALUES ('_queue_origin', ?)",
                (str(self.db_path),),
            )
        now = time.time()
        rows = self._conn.execute(
            "SELECT id, status, temp_path FROM jobs "
            "WHERE status IN (?, ?) OR temp_path IS NOT NULL",
            (JobStatus.INSPECTING.value, JobStatus.RUNNING.value),
        ).fetchall()
        recovered = 0
        protected = self._input_paths() if rows and same_queue else set()
        for row in rows:
            job_id = str(row["id"])
            status = str(row["status"])
            temp_path = row["temp_path"]
            if temp_path and same_queue:
                _remove_recorded_temp(str(temp_path), protected)
            elif temp_path:
                self._insert_log_unlocked(
                    job_id, "WARN", "队列位置已变化或来自旧版本，原路径临时文件已保留", now
                )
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
                    job_id, "WARN", "上次转换未完成，已恢复为等待状态", now
                )
                recovered += 1
            elif temp_path:
                self._conn.execute(
                    "UPDATE jobs SET temp_path = NULL, updated_at = ? WHERE id = ?",
                    (now, job_id),
                )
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
        if self._lease is None:
            raise QueueInUseError()
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            # Enqueue stores absolute, resolved paths. Path comparison also handles
            # Windows case variants without SQLite's ASCII-only NOCASE collation.
            yield self._input_paths()

    def _input_paths(self, connection: sqlite3.Connection | None = None) -> set[Path]:
        db = connection if connection is not None else self._conn
        paths = {Path(row[0]) for row in db.execute("SELECT source_path FROM jobs")}
        root = self.db_path.parent
        # A desktop output directory can point into another web job's folder.
        # Preserve managed results during publication and legacy queue cleanup.
        rows = db.execute(
            "SELECT output_path FROM jobs WHERE status = ? AND output_path IS NOT NULL",
            (JobStatus.COMPLETED.value,),
        )
        for (raw,) in rows:
            path = Path(raw).absolute()
            if path.is_relative_to(root / "outputs") or path.is_relative_to(root / "uploads"):
                paths.add(path)
        return paths

    def discard_staging(self, path: str) -> None:
        """Only remove an application's recorded temporary file, never an input."""
        with self.protected_inputs() as protected:
            _remove_recorded_temp(path, protected)

    def discard_partial_upload(self, job_id: str, path: Path) -> None:
        """A desktop user can already have queued the file during streaming."""
        # Upload cancellation can follow engine shutdown. Do not recover jobs or
        # recreate a missing database here. If ownership cannot be checked, keep it.
        if self._lease is None:
            raise QueueInUseError()
        with suppress(sqlite3.Error, OSError):
            url = self.db_path.as_uri() + "?mode=rw"
            with closing(sqlite3.connect(url, uri=True)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                root = self.db_path.parent / "uploads"
                _remove_owned_file(root, job_id, str(path), self._input_paths(db))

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

    def dispatch_candidates(self, limit: int, *, include_queued: bool) -> list[Job]:
        """Read only the head of the waiting queue, not every job's history."""
        states = [JobStatus.PENDING.value]
        if include_queued:
            states.append(JobStatus.QUEUED.value)
        placeholders = ", ".join("?" for _ in states)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM jobs WHERE status IN ({placeholders}) "
                "ORDER BY created_at, rowid LIMIT ?",
                (*states, limit),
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
            self._clean_removed_files([job], remove_uploaded_files)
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
            self._clean_removed_files(jobs, remove_uploaded_files)
        return len(jobs)

    def cleanup_expired(self, now: float | None = None) -> int:
        """Delete expired uploaded tasks and their server-side files (`retention_days`)."""
        cutoff = time.time() if now is None else now
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM jobs WHERE is_uploaded = 1 AND expires_at <= ? "
                "AND status NOT IN (?, ?)",
                (cutoff, JobStatus.INSPECTING.value, JobStatus.RUNNING.value),
            ).fetchall()
            if not rows:
                return 0
            jobs = [_row_to_job(row) for row in rows]
            ids = [(job.id,) for job in jobs]
            self._conn.executemany("DELETE FROM jobs WHERE id = ?", ids)
            self._conn.commit()
            self._clean_removed_files(jobs, True)
        return len(jobs)

    def _clean_removed_files(self, jobs: list[Job], remove_uploads: bool) -> None:
        # Keep _lock held from row removal through cleanup. A converter cannot
        # publish into a just-unregistered web directory in between.
        if not any(j.temp_path or (j.is_uploaded and remove_uploads) for j in jobs):
            return
        root = self.db_path.parent
        with self.protected_inputs() as protected:
            # Clearing a batch can remove both the web result and the local job
            # that uses it as its original. Protect those local inputs too.
            protected.update(Path(j.source_path) for j in jobs if not j.is_uploaded)
            protected.update(
                Path(j.output_path).absolute()
                for j in jobs
                if not j.is_uploaded and j.status is JobStatus.COMPLETED and j.output_path
            )
            for job in jobs:
                if job.temp_path:
                    _remove_recorded_temp(job.temp_path, protected)
                if not (remove_uploads and job.is_uploaded):
                    continue
                _remove_owned_file(root / "uploads", job.id, job.source_path, protected)
                if job.status is JobStatus.COMPLETED and job.output_path:
                    _remove_owned_file(root / "outputs", job.id, job.output_path, protected)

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


def _remove_owned_file(root: Path, job_id: str, raw: str, protected: set[Path]) -> None:
    """Do not follow moved data directories, junctions, or links to another job."""
    path = Path(raw).absolute()
    if path.parent.name != job_id or path.parent.parent != root or path in protected:
        return
    with suppress(OSError, RuntimeError, ValueError):
        if path.resolve() != path:
            return
        path.unlink(missing_ok=True)
        path.parent.rmdir()  # Only if empty. Siblings do not belong to this job.


def _remove_recorded_temp(raw: str, protected: set[Path]) -> None:
    # Recognize current staging names and those used before v0.1.2.
    path = Path(raw).absolute()
    if re.fullmatch(r"\.(?:.+\.)?[0-9a-f]{8,32}\.caj2pdf\.tmp", path.name):
        with suppress(OSError, RuntimeError, ValueError):
            if path not in protected and path.resolve() == path:
                remove_temp_file(path)
