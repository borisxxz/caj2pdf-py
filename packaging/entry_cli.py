"""Frozen console launcher for `caj2pdf-py.exe` (`convert`, `inspect`, `web`, `gui`)."""

from __future__ import annotations

import multiprocessing
import sys

from caj2pdf_py.cli import main

if __name__ == "__main__":
    multiprocessing.freeze_support()
    sys.exit(main())
