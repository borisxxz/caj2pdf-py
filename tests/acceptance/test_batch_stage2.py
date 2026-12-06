"""Stage 2 acceptance tests against the 56 real conformance samples (`HANDOVER.md` section 9)."""

from __future__ import annotations

import collections
import threading
import time
from pathlib import Path

import pytest
from conformance import MATRIX_SAMPLES, MatrixSample, load_matrix, locate

from caj2pdf_py.batch import BatchEngine, BatchSettings, ConflictPolicy, Job, JobStatus
from caj2pdf_py.core.error import OperationCancelledError
from caj2pdf_py.core.iosrc import Cancellation
from caj2pdf_py.core.limits import Limits

Corpus = tuple[list[MatrixSample], dict[str, Path]]


@pytest.fixture(scope="module")
def corpus() -> Corpus:
    samples = load_matrix()
    if samples is None:
        pytest.skip(
            "the caj2pdf-rust clone is unavailable: set CAJ2PDF_RUST_REPO or rust_repo "
            "in local_paths.json"
        )
    paths = locate(samples)
    missing = [sample.id for sample in samples if sample.sha256 not in paths]
    if missing:
        pytest.skip(
            f"{len(missing)} of {len(samples)} matrix samples are unavailable under the "
            f"samples directory (CAJ2PDF_SAMPLES_DIR), for example {missing[:3]}"
        )
    return samples, paths


def test_stage2_56_samples_inspect_unsupported_and_persist_across_restart(
    tmp_path: Path, corpus: Corpus
) -> None:
    """Acceptance (`HANDOVER.md` lines 207-208):
    1. Add all 56 samples; every sample completes inspection and displays its format
       and page count (exact for HN/C8, unknown for CAJ/KDH/PDF/TEB).
    2. Unimplemented formats clearly show `暂不支持` (`JobStatus.UNSUPPORTED`).
    3. Close the engine and reopen it on the same database; queue state and metadata
       recover intact.
    """
    samples, paths = corpus
    assert len(samples) == MATRIX_SAMPLES
    data_dir = tmp_path / "app_state"
    sample_files = [paths[sample.sha256] for sample in samples]
    sample_ids = [sample.id for sample in samples]

    with BatchEngine(data_dir) as engine:
        engine.update_settings(
            BatchSettings(concurrency=4, conflict_policy=ConflictPolicy.SKIP)
        )
        enqueued = engine.enqueue_files(sample_files, display_names=sample_ids)
        assert len(enqueued) == 56
        assert engine.wait_idle(timeout=30.0)

        stats = engine.stats()
        assert stats.total == 56
        # Stage 6: 49 samples (27 HN/C8 + 17 CAJ + 2 PDF + 3 KDH) are convertible and wait;
        # only the 7 TEB samples remain recognized but unsupported.
        assert stats.unsupported == 7
        assert stats.waiting == 49
        assert stats.failed == 0
        assert stats.active == 0

        jobs_by_name = {job.source_name: job for job in engine.list_jobs()}
        convertible_count = 0
        other_count = 0
        for sample in samples:
            job = jobs_by_name[sample.id]
            assert job.format == sample.detected_type, sample.id
            if sample.detected_type in ("HN", "C8", "CAJ", "PDF", "KDH"):
                convertible_count += 1
                assert job.status is JobStatus.QUEUED, sample.id
                assert job.page_count == sample.page_count, sample.id
                assert job.display_pages == str(sample.page_count)
                if job.variant == "HN-A" or sample.detected_type == "CAJ":
                    assert job.bookmark_count == sample.outline_count, sample.id
            else:
                other_count += 1
                assert job.status is JobStatus.UNSUPPORTED, sample.id
                assert job.status.label_zh() == "暂不支持"
                assert job.page_count is None, sample.id
                assert job.display_pages == "未知"
        assert (convertible_count, other_count) == (49, 7)

    # Close and reopen: full state and settings persist from SQLite
    with BatchEngine(data_dir) as reopened:
        assert reopened.get_settings().concurrency == 4
        restored = reopened.list_jobs()
        assert len(restored) == 56
        counts = collections.Counter(j.status for j in restored)
        assert counts == {JobStatus.UNSUPPORTED: 7, JobStatus.QUEUED: 49}
        formats = collections.Counter(j.format for j in restored)
        assert formats == {
            "HN": 22,
            "CAJ": 17,
            "TEB": 7,
            "C8": 5,
            "KDH": 3,
            "PDF": 2,
        }


def test_stage2_cancel_running_real_sample_leaves_no_temp_file(
    tmp_path: Path, corpus: Corpus
) -> None:
    """Cancelling an active task on a real sample removes its temporary file cleanly."""
    samples, paths = corpus
    hn_sample = next(s for s in samples if s.detected_type == "HN")
    sample_copy = tmp_path / "paper.caj"
    sample_copy.write_bytes(paths[hn_sample.sha256].read_bytes())
    data_dir = tmp_path / "state"
    started = threading.Event()

    def slow_converter(
        job: Job,
        temp_path: Path,
        limits: Limits,
        cancellation: Cancellation,
        on_progress,
    ) -> None:
        del job, limits
        temp_path.write_bytes(b"%PDF-partial")
        on_progress(0.5)
        started.set()
        for _ in range(200):
            if cancellation.is_cancelled():
                raise OperationCancelledError()
            time.sleep(0.02)

    with BatchEngine(data_dir, converter=slow_converter) as engine:
        [job] = engine.enqueue_files([sample_copy])
        assert engine.wait_idle(timeout=10.0)
        engine.start()
        assert started.wait(timeout=5.0)
        assert engine.cancel_job(job.id)
        assert engine.wait_idle(timeout=5.0)

        after = engine.get_job(job.id)
        assert after is not None and after.status is JobStatus.CANCELLED
        assert after.temp_path is None
        assert list(tmp_path.rglob("*.tmp")) == []
