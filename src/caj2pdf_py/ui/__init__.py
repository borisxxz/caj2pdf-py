"""Desktop and browser user interface modules."""

from __future__ import annotations

from .app import register_ui, run_desktop_app, run_web_app
from .delivery import DesktopResultDelivery, WebResultDelivery
from .intake import DesktopFileIntake, IntakeResult, WebFileIntake, scan_directory

__all__ = [
    "DesktopFileIntake",
    "DesktopResultDelivery",
    "IntakeResult",
    "WebFileIntake",
    "WebResultDelivery",
    "register_ui",
    "run_desktop_app",
    "run_web_app",
    "scan_directory",
]
