"""Frozen windowed desktop launcher for `caj2pdf-gui.exe` (no console window)."""

from __future__ import annotations

import multiprocessing
import os
import sys


def _ensure_std_streams() -> None:
    """Provide inert streams when launched under the Windows GUI subsystem (`console=False`).

    Uvicorn / NiceGUI logging checks `.isatty()` on `sys.stdout` and `sys.stderr`,
    which raises `AttributeError` when PyInstaller sets them to `None`.
    """
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115


def _run() -> int:
    _ensure_std_streams()
    from caj2pdf_py.cli import main

    argv = sys.argv[1:] if len(sys.argv) > 1 else ["gui"]
    return main(argv)


if __name__ == "__main__":
    multiprocessing.freeze_support()
    sys.exit(_run())
