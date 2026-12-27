"""Release identifier shared by the console and both GUI modes."""

from __future__ import annotations

import sys
import tomllib
from importlib import metadata
from pathlib import Path

_PROJECT = "caj2pdf-py"


def app_version() -> str:
    """Prefer the running source tree over possibly stale editable metadata."""
    src = Path(__file__).resolve().parent.parent
    if not getattr(sys, "frozen", False) and src.name == "src":
        try:
            with (src.parent / "pyproject.toml").open("rb") as stream:
                project = tomllib.load(stream).get("project", {})
            if isinstance(project, dict) and project.get("name") == _PROJECT:
                value = project.get("version")
                if isinstance(value, str) and value:
                    return value
        except (OSError, ValueError):
            pass
    try:
        return metadata.version(_PROJECT)
    except metadata.PackageNotFoundError:
        return "unknown"
