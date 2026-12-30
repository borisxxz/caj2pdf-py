"""Unit tests for Stage 2: SQLite store, output naming, batch scheduler and UI adapters."""

from __future__ import annotations

import asyncio
import datetime as dt
import sqlite3
import threading
import time
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from pypdf import PdfReader, PdfWriter
from test_inspect import hn_b, image_c8, image_hn_with_bookmarks

from caj2pdf_py.batch import (
    BatchEngine,
    BatchSettings,
    BatchStore,
    ConflictPolicy,
    Job,
    JobStatus,
    OutputMode,
    ThemeMode,
    default_data_dir,
    plan_output,
    render_output_filename,
)
from caj2pdf_py.core.error import OperationCancelledError, malformed
from caj2pdf_py.core.iosrc import Cancellation
from caj2pdf_py.core.limits import Limits
from caj2pdf_py.ui.delivery import DesktopResultDelivery, WebResultDelivery
from caj2pdf_py.ui.intake import DesktopFileIntake, WebFileIntake, scan_directory


class _FakeUpload:
    """Minimal NiceGUI `FileUpload` double for testing streaming uploads."""

    def __init__(self, name: str, data: bytes) -> None:
        self.name = name
        self.content_type = "application/octet-stream"
        self._data = data

    def size(self) -> int:
        return len(self._data)

    async def iterate(self, *, chunk_size: int = 1024 * 1024) -> AsyncIterator[bytes]:
        for offset in range(0, len(self._data), chunk_size):
            yield self._data[offset : offset + chunk_size]


def test_settings_normalization_and_data_dir_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CAJ2PDF_DATA_DIR", str(tmp_path / "custom-data"))
    assert default_data_dir() == (tmp_path / "custom-data").resolve()

    raw = BatchSettings(
        naming_pattern="report",
        concurrency=99,
        max_upload_mb=0,
        retention_days=-5,
        theme=ThemeMode.DARK,
    )
    norm = raw.normalized()
    assert norm.naming_pattern == "{stem}_report.pdf"
    assert norm.concurrency == 16
    assert norm.max_upload_mb == 1
    assert norm.retention_days == 1
    assert norm.theme is ThemeMode.DARK


def test_only_template_tokens_are_expanded() -> None:
    name = render_output_filename(
        "{date}-{format}-{stem}.hn",
        "{stem}_{format}_{date}_{stem}_{unknown}.pdf",
        detected_format="hn",
        now=dt.date(2026, 12, 30),
    )
    assert name == "{date}-{format}-{stem}_HN_20261230_{date}-{format}-{stem}_{unknown}.pdf"


def test_output_naming_and_conflict_policies(tmp_path: Path) -> None:
    fixed_date = dt.date(2026, 12, 5)
    assert (
        render_output_filename(
            "论文:测试?.caj", "{stem}_{format}_{date}", detected_format="hn", now=fixed_date
        )
        == "论文_测试__HN_20261205.pdf"
    )

    src_dir = tmp_path / "src"
    src_dir.mkdir()
    caj_file = src_dir / "paper.caj"
    caj_file.write_bytes(b"stub")

    job = Job(
        id="1234567890abcdef",
        created_at=1.0,
        updated_at=1.0,
        source_name="paper.caj",
        source_path=str(caj_file),
        source_size=4,
        format="HN",
    )
    managed = tmp_path / "managed"

    # Existing output + SKIP
    existing = src_dir / "paper.pdf"
    existing.write_bytes(b"%PDF-existing")
    skip_plan = plan_output(
        job, BatchSettings(conflict_policy=ConflictPolicy.SKIP), managed, now=fixed_date
    )
    assert skip_plan.skip_existing is True
    assert skip_plan.output_path == existing

    # Existing output + RENAME
    rename_plan = plan_output(
        job, BatchSettings(conflict_policy=ConflictPolicy.RENAME), managed, now=fixed_date
    )
    assert rename_plan.skip_existing is False
    assert rename_plan.output_path == src_dir / "paper (1).pdf"

    # Input already named `.pdf` in same folder never overwrites itself
    pdf_src = src_dir / "already.pdf"
    pdf_src.write_bytes(b"%PDF-1.4")
    pdf_job = Job(
        id="abcdef1234567890",
        created_at=1.0,
        updated_at=1.0,
        source_name="already.pdf",
        source_path=str(pdf_src),
        source_size=8,
        format="PDF",
    )
    safe_plan = plan_output(
        pdf_job, BatchSettings(conflict_policy=ConflictPolicy.OVERWRITE), managed
    )
    assert safe_plan.output_path == src_dir / "already.converted.pdf"


def test_sqlite_store_roundtrip_crash_recovery_and_retention(tmp_path: Path) -> None:
    db_path = tmp_path / "queue.db"
    stale_tmp = tmp_path / ".paper.11112222.caj2pdf.tmp"
    stale_tmp.write_bytes(b"partial")

    with BatchStore(db_path) as store:
        saved = store.save_settings(
            BatchSettings(
                output_mode=OutputMode.CUSTOM_DIR,
                output_dir=str(tmp_path / "out"),
                conflict_policy=ConflictPolicy.RENAME,
                concurrency=4,
                access_password="secret",
            )
        )
        assert saved.concurrency == 4
        assert store.load_settings().access_password == "secret"

        running_job = Job(
            id="11112222",
            created_at=10.0,
            updated_at=10.0,
            source_name="interrupted.hn",
            source_path=str(tmp_path / "interrupted.hn"),
            source_size=100,
            temp_path=str(stale_tmp),
            format="HN",
            status=JobStatus.RUNNING,
            progress=0.5,
        )
        inspecting_job = Job(
            id="33334444",
            created_at=11.0,
            updated_at=11.0,
            source_name="checking.caj",
            source_path=str(tmp_path / "checking.caj"),
            source_size=200,
            status=JobStatus.INSPECTING,
        )
        expired_dir = tmp_path / "uploads" / "expired1"
        expired_dir.mkdir(parents=True)
        expired_file = expired_dir / "old.caj"
        expired_file.write_bytes(b"old")
        expired_job = Job(
            id="expired1",
            created_at=1.0,
            updated_at=1.0,
            source_name="old.caj",
            source_path=str(expired_file),
            source_size=3,
            is_uploaded=True,
            status=JobStatus.COMPLETED,
            expires_at=50.0,
        )
        store.add_job(running_job)
        store.add_job(inspecting_job)
        store.add_job(expired_job)

    # Reopen: crash recovery cleans temp file and restores states
    with BatchStore(db_path) as reopened:
        assert not stale_tmp.exists()
        r1 = reopened.get_job("11112222")
        r2 = reopened.get_job("33334444")
        assert r1 is not None and r1.status is JobStatus.QUEUED and r1.temp_path is None
        assert r2 is not None and r2.status is JobStatus.PENDING
        assert any("恢复为等待状态" in log.message for log in reopened.list_logs("11112222"))

        purged = reopened.cleanup_expired(now=100.0)
        assert purged == 1
        assert reopened.get_job("expired1") is None
        assert not expired_dir.exists()


def test_engine_inspect_convert_skip_and_retry(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    work_dir = tmp_path / "docs"
    work_dir.mkdir()

    hn_path = work_dir / "valid.hn"
    hn_path.write_bytes(image_hn_with_bookmarks(3))
    c8_path = work_dir / "retry.c8"
    c8_path.write_bytes(image_c8())
    bad_path = work_dir / "corrupt.caj"
    bad_path.write_bytes(b"\x00\x01\x02\x03")

    fail_first: set[str] = {"retry.c8"}

    def fake_converter(
        job: Job,
        temp_path: Path,
        limits: Limits,
        cancellation: Cancellation,
        on_progress,
    ) -> None:
        del limits
        on_progress(0.4)
        if cancellation.is_cancelled():
            raise OperationCancelledError()
        if job.source_name in fail_first:
            fail_first.remove(job.source_name)
            raise malformed(12, "simulated transient failure")
        temp_path.write_bytes(b"%PDF-1.7\n%%EOF\n")
        on_progress(0.95)

    with BatchEngine(data_dir, converter=fake_converter) as engine:
        added = engine.enqueue_files([hn_path, c8_path, bad_path])
        assert len(added) == 3
        assert engine.wait_idle(timeout=5.0)

        by_name = {j.source_name: j for j in engine.list_jobs()}
        assert by_name["valid.hn"].status is JobStatus.QUEUED
        assert by_name["valid.hn"].page_count == 1
        assert by_name["valid.hn"].bookmark_count == 3
        assert by_name["retry.c8"].status is JobStatus.QUEUED
        assert by_name["corrupt.caj"].status is JobStatus.FAILED

        # Start conversion: valid.hn succeeds, retry.c8 fails once
        engine.start()
        assert engine.wait_idle(timeout=5.0)

        by_name = {j.source_name: j for j in engine.list_jobs()}
        assert by_name["valid.hn"].status is JobStatus.COMPLETED
        assert (work_dir / "valid.pdf").read_bytes() == b"%PDF-1.7\n%%EOF\n"
        assert by_name["retry.c8"].status is JobStatus.FAILED

        # Introduce the conflict only after observing the simulated failure.
        # Two workers targeting valid.pdf used to race: an early HN completion
        # could skip C8 before the fake converter was ever called.
        assert not fail_first
        blocker = work_dir / "retry.pdf"
        blocker.write_bytes(b"original")
        assert engine.retry_job(by_name["retry.c8"].id)
        assert engine.wait_idle(timeout=5.0)
        retried = engine.get_job(by_name["retry.c8"].id)
        assert retried is not None and retried.status is JobStatus.SKIPPED
        assert blocker.read_bytes() == b"original"

        # Switch conflict policy to RENAME and retry -> writes `retry (1).pdf`
        cfg = engine.get_settings()
        cfg.conflict_policy = ConflictPolicy.RENAME
        engine.update_settings(cfg)
        assert engine.retry_job(by_name["retry.c8"].id)
        assert engine.wait_idle(timeout=5.0)
        renamed = engine.get_job(by_name["retry.c8"].id)
        assert renamed is not None and renamed.status is JobStatus.COMPLETED
        assert (work_dir / "retry (1).pdf").is_file()
        assert blocker.read_bytes() == b"original"


def test_unusable_output_directory_can_be_corrected_and_retried(tmp_path: Path) -> None:
    source = tmp_path / "doc.hn"
    source.write_bytes(image_hn_with_bookmarks(1))
    blocked = tmp_path / "output"
    blocked.write_bytes(b"keep")

    def convert(job, temp, *args):
        temp.write_bytes(b"converted")

    with BatchEngine(tmp_path / "state", converter=convert) as engine:
        cfg = BatchSettings(output_mode=OutputMode.CUSTOM_DIR, output_dir=str(blocked))
        engine.update_settings(cfg)
        job = engine.enqueue_files([source])[0]
        engine.start()
        assert engine.wait_idle(10)
        failed = engine.get_job(job.id)
        assert failed.status == JobStatus.FAILED and failed.error_message
        assert blocked.read_bytes() == b"keep"
        cfg.output_dir = str(tmp_path / "fixed")
        engine.update_settings(cfg)
        assert engine.retry_job(job.id)
        assert engine.wait_idle(10)
        assert engine.get_job(job.id).status == JobStatus.COMPLETED
        assert (tmp_path / "fixed/doc.pdf").read_bytes() == b"converted"


@pytest.mark.parametrize("policy", [ConflictPolicy.SKIP, ConflictPolicy.RENAME])
def test_simultaneous_same_name_jobs_do_not_replace_each_other(
    tmp_path: Path, policy: ConflictPolicy
) -> None:
    inputs = [tmp_path / "same.hn", tmp_path / "same.c8"]
    inputs[0].write_bytes(image_hn_with_bookmarks(1))
    inputs[1].write_bytes(image_c8())
    # Both workers must have already chosen the same output path.
    ready = threading.Barrier(2, timeout=10)

    def convert(job, temp, *args):
        temp.write_bytes(job.source_name.encode())
        ready.wait()

    with BatchEngine(tmp_path / "state", converter=convert) as engine:
        engine.update_settings(BatchSettings(conflict_policy=policy, concurrency=2))
        engine.enqueue_files(inputs)
        engine.start()
        assert engine.wait_idle(15)
        jobs = engine.list_jobs()
        done = [job for job in jobs if job.status == JobStatus.COMPLETED]
        if policy is ConflictPolicy.RENAME:
            assert {Path(job.output_path).name for job in done} == {"same.pdf", "same (1).pdf"}
        else:
            assert len(done) == 1
            assert sum(job.status == JobStatus.SKIPPED for job in jobs) == 1
        for job in done:
            assert Path(job.output_path).read_bytes() == job.source_name.encode()
        assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.parametrize("enqueue_during_conversion", [False, True])
def test_overwrite_preserves_another_queued_original(
    tmp_path: Path, enqueue_during_conversion: bool
) -> None:
    source = tmp_path / "paper.hn"
    source.write_bytes(image_hn_with_bookmarks(1))
    original = tmp_path / "paper.pdf"
    original.write_bytes(image_c8())
    before = original.read_bytes()
    # A pre-existing numbered result is not a free slot either.
    occupied = tmp_path / "paper (1).pdf"
    occupied.write_bytes(b"previous result")

    def convert(job, temp, *args):
        if job.source_name == source.name and enqueue_during_conversion:
            engine.enqueue_files([original])
        temp.write_bytes(job.source_name.encode())

    with BatchEngine(tmp_path / "state", converter=convert) as engine:
        engine.update_settings(BatchSettings(conflict_policy=ConflictPolicy.OVERWRITE))
        inputs = [source] if enqueue_during_conversion else [source, original]
        first = engine.enqueue_files(inputs)[0]
        engine.start()
        assert engine.wait_idle(15)
        assert original.read_bytes() == before
        assert occupied.read_bytes() == b"previous result"
        result = engine.get_job(first.id)
        assert result.status == JobStatus.COMPLETED
        assert Path(result.output_path) == tmp_path / "paper (2).pdf"
        assert Path(result.output_path).read_bytes() == b"paper.hn"
        assert not list(tmp_path.glob("*.tmp"))


def test_real_pdf_conversion_cannot_replace_another_input_in_custom_dir(tmp_path: Path) -> None:
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    source = inputs / "论文.pdf"
    original = tmp_path / "论文.pdf"
    for path, width in [(source, 180), (original, 320)]:
        writer = PdfWriter()
        writer.add_blank_page(width=width, height=400)
        writer.write(path)
    originals = {path: path.read_bytes() for path in (source, original)}

    with BatchEngine(tmp_path / "state") as engine:
        engine.update_settings(
            BatchSettings(
                output_mode=OutputMode.CUSTOM_DIR,
                output_dir=str(tmp_path),
                conflict_policy=ConflictPolicy.OVERWRITE,
                concurrency=2,
            )
        )
        selection = engine.enqueue_files([source, original])
        engine.start()
        assert engine.wait_idle(15)
        for job in selection:
            result = engine.get_job(job.id)
            assert result.status == JobStatus.COMPLETED, result.error_message
            output = Path(result.output_path)
            assert output not in originals
            assert output.read_bytes() == originals[Path(job.source_path)]
            assert len(PdfReader(output).pages) == 1
    assert {path: path.read_bytes() for path in originals} == originals


def test_selection_registration_rolls_back_on_duplicate_id(tmp_path: Path) -> None:
    with BatchEngine(tmp_path / "state", auto_inspect=False) as engine:
        with pytest.raises(sqlite3.IntegrityError):
            engine.enqueue_files(
                [tmp_path / "paper.hn", tmp_path / "paper.pdf"], job_ids=["same", "same"]
            )
        assert engine.list_jobs() == []
        assert engine.list_logs("same") == []


def test_overwrite_still_replaces_non_input_results(tmp_path: Path) -> None:
    source = tmp_path / "paper.hn"
    source.write_bytes(image_hn_with_bookmarks(1))
    result = tmp_path / "paper.pdf"
    result.write_bytes(b"previous result")

    def convert(job, temp, *args):
        temp.write_bytes(b"new result")

    with BatchEngine(tmp_path / "state", converter=convert) as engine:
        engine.update_settings(BatchSettings(conflict_policy=ConflictPolicy.OVERWRITE))
        job = engine.enqueue_files([source])[0]
        engine.start()
        assert engine.wait_idle(15)
        assert engine.get_job(job.id).status == JobStatus.COMPLETED
        assert result.read_bytes() == b"new result"


def test_engine_cancellation_leaves_no_temporary_files(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    docs_dir = tmp_path / "docs"
    docs_dir.mkdir()
    hn_path = docs_dir / "long_running.hn"
    hn_path.write_bytes(hn_b(2))

    entered = threading.Event()

    def blocking_converter(
        job: Job,
        temp_path: Path,
        limits: Limits,
        cancellation: Cancellation,
        on_progress,
    ) -> None:
        del job, limits
        temp_path.write_bytes(b"incomplete pdf bytes that must be cleaned up")
        on_progress(0.25)
        entered.set()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if cancellation.is_cancelled():
                raise OperationCancelledError()
            time.sleep(0.02)

    with BatchEngine(data_dir, converter=blocking_converter) as engine:
        [job] = engine.enqueue_files([hn_path])
        assert engine.wait_idle(timeout=5.0)
        engine.start()
        assert entered.wait(timeout=5.0)

        # While running, the staged temporary file exists on disk
        running = engine.get_job(job.id)
        assert running is not None and running.temp_path is not None
        assert Path(running.temp_path).exists()

        # Cancel mid-flight
        assert engine.cancel_job(job.id)
        assert engine.wait_idle(timeout=5.0)

        cancelled_job = engine.get_job(job.id)
        assert cancelled_job is not None
        assert cancelled_job.status is JobStatus.CANCELLED
        assert cancelled_job.temp_path is None
        assert not (docs_dir / "long_running.pdf").exists()
        leftovers = list(docs_dir.glob("*.tmp")) + list(data_dir.rglob("*.tmp"))
        assert leftovers == []


def test_desktop_and_web_intake_and_delivery(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    scan_root = tmp_path / "folder"
    (scan_root / "sub").mkdir(parents=True)
    (scan_root / ".hidden").mkdir()
    (scan_root / "a.caj").write_bytes(hn_b(1))
    (scan_root / "sub" / "b.hn").write_bytes(image_hn_with_bookmarks(1))
    (scan_root / "notes.txt").write_text("ignored", encoding="utf-8")
    (scan_root / ".hidden" / "secret.caj").write_bytes(hn_b(1))
    (scan_root / ".a.1234.caj2pdf.tmp").write_bytes(b"temp")

    discovered = scan_directory(scan_root)
    assert [p.name for p in discovered] == ["a.caj", "b.hn"]

    with BatchEngine(data_dir) as engine:
        cfg = engine.get_settings()
        cfg.max_upload_mb = 1
        engine.update_settings(cfg)

        desktop = DesktopFileIntake(engine)
        res = desktop.add_folder(scan_root)
        assert len(res.added) == 2 and not res.rejected

        web = WebFileIntake(engine)
        ok_upload = asyncio.run(web.save_upload(_FakeUpload("uploaded.hn", hn_b(2))))
        assert len(ok_upload.added) == 1 and ok_upload.added[0].is_uploaded is True

        too_big = asyncio.run(
            web.save_upload(_FakeUpload("huge.caj", b"x" * (1024 * 1024 + 10)))
        )
        assert not too_big.added and len(too_big.rejected) == 1

        assert engine.wait_idle(timeout=5.0)
        job = engine.get_job(ok_upload.added[0].id)
        assert job is not None and job.page_count == 2

        # Delivery refuses non-completed tasks cleanly
        d_delivery = DesktopResultDelivery()
        w_delivery = WebResultDelivery()
        assert d_delivery.open_output(job)[0] is False
        assert w_delivery.download_output(job)[0] is False


def test_ui_helpers_and_route_registration(tmp_path: Path) -> None:
    from caj2pdf_py.ui.app import (
        _format_bytes,
        _load_or_create_storage_secret,
        _matches_filter,
        _status_badge_classes,
        register_ui,
    )

    assert _format_bytes(512) == "512 B"
    assert _format_bytes(2048) == "2.0 KB"
    assert _format_bytes(3 * 1024 * 1024) == "3.00 MB"
    for st in JobStatus:
        assert _status_badge_classes(st)

    secret1 = _load_or_create_storage_secret(tmp_path)
    secret2 = _load_or_create_storage_secret(tmp_path)
    assert len(secret1) == 64 and secret1 == secret2

    sample_job = Job(
        id="j1",
        created_at=1.0,
        updated_at=1.0,
        source_name="量子力学导论.caj",
        source_path=str(tmp_path / "量子力学导论.caj"),
        source_size=128,
        format="HN",
        variant="HN-A",
        status=JobStatus.UNSUPPORTED,
    )
    assert _matches_filter(sample_job, "all", "量子")
    assert _matches_filter(sample_job, "unsupported", "hn-a")
    assert not _matches_filter(sample_job, "completed", "")
    assert not _matches_filter(sample_job, "all", "不存在的词")

    with BatchEngine(tmp_path / "ui_state") as engine:
        register_ui(engine, browser_mode=True, owns_engine=False)


def test_engine_default_converter_converts_hna_and_marks_unsupported(tmp_path: Path) -> None:
    import pypdf
    from test_hnc8_placement_compose import (
        _build_hna_container,
        _build_hnb_container,
        _minimal_jpeg,
        _raw_tagged_text,
        _type0_payload,
    )

    data_dir = tmp_path / "data"
    docs_dir = tmp_path / "docs"
    docs_dir.mkdir()

    from test_hnc8_type3 import _type3_generic_only_payload

    # Convertible image HN-A with Type-0 JBIG1, Type-2 JPEG, and Type-3 JBIG2 plus a bookmark.
    ok_path = docs_dir / "ok.hn"
    ok_path.write_bytes(
        _build_hna_container(
            [
                (
                    _raw_tagged_text([(0, 0, 240, 371), (240, 0, 240, 371), (480, 0, 262, 371)]),
                    [
                        (0, _type0_payload(8, 8)),
                        (2, _minimal_jpeg(8, 8)),
                        (3, _type3_generic_only_payload(4, 4)),
                    ],
                )
            ],
            header_size=(742, 742),
            bookmarks=[("Cover", 1, 1)],
        )
    )
    # Unknown record type HN-A -> UNSUPPORTED.
    unknown_rec_path = docs_dir / "unknown_rec.hn"
    unknown_rec_path.write_bytes(
        _build_hna_container(
            [(_raw_tagged_text([(0, 0, 742, 742)]), [(99, b"\x00" * 16)])],
            header_size=(742, 742),
        )
    )
    # Deferred native-text HN-B (Stage 7).
    hnb_path = docs_dir / "native.hn"
    hnb_path.write_bytes(_build_hnb_container([[]]))

    with BatchEngine(data_dir) as engine:
        engine.enqueue_files([ok_path, unknown_rec_path, hnb_path])
        assert engine.wait_idle(timeout=5.0)
        engine.start()
        # This first conversion may compile both JBIG kernels with a cold Numba
        # cache. Keep the original 10 s bound on the warm conversion below.
        assert engine.wait_idle(timeout=90.0)

        by_name = {j.source_name: j for j in engine.list_jobs()}
        assert by_name["ok.hn"].status is JobStatus.COMPLETED
        out_pdf = docs_dir / "ok.pdf"
        assert out_pdf.is_file()
        reader = pypdf.PdfReader(str(out_pdf))
        assert len(reader.pages) == 1
        assert len(reader.outline) == 1

        assert by_name["unknown_rec.hn"].status is JobStatus.UNSUPPORTED
        assert by_name["native.hn"].status is JobStatus.UNSUPPORTED
        assert not (docs_dir / "unknown_rec.pdf").exists()
        assert not (docs_dir / "native.pdf").exists()

        # Re-converting with `keep_bookmarks=False` omits bookmarks.
        cfg = engine.get_settings()
        cfg.keep_bookmarks = False
        cfg.conflict_policy = ConflictPolicy.OVERWRITE
        engine.update_settings(cfg)
        [requeued] = engine.enqueue_files([ok_path])
        assert engine.wait_idle(timeout=5.0)
        engine.start()
        assert engine.wait_idle(timeout=10.0)
        re_job = engine.get_job(requeued.id)
        assert re_job is not None and re_job.status is JobStatus.COMPLETED
        assert pypdf.PdfReader(str(out_pdf)).outline == []

        leftovers = list(docs_dir.glob("*.tmp")) + list(data_dir.rglob("*.tmp"))
        assert leftovers == []
