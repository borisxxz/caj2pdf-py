"""Regression checks for isolated retries and ownership of managed files."""

from __future__ import annotations

import asyncio
import ctypes
import os
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import AsyncIterator
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest
from pypdf import PdfReader, PdfWriter

from caj2pdf_py.batch import (
    BatchEngine,
    BatchSettings,
    BatchStore,
    ConflictPolicy,
    Job,
    JobStatus,
    OutputMode,
)
from caj2pdf_py.batch.store import QueueInUseError
from caj2pdf_py.cli import EXIT_FAILURE, main
from caj2pdf_py.ui.intake import WebFileIntake


def _pdf(path: Path, pages: int = 1) -> bytes:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=300, height=400)
    writer.write(str(path))
    return path.read_bytes()


def _job(path: Path, name: str, status: JobStatus) -> Job:
    return Job(
        id=name,
        source_name=path.name,
        source_path=str(path),
        source_size=1,
        created_at=time.time(),
        updated_at=time.time(),
        status=status,
    )


def test_overwrite_does_not_expand_tokens_from_the_source_name(tmp_path: Path) -> None:
    source = tmp_path / "report-{format}.pdf"
    unrelated = tmp_path / "report-PDF.pdf"
    original = _pdf(source)
    existing = _pdf(unrelated, pages=2)
    with BatchEngine(tmp_path / "data", auto_inspect=False) as engine:
        engine.update_settings(BatchSettings(conflict_policy=ConflictPolicy.OVERWRITE))
        job = engine.enqueue_files([source])[0]
        engine.start()
        assert engine.wait_idle(10)
        result = engine.get_job(job.id)
        assert result.status == JobStatus.COMPLETED
        assert unrelated.read_bytes() == existing
        assert source.read_bytes() == original
        assert Path(result.output_path) == tmp_path / "report-{format}.converted.pdf"
        assert Path(result.output_path).read_bytes() == original


@pytest.mark.parametrize("cleanup", ["remove", "finished", "expired"])
def test_cleanup_preserves_queued_inputs_and_unrelated_files(tmp_path: Path, cleanup: str) -> None:
    uploaded = tmp_path / "uploads" / "web1" / "source.pdf"
    result = tmp_path / "outputs" / "web1" / "result.pdf"
    uploaded.parent.mkdir(parents=True)
    result.parent.mkdir(parents=True)
    _pdf(uploaded)
    original = _pdf(result)
    note = uploaded.with_name("notes.txt")
    note.write_bytes(b"user file")
    with BatchStore(tmp_path / "queue.db") as store:
        web = _job(uploaded, "web1", JobStatus.COMPLETED)
        web.is_uploaded = True
        web.expires_at = 1
        web.output_path = str(result)
        store.add_job(web)
        store.add_job(_job(result, "local", JobStatus.QUEUED))
        if cleanup == "remove":
            assert store.delete_job(web.id)
        elif cleanup == "finished":
            assert store.clear_finished(remove_uploaded_files=True) == 1
        else:
            assert store.cleanup_expired(now=2) == 1
        assert store.get_job("local") is not None
        assert store.get_job(web.id) is None
        assert not uploaded.exists()
        assert result.read_bytes() == original
        assert note.read_bytes() == b"user file"


def test_cleanup_only_removes_owned_files_inside_this_data_directory(tmp_path: Path) -> None:
    with BatchStore(tmp_path / "queue.db") as store:
        for kind in ("finished", "skipped", "relocated"):
            root = tmp_path / "old-data" if kind == "relocated" else tmp_path
            src = root / "uploads" / kind / "source.pdf"
            out = root / "outputs" / kind / "result.pdf"
            for path in (src, out):
                path.parent.mkdir(parents=True)
                _pdf(path)
            state = JobStatus.SKIPPED if kind == "skipped" else JobStatus.COMPLETED
            web = _job(src, kind, state)
            web.is_uploaded = True
            web.output_path = str(out)
            store.add_job(web)
            assert store.delete_job(web.id)
            assert src.exists() == (kind == "relocated")
            assert out.exists() == (kind != "finished")
            if kind == "finished":
                assert not src.parent.exists() and not out.parent.exists()


@pytest.mark.parametrize("action", ["remove", "finished", "expired"])
@pytest.mark.parametrize("legacy", [False, True])
def test_web_cleanup_keeps_desktop_results_even_under_managed_folder(
    tmp_path: Path, action: str, legacy: bool
) -> None:
    with BatchEngine(tmp_path / "data", auto_inspect=False) as engine:
        src = engine.uploads_dir / "web" / "same.pdf"
        src.parent.mkdir()
        original = _pdf(src)
        local = tmp_path / "same.pdf"
        replacement = _pdf(local, pages=2)
        web = engine.enqueue_files([src], is_uploaded=True, job_ids=["web"])[0]
        engine.start()
        assert engine.wait_idle(10)
        target = Path(engine.get_job(web.id).output_path)
        if legacy:
            # Older versions can have two completed rows for the same output.
            target.write_bytes(replacement)
            job = _job(local, "local", JobStatus.COMPLETED)
            job.output_path = str(target)
            engine.store.add_job(job)
            result = target
        else:
            engine.update_settings(
                BatchSettings(
                    output_mode=OutputMode.CUSTOM_DIR,
                    output_dir=str(target.parent),
                    conflict_policy=ConflictPolicy.OVERWRITE,
                )
            )
            job = engine.enqueue_files([local])[0]
            engine.start()
            assert engine.wait_idle(10)
            result = Path(engine.get_job(job.id).output_path)
            assert result != target and target.read_bytes() == original
        if action == "remove":
            assert engine.remove_job(web.id)
        elif action == "finished":
            assert engine.clear_finished() == 2
        else:
            assert engine.store.cleanup_expired(web.expires_at + 1) == 1
        assert result.read_bytes() == replacement
        assert local.read_bytes() == replacement
        assert not src.exists()


@pytest.mark.parametrize("automatic", [False, True])
def test_retry_after_missing_input_inspects_and_finishes(tmp_path: Path, automatic: bool) -> None:
    source = tmp_path / "missing.pdf"
    with BatchEngine(tmp_path / "state", auto_inspect=automatic) as engine:
        item = engine.enqueue_files([source])[0]
        engine.start()
        assert engine.wait_idle(10)
        assert engine.get_job(item.id).status == JobStatus.FAILED
        before = _pdf(source, pages=2)
        assert engine.retry_failed() == 1
        assert engine.wait_idle(10)
        retried = engine.get_job(item.id)
        assert retried.status == JobStatus.COMPLETED
        assert retried.page_count == 2
        assert retried.error_message is None
        assert Path(retried.output_path).read_bytes() == before
        assert source.read_bytes() == before


def test_desktop_publication_waits_for_web_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "uploads" / "web" / "doc.pdf"
    target = tmp_path / "outputs" / "web" / "doc.pdf"
    source.parent.mkdir(parents=True)
    target.parent.mkdir(parents=True)
    _pdf(source)
    _pdf(target)
    with BatchStore(tmp_path / "queue.db") as store:
        web = _job(source, "web", JobStatus.COMPLETED)
        web.is_uploaded = True
        web.output_path = str(target)
        store.add_job(web)
        entered, publishing = threading.Event(), threading.Event()
        clean = store._clean_removed_files

        def publish() -> None:
            assert entered.wait(10)
            publishing.set()
            with store.protected_inputs():
                target.parent.mkdir(exist_ok=True)
                target.write_bytes(b"new result")

        def delayed_cleanup(jobs, remove_uploads):
            entered.set()
            assert publishing.wait(10)
            # While inside cleanup, the previous output must still be visible.
            assert target.read_bytes().startswith(b"%PDF")
            clean(jobs, remove_uploads)

        monkeypatch.setattr(store, "_clean_removed_files", delayed_cleanup)
        worker = threading.Thread(target=publish)
        worker.start()
        assert store.delete_job(web.id)
        worker.join(timeout=10)
        assert target.read_bytes() == b"new result"


def test_retry_one_does_not_run_unselected_waiting_jobs(tmp_path: Path) -> None:
    output = tmp_path / "out"
    output.mkdir()
    source, other = tmp_path / "selected.pdf", tmp_path / "other.pdf"
    _pdf(source)
    _pdf(other)
    selected_target = output / source.name
    other_target = output / other.name
    selected_target.write_bytes(b"old")
    other_target.write_bytes(b"keep this version")
    settings = BatchSettings(output_mode=OutputMode.CUSTOM_DIR, output_dir=str(output))
    with BatchEngine(tmp_path / "state") as engine:
        engine.update_settings(settings)
        first = engine.enqueue_files([source])[0]
        engine.start()
        assert engine.wait_idle(10)
        assert engine.get_job(first.id).status == JobStatus.SKIPPED
        waiting = engine.enqueue_files([other])[0]
        assert engine.wait_idle(10)
        replacement = _pdf(source, pages=2)
        settings.conflict_policy = ConflictPolicy.OVERWRITE
        engine.update_settings(settings)
        assert engine.retry_job(first.id)
        assert engine.wait_idle(10)
        assert other_target.read_bytes() == b"keep this version"
        assert engine.get_job(waiting.id).status == JobStatus.QUEUED
        assert engine.get_job(first.id).status == JobStatus.COMPLETED
        assert engine.get_job(first.id).page_count == len(PdfReader(selected_target).pages) == 2
        assert source.read_bytes() == replacement
        assert not list(output.glob("*.tmp"))


@pytest.mark.parametrize("automatic", [False, True])
@pytest.mark.parametrize("race", [False, True])
def test_retry_overwrite_preserves_a_newly_queued_input_at_the_skipped_path(
    tmp_path: Path, automatic: bool, race: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from caj2pdf_py.batch import engine as scheduler

    output = tmp_path / "out"
    output.mkdir()
    source = tmp_path / "paper.pdf"
    target = output / source.name
    numbered = output / "paper (1).pdf"
    original = _pdf(source)
    other = _pdf(target, pages=2)
    commit = scheduler.commit_temp_file

    def publish(stage, destination, *, allow_overwrite):
        if race and destination == numbered:
            # Another writer claims the free name between planning and publication.
            with destination.open("xb") as stream:
                stream.write(b"another writer")
        commit(stage, destination, allow_overwrite=allow_overwrite)

    monkeypatch.setattr(scheduler, "commit_temp_file", publish)
    settings = BatchSettings(output_mode=OutputMode.CUSTOM_DIR, output_dir=str(output))
    with BatchEngine(tmp_path / "state", auto_inspect=automatic) as engine:
        engine.update_settings(settings)
        first = engine.enqueue_files([source])[0]
        engine.start()
        assert engine.wait_idle(10)
        assert engine.get_job(first.id).status == JobStatus.SKIPPED

        # The old output became an input while the queue was idle.
        waiting = engine.enqueue_files([target])[0]
        assert engine.wait_idle(10)
        expected = JobStatus.QUEUED if automatic else JobStatus.PENDING
        assert engine.get_job(waiting.id).status == expected
        settings.conflict_policy = ConflictPolicy.OVERWRITE
        engine.update_settings(settings)
        assert engine.retry_job(first.id)
        assert engine.wait_idle(10)

        result = engine.get_job(first.id)
        assert result.status == JobStatus.COMPLETED, result.error_message
        if race:
            assert numbered.read_bytes() == b"another writer"
        assert Path(result.output_path) == (output / "paper (2).pdf" if race else numbered)
        assert Path(result.output_path).read_bytes() == original
        assert source.read_bytes() == original
        assert target.read_bytes() == other
        assert engine.get_job(waiting.id).status == expected
        assert not (output / "paper.converted.pdf").exists()
        assert not list(output.glob("*.tmp"))


@pytest.mark.parametrize("stop", ["busy", "cancel", "permission"])
def test_protected_overwrite_stops_without_losing_files(
    tmp_path: Path, stop: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from caj2pdf_py.batch import engine as scheduler

    source = tmp_path / "paper.pdf"
    target = tmp_path / "paper.converted.pdf"
    original = _pdf(source)
    other = _pdf(target, pages=2)
    attempted: list[Path] = []
    commit = scheduler.commit_temp_file
    available = scheduler.next_available_path

    def choose(base, *, avoid):
        candidate = available(base, avoid=avoid)
        if stop == "cancel" and attempted:
            assert engine.cancel_job(first.id)
        return candidate

    def publish(stage, destination, *, allow_overwrite):
        attempted.append(destination)
        if stop == "permission":
            raise PermissionError("write denied")
        with destination.open("xb") as stream:
            stream.write(b"occupied")
        commit(stage, destination, allow_overwrite=allow_overwrite)

    monkeypatch.setattr(scheduler, "next_available_path", choose)
    monkeypatch.setattr(scheduler, "commit_temp_file", publish)
    with BatchEngine(tmp_path / "state", auto_inspect=False) as engine:
        first = engine.enqueue_files([source])[0]
        engine.start()
        assert engine.wait_idle(10)
        assert engine.get_job(first.id).status == JobStatus.SKIPPED
        waiting = engine.enqueue_files([target])[0]
        engine.update_settings(BatchSettings(conflict_policy=ConflictPolicy.OVERWRITE))
        assert engine.retry_job(first.id)
        assert engine.wait_idle(10)

        result = engine.get_job(first.id)
        assert result.status == (JobStatus.CANCELLED if stop == "cancel" else JobStatus.FAILED)
        assert len(attempted) == (scheduler._MAX_PUBLICATION_ATTEMPTS if stop == "busy" else 1)
        if stop == "permission":
            assert "write denied" in result.error_message
            assert not attempted[0].exists()
        else:
            assert all(path.read_bytes() == b"occupied" for path in attempted)
        assert engine.get_job(waiting.id).status == JobStatus.PENDING
        assert source.read_bytes() == original
        assert target.read_bytes() == other
        assert result.temp_path is None
        assert not list(tmp_path.glob("*.tmp"))


def test_retry_cancelled_batch_preserves_pending_and_reset_state(tmp_path: Path) -> None:
    with BatchEngine(tmp_path / "state", auto_inspect=False) as engine:
        paths = [tmp_path / f"{n}.pdf" for n in range(4)]
        for path in paths:
            _pdf(path)
        jobs = engine.enqueue_files(paths)
        for job in jobs[:3]:
            assert engine.cancel_job(job.id)
        assert engine.retry_failed() == 3
        assert engine.wait_idle(10)
        assert engine.stats().completed == 3
        assert engine.get_job(jobs[-1].id).status == JobStatus.PENDING
        assert not engine.is_running
        assert not (tmp_path / "3.converted.pdf").exists()
        engine.start()
        assert engine.wait_idle(10)
        assert engine.stats().completed == 4


@pytest.mark.parametrize("close_now", [False, True])
@pytest.mark.parametrize("cancel_all", [False, True])
def test_cancel_as_inspection_finishes_never_dispatches_conversion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel_all: bool, close_now: bool
) -> None:
    from caj2pdf_py.batch import engine as scheduler

    source = tmp_path / "original.pdf"
    original = _pdf(source)
    target = tmp_path / "original.converted.pdf"
    previous = _pdf(target, pages=2)
    ready, release = threading.Event(), threading.Event()
    inspect = scheduler.inspect

    def finish_late(*args, **kwargs):
        info = inspect(*args, **kwargs)
        ready.set()
        assert release.wait(10)
        return info

    monkeypatch.setattr(scheduler, "inspect", finish_late)
    with BatchEngine(tmp_path / "state", auto_inspect=False) as engine:
        engine.update_settings(BatchSettings(conflict_policy=ConflictPolicy.OVERWRITE))
        item = engine.enqueue_files([source])[0]
        engine.start()
        try:
            assert ready.wait(10)
            if cancel_all:
                assert engine.cancel_all() == 1
            else:
                assert engine.cancel_job(item.id)
            if close_now:
                thread = threading.Thread(target=engine.close)
                thread.start()
                engine._coordinator.join(timeout=5)
                assert not engine._coordinator.is_alive()
        finally:
            release.set()
        if close_now:
            thread.join(timeout=10)
            assert not thread.is_alive()
        else:
            assert engine.wait_idle(10)
    with BatchEngine(tmp_path / "state", auto_inspect=False) as reopened:
        assert reopened.get_job(item.id).status == JobStatus.CANCELLED
        reopened.start()
        assert reopened.wait_idle(10)
        assert target.read_bytes() == previous
        assert source.read_bytes() == original


def test_cancelling_a_retry_before_the_old_worker_returns(tmp_path: Path) -> None:
    source = tmp_path / "retry.pdf"
    original = _pdf(source)
    output = tmp_path / "retry.converted.pdf"
    old = _pdf(output, pages=2)
    ready, release = threading.Event(), threading.Event()
    started = []

    def fail_once(job, temp, *_args):
        started.append(job.id)
        if len(started) == 1:
            raise ValueError("transient")
        temp.write_bytes(original)

    with BatchEngine(tmp_path / "state", auto_inspect=False, converter=fail_once) as engine:
        engine.update_settings(BatchSettings(conflict_policy=ConflictPolicy.OVERWRITE))
        item = engine.enqueue_files([source])[0]

        def hold_notification() -> None:
            if (
                threading.current_thread().name.startswith("caj2pdf-worker")
                and engine.get_job(item.id).status == JobStatus.FAILED
            ):
                ready.set()
                release.wait(10)

        unsubscribe = engine.subscribe(hold_notification)
        engine.start()
        try:
            assert ready.wait(10)
            assert engine.retry_job(item.id)
            assert engine.cancel_job(item.id)
        finally:
            unsubscribe()
            release.set()
        assert engine.wait_idle(10)
        assert engine.get_job(item.id).status == JobStatus.CANCELLED
        assert started == [item.id]
        assert output.read_bytes() == old and source.read_bytes() == original


def test_opening_a_busy_queue_cannot_recover_live_work(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    ready, release = threading.Event(), threading.Event()
    source = tmp_path / "source.pdf"
    original = _pdf(source)
    state = tmp_path / "state"

    def hold_conversion(_job, temp, *_args):
        temp.write_bytes(original)
        ready.set()
        assert release.wait(10)

    with BatchEngine(state, auto_inspect=False, converter=hold_conversion) as engine:
        item = engine.enqueue_files([source])[0]
        engine.start()
        try:
            assert ready.wait(10)
            path = Path(engine.get_job(item.id).temp_path)
            with BatchStore(state / "queue.db") as observer:
                assert observer.get_job(item.id).status == JobStatus.RUNNING
                with pytest.raises(sqlite3.OperationalError):
                    observer.delete_job(item.id)
            with pytest.raises(QueueInUseError):
                BatchEngine(state)
            assert main(["web", "--no-open", "--data-dir", str(state)]) == EXIT_FAILURE
            assert "--data-dir" in capsys.readouterr().err
            if sys.platform == "win32":
                notices = []
                user32 = SimpleNamespace(MessageBoxW=lambda *args: notices.append(args[1]))
                monkeypatch.setattr(ctypes, "windll", SimpleNamespace(user32=user32))
                assert main(["gui", "--data-dir", str(state)]) == EXIT_FAILURE
                assert len(notices) == 1 and "--data-dir" in notices[0]
            assert path.read_bytes() == original
        finally:
            release.set()
        assert engine.wait_idle(10)
        assert engine.get_job(item.id).status == JobStatus.COMPLETED
    with BatchEngine(state) as reopened:
        assert reopened.get_job(item.id).status == JobStatus.COMPLETED


def test_crashed_owner_releases_queue_without_manual_lock_removal(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[2]
    state = tmp_path / "state"
    db = state / "queue.db"
    source = tmp_path / "input.pdf"
    original = _pdf(source)
    temp = tmp_path / ".doc.abcdef12.caj2pdf.tmp"
    code = """
import os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from caj2pdf_py.batch import BatchStore, Job, JobStatus
store = BatchStore(sys.argv[2])
Path(sys.argv[4]).write_bytes(b'partial')
store.add_job(Job(id='test', created_at=1, updated_at=1, source_name='input.pdf',
                  source_path=sys.argv[3], source_size=1, temp_path=sys.argv[4],
                  status=JobStatus.RUNNING))
print('ready', flush=True)
sys.stdin.readline()
os._exit(0)
"""
    with subprocess.Popen(
        [
            sys.executable, "-I", "-B", "-c", code,
            str(root / "src"), str(db), str(source), str(temp),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        cwd=tmp_path,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    ) as child:
        try:
            assert child.stdout.readline().strip() == b"ready"
            with pytest.raises(QueueInUseError):
                BatchEngine(state)
            assert temp.exists()
        finally:
            child.communicate(input=b"stop\n", timeout=10)
    assert child.returncode == 0
    with BatchStore(db) as recovered:
        assert recovered.get_job("test").status == JobStatus.QUEUED
        assert not temp.exists()
    assert source.read_bytes() == original


@pytest.mark.parametrize("mode", ["uploaded", "desktop", "custom"])
def test_reopening_a_queue_backup_cannot_delete_another_instances_live_output(
    tmp_path: Path, mode: str
) -> None:
    live = tmp_path / "live"
    backup = tmp_path / "copy"
    backup.mkdir()
    source = (
        live / "uploads" / "web" / "source.pdf"
        if mode == "uploaded" else tmp_path / "source.pdf"
    )
    source.parent.mkdir(parents=True, exist_ok=True)
    original = _pdf(source)
    ready, release = threading.Event(), threading.Event()

    def hold_conversion(_item, temp, *_args):
        temp.write_bytes(original)
        ready.set()
        assert release.wait(10)

    with BatchEngine(live, auto_inspect=False, converter=hold_conversion) as engine:
        if mode == "custom":
            engine.update_settings(
                BatchSettings(output_mode=OutputMode.CUSTOM_DIR, output_dir=str(tmp_path / "out"))
            )
        item = engine.enqueue_files(
            [source], job_ids=["web"], is_uploaded=mode == "uploaded"
        )[0]
        engine.start()
        try:
            assert ready.wait(10)
            staging = Path(engine.get_job(item.id).temp_path)
            with closing(sqlite3.connect(backup / "queue.db")) as copied:
                engine.store._conn.backup(copied)
            with BatchEngine(backup, auto_inspect=False) as restored:
                pending = restored.get_job(item.id)
                assert pending.status == JobStatus.QUEUED and pending.temp_path is None
                assert any("已保留" in log.message for log in restored.list_logs(item.id))
                assert restored.remove_job(item.id)
            assert staging.read_bytes() == original
        finally:
            release.set()
        assert engine.wait_idle(10)
        assert engine.get_job(item.id).status == JobStatus.COMPLETED
        assert source.read_bytes() == original


def test_cancel_while_publication_waits_for_a_second_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "doc.pdf"
    before = _pdf(source)
    target = tmp_path / "doc.converted.pdf"
    old = _pdf(target, pages=2)
    ready, release, blocked = threading.Event(), threading.Event(), threading.Event()
    waiting, cancelled = threading.Event(), threading.Event()

    def hold_conversion(_job, temp, *_args):
        temp.write_bytes(before)
        ready.set()
        assert release.wait(10)

    with BatchEngine(tmp_path / "data", auto_inspect=False, converter=hold_conversion) as engine:
        engine.update_settings(BatchSettings(conflict_policy=ConflictPolicy.OVERWRITE))
        item = engine.enqueue_files([source])[0]
        get_settings = engine.store.load_settings

        def observe_wait():
            if blocked.is_set():
                waiting.set()
            return get_settings()

        def cancel():
            if engine.cancel_job(item.id):
                cancelled.set()

        monkeypatch.setattr(engine.store, "load_settings", observe_wait)
        engine.start()
        assert ready.wait(10)
        writer = sqlite3.connect(engine.store.db_path)
        try:
            writer.execute("BEGIN IMMEDIATE")
            engine.store._conn.set_trace_callback(
                lambda sql: blocked.set() if sql.startswith("BEGIN IMMEDIATE") else None
            )
            release.set()
            assert blocked.wait(10)
            assert waiting.wait(10)
            thread = threading.Thread(target=cancel)
            thread.start()
            assert cancelled.wait(3)
        finally:
            release.set()
            writer.rollback()
            writer.close()
        thread.join(timeout=5)
        assert engine.wait_idle(10)
        assert engine.get_job(item.id).status == JobStatus.CANCELLED
        assert source.read_bytes() == before and target.read_bytes() == old
        assert not list(tmp_path.glob("*.tmp"))


def test_simultaneously_cleared_original_and_startup_expiry(tmp_path: Path) -> None:
    root = tmp_path / "data"
    for name in ("expired", "finished"):
        src = root / "uploads" / name / "same.pdf"
        src.parent.mkdir(parents=True)
        before = _pdf(src)
        with BatchStore(root / "queue.db") as store:
            web = _job(src, name, JobStatus.COMPLETED)
            web.is_uploaded = True
            web.expires_at = 1 if name == "expired" else None
            store.add_job(web)
            store.add_job(_job(src, "desktop-" + name, JobStatus.COMPLETED))
        with BatchEngine(root, auto_inspect=False) as engine:
            assert (engine.get_job(name) is None) == (name == "expired")
            assert src.read_bytes() == before
            assert engine.clear_finished() >= 1
            assert src.read_bytes() == before


@pytest.mark.parametrize("action", ["recover", "cancel", "cancel_all", "remove", "retry"])
def test_recorded_temp_paths_cannot_unlink_originals(tmp_path: Path, action: str) -> None:
    # Old data directories may contain stale paths after an interrupted run.
    owned_elsewhere = tmp_path / ".paper.1234abcd.caj2pdf.tmp"
    unrelated = tmp_path / "keep.pdf"
    paths = [owned_elsewhere, unrelated]
    original = [_pdf(path) for path in paths]
    with BatchEngine(tmp_path / "data", auto_inspect=False) as engine:
        engine.pause()
        engine.enqueue_files([owned_elsewhere])
        for n, path in enumerate(paths):
            job = _job(tmp_path / f"source{n}.pdf", f"stored{n}", JobStatus.QUEUED)
            if action == "recover":
                job.status = JobStatus.RUNNING
            elif action == "retry":
                job.status = JobStatus.FAILED
            job.temp_path = str(path)
            engine.store.add_job(job)
            if action == "cancel":
                assert engine.cancel_job(job.id)
            elif action == "remove":
                assert engine.remove_job(job.id)
            elif action == "retry":
                assert engine.retry_job(job.id)
        if action == "cancel_all":
            assert engine.cancel_all() == 3
    with BatchStore(tmp_path / "data" / "queue.db") as store:
        assert all(job.temp_path is None for job in store.list_jobs())
        assert [p.read_bytes() for p in paths] == original


def test_upload_collision_and_cancel_preserve_unowned_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with BatchEngine(tmp_path / "data", auto_inspect=False) as engine:
        intake = WebFileIntake(engine)
        fixed = UUID(int=17)
        monkeypatch.setattr("caj2pdf_py.ui.intake.uuid.uuid4", lambda: fixed)
        directory = engine.uploads_dir / fixed.hex

        class Interrupted:
            name = "same.pdf"

            def size(self) -> int:
                return 10

            async def iterate(self, *, chunk_size: int) -> AsyncIterator[bytes]:
                yield b"partial"
                (directory / "note.txt").write_bytes(b"unrelated")
                raise asyncio.CancelledError()

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(intake.save_upload(Interrupted()))
        assert not (directory / "same.pdf").exists()
        assert (directory / "note.txt").read_bytes() == b"unrelated"
        existing = directory / "same.pdf"
        original = _pdf(existing)
        result = asyncio.run(intake.save_upload(Interrupted()))
        assert result.rejected
        assert not engine.list_jobs()
        assert existing.read_bytes() == original
        assert (directory / "note.txt").read_bytes() == b"unrelated"


def test_cancelled_upload_keeps_a_file_already_queued_locally(tmp_path: Path) -> None:
    with BatchEngine(tmp_path / "data", auto_inspect=False) as engine:
        class Interrupted:
            name = "input.pdf"

            def size(self) -> int:
                return 10

            async def iterate(self, *, chunk_size: int) -> AsyncIterator[bytes]:
                yield b"partial"
                registered = next(engine.uploads_dir.glob("*/input.pdf"))
                engine.enqueue_files([registered])
                raise asyncio.CancelledError()

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(WebFileIntake(engine).save_upload(Interrupted()))
        [registered] = engine.list_jobs()
        assert Path(registered.source_path).read_bytes() == b"partial"


def test_cancelled_upload_after_shutdown_preserves_cancellation(tmp_path: Path) -> None:
    with BatchEngine(tmp_path / "data", auto_inspect=False) as engine:
        class Interrupted:
            name = "upload.pdf"

            def size(self) -> int:
                return 10

            async def iterate(self, *, chunk_size: int) -> AsyncIterator[bytes]:
                yield b"partial"
                engine.close()
                raise asyncio.CancelledError()

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(WebFileIntake(engine).save_upload(Interrupted()))
        assert not list(engine.uploads_dir.rglob("*.pdf"))


def test_dispatch_only_reads_the_requested_jobs_in_fifo_order(tmp_path: Path) -> None:
    with BatchStore(tmp_path / "queue.db") as store:
        for name, status in (
            ("finished", JobStatus.COMPLETED),
            ("first", JobStatus.QUEUED),
            ("second", JobStatus.PENDING),
            ("third", JobStatus.PENDING),
        ):
            job = _job(tmp_path / f"{name}.pdf", name, status)
            job.created_at = 1
            store.add_job(job)
        assert [j.id for j in store.dispatch_candidates(2, include_queued=True)] == [
            "first", "second"
        ]
        assert [j.id for j in store.dispatch_candidates(1, include_queued=False)] == ["second"]


def test_filtered_detail_never_targets_a_hidden_job(tmp_path: Path) -> None:
    from caj2pdf_py.ui.app import _ClientViewState

    active = _job(tmp_path / "active.pdf", "active", JobStatus.RUNNING)
    failed = _job(tmp_path / "failed.pdf", "failed", JobStatus.FAILED)
    state = _ClientViewState(selected_job_id=active.id)
    jobs = [active, failed]
    assert state.visible_jobs(jobs) == jobs
    assert state.selected_job_id == active.id
    state.filter_bucket = "failed"
    assert state.visible_jobs(jobs) == [failed]
    assert state.selected_job_id == failed.id
    state.search_query = "no matching file"
    assert not state.visible_jobs(jobs)
    assert state.selected_job_id is None
    state.search_query = ""
    state.filter_bucket = "all"
    assert state.visible_jobs(jobs) == jobs
    assert state.selected_job_id == active.id
