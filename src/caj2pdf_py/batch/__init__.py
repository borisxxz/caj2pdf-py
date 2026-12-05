"""Persistent batch queue, SQLite store, naming and scheduling."""

from __future__ import annotations

from .engine import BatchEngine, ConverterFn, default_converter, format_unsupported_detail
from .models import (
    SUPPORTED_EXTENSIONS,
    BatchSettings,
    ConflictPolicy,
    Job,
    JobLog,
    JobStatus,
    OutputMode,
    QueueStats,
    ThemeMode,
    default_data_dir,
    detect_default_font_dir,
)
from .naming import (
    OutputPlan,
    commit_temp_file,
    plan_output,
    remove_temp_file,
    render_output_filename,
)
from .store import BatchStore

__all__ = [
    "SUPPORTED_EXTENSIONS",
    "BatchEngine",
    "BatchSettings",
    "BatchStore",
    "ConflictPolicy",
    "ConverterFn",
    "Job",
    "JobLog",
    "JobStatus",
    "OutputMode",
    "OutputPlan",
    "QueueStats",
    "ThemeMode",
    "commit_temp_file",
    "default_converter",
    "default_data_dir",
    "detect_default_font_dir",
    "format_unsupported_detail",
    "plan_output",
    "remove_temp_file",
    "render_output_filename",
]
