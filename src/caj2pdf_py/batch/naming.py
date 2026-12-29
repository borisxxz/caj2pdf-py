"""Output filename templating, conflict handling and atomic temporary file staging."""

from __future__ import annotations

import datetime as dt
import os
import re
import uuid
from dataclasses import dataclass
from pathlib import Path

from .models import BatchSettings, ConflictPolicy, Job, OutputMode

_UNSAFE_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def sanitize_filename(name: str) -> str:
    """Strip characters Windows and POSIX forbid in a single path component."""
    cleaned = _UNSAFE_FILENAME_CHARS.sub("_", name).strip().rstrip(".")
    if not cleaned or cleaned in {".", ".."}:
        return "output.pdf"
    return cleaned


def render_output_filename(
    source_name: str,
    pattern: str,
    *,
    detected_format: str | None = None,
    now: dt.date | None = None,
) -> str:
    """Format an output filename from `{stem}`, `{format}` and `{date}` tokens."""
    stem = Path(source_name).stem or "document"
    fmt = (detected_format or "PDF").upper()
    date_text = (now or dt.date.today()).strftime("%Y%m%d")
    # Expand only the template. A literal token in the source stem must never
    # redirect an overwrite to another document, e.g. report-{format}.pdf.
    values = {"stem": stem, "format": fmt, "date": date_text}
    rendered = re.sub(r"\{(stem|format|date)\}", lambda match: values[match[1]], pattern)
    sanitized = sanitize_filename(rendered)
    if not sanitized.lower().endswith(".pdf"):
        sanitized += ".pdf"
    return sanitized


def target_directory(job: Job, settings: BatchSettings, managed_output_dir: Path) -> Path:
    """Choose the output directory for `job`.

    Uploaded browser files have no user-side local directory and always write
    to `managed_output_dir`.  Desktop files write beside the source unless a
    custom output directory is configured.
    """
    if job.is_uploaded:
        return managed_output_dir / job.id
    if settings.output_mode is OutputMode.CUSTOM_DIR and settings.output_dir.strip():
        return Path(settings.output_dir).expanduser().resolve()
    return Path(job.source_path).resolve().parent


@dataclass(frozen=True)
class OutputPlan:
    """Resolved output path or skip decision before conversion begins."""

    output_path: Path
    temp_path: Path
    skip_existing: bool = False


def plan_output(
    job: Job,
    settings: BatchSettings,
    managed_output_dir: Path,
    *,
    now: dt.date | None = None,
) -> OutputPlan:
    """Compute the final PDF path and temporary staging path for `job`.

    Never overwrites the input file itself even when the input already has a
    `.pdf` extension in the same directory.
    """
    out_dir = target_directory(job, settings, managed_output_dir)
    filename = render_output_filename(
        job.source_name,
        settings.naming_pattern,
        detected_format=job.format,
        now=now,
    )
    candidate = out_dir / filename
    source_resolved = Path(job.source_path).resolve()

    # Guard against clobbering a `.pdf` input placed in the same folder.
    if candidate.resolve() == source_resolved:
        candidate = out_dir / f"{candidate.stem}.converted.pdf"

    if os.path.lexists(candidate):
        if settings.conflict_policy is ConflictPolicy.SKIP:
            temp = _temp_path_for(candidate)
            return OutputPlan(output_path=candidate, temp_path=temp, skip_existing=True)
        if settings.conflict_policy is ConflictPolicy.RENAME:
            candidate = next_available_path(candidate, avoid={source_resolved})

    temp = _temp_path_for(candidate)
    return OutputPlan(output_path=candidate, temp_path=temp, skip_existing=False)


def _temp_path_for(final_path: Path) -> Path:
    # Keep staging names short even when the source is near the component limit.
    return final_path.with_name(f".{uuid.uuid4().hex}.caj2pdf.tmp")


def next_available_path(base: Path, *, avoid: set[Path]) -> Path:
    """Find a free numbered sibling without reusing a registered input path."""
    stem = base.stem
    suffix = base.suffix or ".pdf"
    parent = base.parent
    index = 1
    while True:
        candidate = parent / f"{stem} ({index}){suffix}"
        if not os.path.lexists(candidate) and candidate.resolve() not in avoid:
            return candidate
        index += 1


def remove_temp_file(path: str | Path | None) -> bool:
    """Best-effort removal of a staged temporary file; returns True when absent afterwards."""
    if not path:
        return True
    target = Path(path)
    try:
        target.unlink(missing_ok=True)
        return True
    except OSError:
        return not target.exists()


def commit_temp_file(temp_path: Path, output_path: Path, *, allow_overwrite: bool) -> None:
    """Leave staging intact on collision so the caller can retry with another name."""
    if allow_overwrite:
        os.replace(temp_path, output_path)
    elif os.name == "nt":
        # Windows rename is atomic and refuses an existing destination.
        os.rename(temp_path, output_path)
    else:
        # POSIX rename replaces files. Link the completed sibling exclusively instead.
        os.link(temp_path, output_path)
        remove_temp_file(temp_path)
