"""Concurrent batch inspection and conversion scheduler with SQLite persistence."""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Callable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

from ..core.convert import ConversionReport, ConvertOptions, convert, native_font_mode
from ..core.detect import InputFormat, Progress
from ..core.error import (
    Caj2pdfError,
    ErrorKind,
    MalformedError,
    OperationCancelledError,
    invalid,
    unsupported,
)
from ..core.inspect import (
    ApplicationInfoStatus,
    DocumentInfo,
    InspectOptions,
    conversion_supported,
    inspect,
    unsupported_reason,
)
from ..core.iosrc import Cancellation, EventCancellation, FileSource
from ..core.limits import Limits
from ..core.pdf import FontEmbedding
from ..fonts import (
    FontLoadError,
    OpenedFonts,
    font_source_issue,
    open_fonts_from_dir,
    unreadable_font,
)
from ..system_fonts import open_installed_fonts
from .models import (
    BatchSettings,
    ConflictPolicy,
    Job,
    JobLog,
    JobStatus,
    QueueStats,
    default_data_dir,
    resolve_font_dir,
)
from .naming import commit_temp_file, next_available_path, plan_output
from .store import BatchStore

ProgressCallback = Callable[[float], None]
ConverterFn = Callable[
    [Job, Path, Limits, Cancellation, ProgressCallback], ConversionReport | None
]
StateListener = Callable[[], None]

# Bound races with other writers. Existing numbered files don't consume attempts.
_MAX_PUBLICATION_ATTEMPTS = 16


class _EngineProgress(Progress):
    """Bridges core `Progress` callbacks to per-job progress updates and cancellation."""

    def __init__(
        self,
        cancellation: Cancellation,
        on_progress: ProgressCallback | None = None,
    ) -> None:
        self.reported: bool = False
        self.reported_format: InputFormat | None = None
        self._cancellation = cancellation
        self._on_progress = on_progress

    def format(self, format: InputFormat | None) -> None:
        self.reported = True
        self.reported_format = format

    def input_read(self, done: int, total: int) -> None:
        if self._on_progress is not None and total > 0:
            self._on_progress(min(0.99, max(0.0, done / total)))

    def is_cancelled(self) -> bool:
        return self._cancellation.is_cancelled()


def default_converter(
    job: Job,
    temp_path: Path,
    limits: Limits,
    cancellation: Cancellation,
    on_progress: ProgressCallback,
    *,
    keep_bookmarks: bool = True,
    allow_damaged: bool = False,
    font_dir: str = "",
) -> ConversionReport:
    """Convert `job.source_path` into `temp_path` via `core.convert.convert`."""
    if cancellation.is_cancelled():
        raise OperationCancelledError()
    fmt = _parse_format(job.format)
    if fmt is None or not conversion_supported(fmt):
        reason = "target-descriptor" if fmt is InputFormat.CAA else "not-implemented"
        raise unsupported(0, f"conversion unavailable ({reason})")
    progress = _EngineProgress(cancellation, on_progress)
    opened_fonts: OpenedFonts | None = None
    try:
        with FileSource(job.source_path) as source, open(temp_path, "wb") as sink:
            if fmt in (InputFormat.HN, InputFormat.C8):
                mode = native_font_mode(source, limits, progress)
                if mode in (0, 2):
                    cleaned = resolve_font_dir(font_dir)
                    if not cleaned:
                        opened_fonts = open_installed_fonts(limits, cancellation)
                        if opened_fonts is None:
                            raise invalid(
                                "原生文字页需要外部字体目录。未找到可用的中英文字体组合。"
                                "请在「设置」指定完整目录或设置 CAJ2PDF_FONT_DIRS 后重试。"
                                "自备字体目录需同时含 cjk.* 和 latin.*。"
                            )
                    else:
                        try:
                            opened_fonts = open_fonts_from_dir(
                                Path(cleaned),
                                mode,
                                limits,
                                cancellation,
                                embedding=FontEmbedding.SUBSET,
                            )
                        except (FontLoadError, MalformedError) as exc:
                            issue = font_source_issue(Path(cleaned)) or "请检查字体文件是否完整。"
                            action = (
                                "请在「设置」更正字体路径，或清空旧路径后保存并重试。"
                                if font_dir.strip()
                                else "请检查 CAJ2PDF_FONT_DIRS 或在「设置」指定字体目录后重试。"
                            )
                            raise invalid(f"外部字体加载失败：{issue}{action}") from exc
            return convert(
                source,
                sink,
                limits,
                progress,
                ConvertOptions(
                    include_bookmarks=keep_bookmarks,
                    allow_damaged=allow_damaged,
                    fonts=None if opened_fonts is None else opened_fonts.fonts,
                ),
            )
    except Caj2pdfError as exc:
        role = unreadable_font(opened_fonts, exc, limits, cancellation)
        if role:
            raise invalid(
                f"外部字体加载失败：无法读取 {role} 字体。"
                "请检查字体文件是否完整，或在「设置」更换字体目录后重试。"
            ) from exc
        raise
    finally:
        if opened_fonts is not None:
            opened_fonts.close()


def _format_conversion_warnings(report: ConversionReport | None) -> list[str]:
    if report is None:
        return []
    messages: list[str] = []
    if report.substituted_glyphs > 0:
        messages.append(
            f"{report.substituted_glyphs} 个私用区字形使用视觉替代渲染"
            "（原始码位已保留在 PDF ActualText 中）"
        )
    if report.omitted_pages:
        pages = ", ".join(str(p.page_index + 1) for p in report.omitted_pages)
        messages.append(
            f"已用空白页替代 {len(report.omitted_pages)} 个损坏 CAJ 页（第 {pages} 页）"
        )
    return messages


def _parse_format(name: str | None) -> InputFormat | None:
    if not name:
        return None
    try:
        return InputFormat[name]
    except KeyError:
        return None


def _collect_warnings(info: DocumentInfo) -> tuple[int, list[str]]:
    """Extract human-readable warning lines from `DocumentInfo`."""
    messages: list[str] = []
    outline = info.outline
    recorded = outline.recorded_defects()
    for defect in recorded:
        messages.append(str(defect))
    omitted = outline.defects - len(recorded)
    if omitted > 0:
        messages.append(f"{omitted} more HN-A bookmark defects were not listed")
    total_count = outline.defects
    app_report = info.application_info
    if app_report.status is ApplicationInfoStatus.IGNORED and app_report.defect is not None:
        messages.append(str(app_report.defect))
        total_count += 1
    return total_count, messages


def _describe_inspect_error(
    error: Caj2pdfError, progress: _EngineProgress, empty: bool
) -> str:
    if progress.reported and progress.reported_format is None:
        return "文件为空" if empty else "无法识别的文件格式"
    return str(error)


def format_unsupported_detail(format_name: str | None, reason: str | None) -> str:
    """Explain in Chinese why a recognized format is marked `暂不支持`."""
    if reason == "target-descriptor" or format_name == "CAA":
        return "CAA 是指向目标文献的描述文件，不含正文内容，请下载对应的原始文献"
    if format_name == "TEB":
        return "TEB 格式暂不支持转换"
    if reason and reason not in ("not-implemented", "target-descriptor"):
        return f"当前版本暂不支持该文档子特性：{reason}"
    if format_name:
        return f"当前版本已完成 {format_name} 格式识别，转换功能将在后续阶段实现"
    return "当前版本暂不支持该格式转换"


class BatchEngine:
    """Coordinates persistent SQLite tasks, background inspection and batch conversion."""

    def __init__(
        self,
        data_dir: str | Path | None = None,
        *,
        limits: Limits | None = None,
        converter: ConverterFn | None = None,
        has_custom_converter: bool = False,
        auto_inspect: bool = True,
    ) -> None:
        self.data_dir = Path(data_dir) if data_dir is not None else default_data_dir()
        self.uploads_dir = self.data_dir / "uploads"
        self.outputs_dir = self.data_dir / "outputs"
        self.uploads_dir.mkdir(parents=True, exist_ok=True)
        self.outputs_dir.mkdir(parents=True, exist_ok=True)

        self.store = BatchStore(self.data_dir / "queue.db", require_owner=True)
        self.limits = Limits() if limits is None else limits
        self._converter: ConverterFn = default_converter if converter is None else converter
        self._has_custom_converter = has_custom_converter or (converter is not None)
        self._auto_inspect = auto_inspect

        self._cv = threading.Condition()
        self._closed = False
        self._paused = False
        self._conversion_running = False
        # Retrying a selection must not start an unrelated queue under Overwrite.
        self._retries: dict[str, None] = {}
        # Cancellation cannot wait for the scheduler's condition while the
        # scheduler itself is blocked on a database writer.
        self._event_lock = threading.Lock()
        self._active_events: dict[str, threading.Event] = {}
        self._active_futures: dict[str, Future[None]] = {}
        self._listeners: list[StateListener] = []
        self._listeners_lock = threading.Lock()

        self._executor = ThreadPoolExecutor(max_workers=16, thread_name_prefix="caj2pdf-worker")
        self.store.cleanup_expired()
        self._promote_newly_supported_jobs()

        self._coordinator = threading.Thread(
            target=self._coordinator_loop, name="caj2pdf-coordinator", daemon=True
        )
        self._coordinator.start()

    def close(self) -> None:
        """Cancel in-flight work, stop background threads and close SQLite."""
        self._signal_all()
        with self._cv:
            if self._closed:
                return
            self._closed = True
            self._signal_all()
            self._cv.notify_all()
        self._coordinator.join(timeout=5.0)
        self._executor.shutdown(wait=True, cancel_futures=True)
        try:
            # An inspection can finish after the coordinator has exited.
            # Persist its cancellation before the next startup can dispatch it.
            with self._cv:
                self._reap_finished_unlocked()
        finally:
            self.store.close()

    def __enter__(self) -> BatchEngine:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # --- Event subscription for UI ---

    def subscribe(self, listener: StateListener) -> Callable[[], None]:
        with self._listeners_lock:
            self._listeners.append(listener)

        def unsubscribe() -> None:
            with self._listeners_lock:
                if listener in self._listeners:
                    self._listeners.remove(listener)

        return unsubscribe

    def _notify_listeners(self) -> None:
        with self._listeners_lock:
            callbacks = list(self._listeners)
        for callback in callbacks:
            try:
                callback()
            except Exception:
                pass

    # --- Settings ---

    def get_settings(self) -> BatchSettings:
        return self.store.load_settings()

    def update_settings(self, settings: BatchSettings) -> BatchSettings:
        saved = self.store.save_settings(settings)
        with self._cv:
            self._cv.notify_all()
        self._notify_listeners()
        return saved

    # --- Queue Queries ---

    @property
    def is_paused(self) -> bool:
        with self._cv:
            return self._paused

    @property
    def is_running(self) -> bool:
        with self._cv:
            return (self._conversion_running or bool(self._retries)) and not self._paused

    def list_jobs(self) -> list[Job]:
        return self.store.list_jobs()

    def get_job(self, job_id: str) -> Job | None:
        return self.store.get_job(job_id)

    def list_logs(self, job_id: str) -> list[JobLog]:
        return self.store.list_logs(job_id)

    def stats(self) -> QueueStats:
        return self.store.stats()

    # --- Enqueueing ---

    def enqueue_files(
        self,
        paths: Sequence[str | Path],
        *,
        is_uploaded: bool = False,
        display_names: Sequence[str] | None = None,
        job_ids: Sequence[str] | None = None,
    ) -> list[Job]:
        """Add one or more files to the persistent queue and schedule inspection."""
        settings = self.store.load_settings()
        now = time.time()
        expires_at = (
            now + settings.retention_days * 86400.0 if is_uploaded else None
        )
        added: list[Job] = []
        for idx, raw_path in enumerate(paths):
            file_path = Path(raw_path).resolve()
            display_name = (
                display_names[idx]
                if display_names is not None and idx < len(display_names)
                else file_path.name
            )
            job_id = (
                job_ids[idx]
                if job_ids is not None and idx < len(job_ids)
                else uuid.uuid4().hex
            )
            try:
                size = file_path.stat().st_size if file_path.is_file() else 0
            except OSError:
                size = 0
            job = Job(
                id=job_id,
                created_at=now + idx * 1e-6,
                updated_at=now,
                source_name=display_name,
                source_path=str(file_path),
                source_size=size,
                is_uploaded=is_uploaded,
                status=JobStatus.PENDING,
                expires_at=expires_at,
            )
            added.append(job)

        if added:
            self.store.add_jobs([(job, f"已加入队列：{job.source_name}") for job in added])
            with self._cv:
                self._cv.notify_all()
            self._notify_listeners()
        return added

    # --- Scheduler Controls ---

    def start(self) -> None:
        """Start or resume batch inspection and conversion."""
        with self._cv:
            self._promote_newly_supported_jobs()
            self._retries.clear()
            self._paused = False
            self._conversion_running = True
            self._cv.notify_all()
        self._notify_listeners()

    def pause(self) -> None:
        """Pause dispatching new tasks; already running tasks finish unless cancelled."""
        with self._cv:
            self._paused = True
            self._cv.notify_all()
        self._notify_listeners()

    def _signal_one(self, job_id: str) -> bool:
        with self._event_lock:
            event = self._active_events.get(job_id)
            if event is None:
                return False
            event.set()
            return True

    def _signal_all(self) -> set[str]:
        with self._event_lock:
            for event in self._active_events.values():
                event.set()
            return set(self._active_events)

    def cancel_job(self, job_id: str) -> bool:
        """Cancel a waiting or active task until its output has been published."""
        if self._signal_one(job_id):
            return True
        with self._cv:
            if job_id in self._active_futures:
                return self._signal_one(job_id)
            job = self.store.get_job(job_id)
            if job is None or not job.status.is_waiting:
                return False
            self._cancel_waiting(job)
        self._notify_listeners()
        return True

    def _cancel_waiting(self, job: Job) -> None:
        self._retries.pop(job.id, None)
        if job.temp_path:
            self.store.discard_staging(job.temp_path)
            job.temp_path = None
        job.status = JobStatus.CANCELLED
        job.progress = 0.0
        self.store.update_job(job, log_entry=("WARN", "任务在等待阶段被用户取消"))

    def cancel_all(self) -> int:
        """Cancel every waiting and active task."""
        signalled = self._signal_all()
        with self._cv:
            signalled.update(self._signal_all())
            for job in self.store.list_jobs():
                if job.status.is_waiting and job.id not in self._active_futures:
                    self._cancel_waiting(job)
                    signalled.add(job.id)
            self._retries.clear()
            self._conversion_running = False
            self._paused = False
            self._cv.notify_all()
        self._notify_listeners()
        return len(signalled)

    def retry_job(self, job_id: str) -> bool:
        """Re-queue a failed, cancelled, skipped or unsupported task."""
        with self._cv:
            job = self.store.get_job(job_id)
            if job is None or job.status not in (
                JobStatus.FAILED,
                JobStatus.CANCELLED,
                JobStatus.SKIPPED,
                JobStatus.UNSUPPORTED,
            ):
                return False
            if job.temp_path:
                self.store.discard_staging(job.temp_path)
            # A repaired source may have different pages or a different format.
            # Reinspect it, retaining identity, retention and the attempt history.
            pending = Job(
                id=job.id, created_at=job.created_at, updated_at=job.updated_at,
                source_name=job.source_name, source_path=job.source_path,
                source_size=job.source_size, is_uploaded=job.is_uploaded,
                attempts=job.attempts, expires_at=job.expires_at,
            )
            if job_id in self._active_futures:
                # The previous worker may still be notifying listeners. A new
                # cancellation now belongs to the retry, not the old attempt.
                with self._event_lock:
                    self._active_events[job_id] = threading.Event()
            self.store.update_job(pending, log_entry=("INFO", "用户请求重新检查并转换任务"))
            if not self._conversion_running:
                self._retries[job.id] = None
            self._cv.notify_all()
        self._notify_listeners()
        return True

    def retry_failed(self) -> int:
        """Re-queue all failed and cancelled tasks."""
        count = 0
        for job in self.store.list_jobs():
            if job.status in (JobStatus.FAILED, JobStatus.CANCELLED):
                if self.retry_job(job.id):
                    count += 1
        return count

    def remove_job(self, job_id: str) -> bool:
        """Remove a non-active task from the queue (cancels first if waiting)."""
        with self._cv:
            if job_id in self._active_futures:
                return False
            self._retries.pop(job_id, None)
            removed = self.store.delete_job(job_id, remove_uploaded_files=True)
        if removed:
            self._notify_listeners()
        return removed

    def clear_finished(self) -> int:
        with self._cv:
            count = self.store.clear_finished(remove_uploaded_files=True)
        if count:
            self._notify_listeners()
        return count

    def wait_idle(self, timeout: float | None = None) -> bool:
        """Block until no active tasks are running and no dispatchable tasks remain."""
        deadline = None if timeout is None else (time.monotonic() + timeout)
        with self._cv:
            while not self._closed:
                if not self._active_futures and not self._has_dispatchable_work_unlocked():
                    return True
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    self._cv.wait(timeout=min(0.1, remaining))
                else:
                    self._cv.wait(timeout=0.1)
            return True

    # --- Internal Coordinator & Workers ---

    def _is_format_convertible(self, format_name: str | None) -> bool:
        fmt = _parse_format(format_name)
        if fmt is None:
            return False
        if fmt is InputFormat.CAA:
            return False
        if self._has_custom_converter:
            return True
        return conversion_supported(fmt)

    def _promote_newly_supported_jobs(self) -> None:
        """Promote `UNSUPPORTED` jobs to `QUEUED` when a build gains support for their format."""
        for job in self.store.list_jobs():
            if job.status is JobStatus.UNSUPPORTED and self._is_format_convertible(job.format):
                job.status = JobStatus.QUEUED
                job.unsupported_reason = None
                self.store.update_job(
                    job, log_entry=("INFO", f"{job.format} 格式现已支持转换，已加入等待队列")
                )

    def _has_dispatchable_work_unlocked(self) -> bool:
        return not self._paused and bool(self._select_next_jobs(1))

    def _reap_finished_unlocked(self) -> bool:
        done_ids = [jid for jid, future in self._active_futures.items() if future.done()]
        for jid in done_ids:
            self._active_futures.pop(jid)
            with self._event_lock:
                event = self._active_events.pop(jid, None)
            cancelled = event is not None and event.is_set()
            if cancelled or jid in self._retries:
                job = self.store.get_job(jid)
                if job is None or job.status.is_terminal:
                    self._retries.pop(jid, None)
                elif cancelled:
                    # Cancellation can arrive during the transition to
                    # conversion or after a retry was requested.
                    self._cancel_waiting(job)
        return bool(done_ids)

    def _coordinator_loop(self) -> None:
        while True:
            with self._cv:
                if self._closed:
                    return
                dispatched = self._reap_finished_unlocked()
                settings = self.store.load_settings()
                capacity = max(1, settings.concurrency) - len(self._active_futures)
                if not self._paused and capacity > 0:
                    candidates = self._select_next_jobs(capacity)
                    for job, mode in candidates:
                        event = threading.Event()
                        with self._event_lock:
                            self._active_events[job.id] = event
                        if mode == "inspect":
                            job.status = JobStatus.INSPECTING
                            job.progress = 0.0
                            self.store.update_job(job)
                            fut = self._executor.submit(self._run_inspect_worker, job.id, event)
                        else:
                            job.status = JobStatus.RUNNING
                            job.progress = 0.0
                            job.attempts += 1
                            self.store.update_job(job)
                            fut = self._executor.submit(self._run_convert_worker, job.id, event)
                        fut.add_done_callback(lambda _f: self._wake())
                        self._active_futures[job.id] = fut
                        dispatched = True

                # Auto-stop conversion flag once queue drains
                if (
                    self._conversion_running
                    and not self._active_futures
                    and not self._has_dispatchable_work_unlocked()
                ):
                    self._conversion_running = False
                    dispatched = True

                if not dispatched:
                    self._cv.wait(timeout=0.25)
                    continue

            self._notify_listeners()

    def _select_next_jobs(self, limit: int) -> list[tuple[Job, str]]:
        chosen: list[tuple[Job, str]] = []
        for jid in self._retries:
            if jid in self._active_futures:
                continue
            job = self.store.get_job(jid)
            if job is not None and job.status.is_waiting:
                chosen.append((job, "inspect" if job.status is JobStatus.PENDING else "convert"))
                if len(chosen) >= limit:
                    return chosen
        if self._auto_inspect or self._conversion_running:
            # Include enough rows to skip jobs just finishing inspection.
            candidates = self.store.dispatch_candidates(
                limit + len(self._active_futures), include_queued=self._conversion_running
            )
            for job in candidates:
                if job.id in self._active_futures or job.id in self._retries:
                    continue
                mode = "inspect" if job.status is JobStatus.PENDING else "convert"
                chosen.append((job, mode))
                if len(chosen) >= limit:
                    break
        return chosen

    def _wake(self) -> None:
        with self._cv:
            self._cv.notify_all()

    def _run_inspect_worker(self, job_id: str, cancel_event: threading.Event) -> None:
        job = self.store.get_job(job_id)
        if job is None:
            return
        cancellation = EventCancellation(cancel_event)
        progress = _EngineProgress(cancellation)
        source_path = Path(job.source_path)

        try:
            if cancel_event.is_set():
                raise OperationCancelledError()
            if not source_path.exists():
                raise FileNotFoundError(f"找不到源文件: {source_path}")
            if source_path.is_dir():
                raise IsADirectoryError(f"路径是文件夹而非文件: {source_path}")
            job.source_size = source_path.stat().st_size
            with FileSource(source_path) as source:
                info = inspect(
                    source,
                    self.limits,
                    progress,
                    InspectOptions(bookmarks=True),
                )
        except OperationCancelledError:
            job.status = JobStatus.CANCELLED
            job.progress = 0.0
            self.store.update_job(job, log_entry=("WARN", "检查已取消"))
        except Caj2pdfError as exc:
            empty = source_path.is_file() and source_path.stat().st_size == 0
            msg = _describe_inspect_error(exc, progress, empty)
            job.status = JobStatus.FAILED
            job.progress = 0.0
            job.error_message = msg
            self.store.update_job(job, log_entry=("ERROR", f"文档检查失败：{msg}"))
        except OSError as exc:
            msg = exc.strerror or str(exc)
            job.status = JobStatus.FAILED
            job.progress = 0.0
            job.error_message = msg
            self.store.update_job(job, log_entry=("ERROR", f"读取文件失败：{msg}"))
        else:
            job.format = info.format.name
            job.variant = None if info.variant is None else info.variant.as_str()
            job.page_count = info.page_count
            job.has_outline = info.has_outline
            job.bookmark_count = info.bookmark_count
            warning_count, warnings = _collect_warnings(info)
            job.warning_count = warning_count
            job.warnings = warnings
            pkg = info.application_info.info
            if pkg is not None:
                job.doi = pkg.doi
                job.url = pkg.url
                job.note_count = pkg.note_count

            if self._is_format_convertible(job.format):
                job.status = JobStatus.QUEUED
                job.unsupported_reason = None
                job.error_message = None
                job.progress = 0.0
                summary = (
                    f"检查完成：格式 {job.display_format}，页数 {job.display_pages}，"
                    f"书签 {job.display_bookmarks}"
                )
                self.store.update_job(job, log_entry=("INFO", summary))
            else:
                reason = unsupported_reason(info.format) or "not-implemented"
                job.status = JobStatus.UNSUPPORTED
                job.unsupported_reason = reason
                job.error_message = None
                job.progress = 0.0
                detail = format_unsupported_detail(job.format, reason)
                summary = (
                    f"检查完成：格式 {job.display_format}，页数 {job.display_pages}；{detail}"
                )
                self.store.update_job(job, log_entry=("WARN", summary))
        finally:
            self._wake()
            self._notify_listeners()

    def _run_convert_worker(self, job_id: str, cancel_event: threading.Event) -> None:
        job = self.store.get_job(job_id)
        if job is None:
            return
        settings = self.store.load_settings()
        cancellation = EventCancellation(cancel_event)

        def skip_existing(path: Path) -> None:
            job.output_path = str(path)
            job.temp_path = None
            job.status = JobStatus.SKIPPED
            job.progress = 1.0
            job.error_message = None
            self.store.update_job(
                job, log_entry=("INFO", f"目标文件已存在，按设置跳过：{path.name}")
            )

        last_reported = 0.0

        def report_progress(fraction: float) -> None:
            nonlocal last_reported
            clamped = min(0.99, max(0.0, fraction))
            now = time.monotonic()
            if clamped - job.progress >= 0.02 or (now - last_reported) >= 0.15:
                last_reported = now
                job.progress = clamped
                self.store.update_job(job)
                self._notify_listeners()

        conv_report: ConversionReport | None = None
        temp_path: Path | None = None

        def publish(staged: Path, destination: Path, *, overwrite: bool) -> None:
            # Recheck after any SQLite/file-system wait. Cancellation and the
            # final rename share this lock so both cannot report success.
            with self._event_lock:
                if cancel_event.is_set():
                    raise OperationCancelledError()
                commit_temp_file(staged, destination, allow_overwrite=overwrite)
                self._active_events.pop(job_id, None)

        try:
            if cancel_event.is_set():
                raise OperationCancelledError()
            plan = plan_output(job, settings, self.outputs_dir)
            output_path = plan.output_path
            if plan.skip_existing:
                skip_existing(output_path)
                return
            output_path.parent.mkdir(parents=True, exist_ok=True)
            # Only clean up a staging file actually created by this worker.
            with plan.temp_path.open("xb"):
                pass
            temp_path = plan.temp_path
            job.temp_path = str(temp_path)
            job.error_message = None
            self.store.update_job(job, log_entry=("INFO", f"开始转换 -> {output_path.name}"))
            if self._converter is default_converter:
                conv_report = default_converter(
                    job,
                    temp_path,
                    self.limits,
                    cancellation,
                    report_progress,
                    keep_bookmarks=settings.keep_bookmarks,
                    allow_damaged=settings.allow_damaged,
                    font_dir=settings.font_dir,
                )
            else:
                conv_report = self._converter(
                    job, temp_path, self.limits, cancellation, report_progress
                )
            out_size = temp_path.stat().st_size
            for attempt in range(1, _MAX_PUBLICATION_ATTEMPTS + 1):
                if cancel_event.is_set():
                    raise OperationCancelledError()
                try:
                    if settings.conflict_policy is ConflictPolicy.OVERWRITE:
                        # A PDF can join the queue after conversion has started.
                        # Check again at publication, including completed inputs.
                        with self.store.protected_inputs() as inputs:
                            replace = output_path.resolve() not in inputs
                            if not replace:
                                output_path = next_available_path(output_path, avoid=inputs)
                            publish(temp_path, output_path, overwrite=replace)
                    else:
                        publish(temp_path, output_path, overwrite=False)
                    break
                except FileExistsError:
                    # Another worker can publish after planning. Reuse this completed PDF.
                    if settings.conflict_policy is ConflictPolicy.SKIP:
                        skip_existing(output_path)
                        return
                    if attempt == _MAX_PUBLICATION_ATTEMPTS:
                        raise
                    if settings.conflict_policy is ConflictPolicy.OVERWRITE:
                        if output_path == plan.output_path:
                            raise
                        # Recheck the original path against the latest queue. The writer
                        # that claimed our numbered fallback must never be overwritten.
                        output_path = plan.output_path
                        continue
                    if settings.conflict_policy is not ConflictPolicy.RENAME:
                        raise
                    new_path = plan_output(job, settings, self.outputs_dir).output_path
                    if new_path == output_path:
                        raise
                    output_path = new_path
        except OperationCancelledError:
            job.temp_path = None
            job.status = JobStatus.CANCELLED
            job.progress = 0.0
            self.store.update_job(job, log_entry=("WARN", "转换已取消，临时文件已清理"))
        except Caj2pdfError as exc:
            job.temp_path = None
            job.progress = 0.0
            fmt = _parse_format(job.format)
            if fmt is not None and not self._is_format_convertible(job.format):
                reason = unsupported_reason(fmt) or "not-implemented"
                job.status = JobStatus.UNSUPPORTED
                job.unsupported_reason = reason
                self.store.update_job(
                    job,
                    log_entry=("WARN", format_unsupported_detail(job.format, reason)),
                )
            elif exc.kind is ErrorKind.UNSUPPORTED_FORMAT:
                detail_reason = str(exc)
                job.status = JobStatus.UNSUPPORTED
                job.unsupported_reason = detail_reason
                self.store.update_job(
                    job,
                    log_entry=(
                        "WARN",
                        format_unsupported_detail(job.format, detail_reason),
                    ),
                )
            else:
                job.status = JobStatus.FAILED
                # A configuration error belongs to the external fonts, not the input file.
                job.error_message = (
                    exc.reason
                    if exc.reason.startswith(("外部字体加载失败", "原生文字页需要"))
                    else str(exc)
                )
                self.store.update_job(job, log_entry=("ERROR", f"转换失败：{job.error_message}"))
        except OSError as exc:
            job.temp_path = None
            job.progress = 0.0
            msg = exc.strerror or str(exc)
            job.status = JobStatus.FAILED
            job.error_message = msg
            self.store.update_job(job, log_entry=("ERROR", f"文件写入失败：{msg}"))
        except Exception as exc:  # pragma: no cover - defensive safety net
            job.temp_path = None
            job.progress = 0.0
            job.status = JobStatus.FAILED
            job.error_message = str(exc)
            self.store.update_job(job, log_entry=("ERROR", f"未预期的转换异常：{exc}"))
        else:
            job.temp_path = None
            job.output_path = str(output_path)
            job.status = JobStatus.COMPLETED
            job.progress = 1.0
            job.error_message = None
            warn_messages = _format_conversion_warnings(conv_report)
            if warn_messages:
                existing = set(job.warnings)
                for msg in warn_messages:
                    if msg not in existing:
                        job.warnings.append(msg)
                        existing.add(msg)
                job.warning_count = max(job.warning_count, len(job.warnings))
            self.store.update_job(
                job,
                log_entry=("INFO", f"转换完成：{output_path.name}（{out_size:,} 字节）"),
            )
            for msg in warn_messages:
                self.store.add_log(job.id, "WARN", msg)
        finally:
            if job.status is not JobStatus.COMPLETED and temp_path is not None:
                self.store.discard_staging(str(temp_path))
            self._wake()
            self._notify_listeners()
