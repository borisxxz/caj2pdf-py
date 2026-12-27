# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller specification producing dual launchers sharing one `_internal/` folder.

Outputs under `dist/caj2pdf-py/`:
  - `caj2pdf-py.exe`  (console subsystem: `convert`, `inspect`, `web`, `gui`)
  - `caj2pdf-gui.exe` (windowed subsystem: desktop UI without console window)
  - `_internal/`      (shared Python runtime, dependencies, NiceGUI & WebView2 assets)

Zero document fonts (`.ttf`/`.otf`/`.ttc`) and zero document samples are bundled.
"""

from __future__ import annotations

import sys
import tomllib
from importlib import metadata
from pathlib import Path

from packaging.version import Version

from PyInstaller.utils.hooks import (
    collect_data_files,
    collect_dynamic_libs,
    collect_submodules,
    copy_metadata,
)

SPEC_DIR = Path(SPECPATH).resolve()
REPO_ROOT = SPEC_DIR.parent
SRC_DIR = REPO_ROOT / "src"
ICON_PATH = SPEC_DIR / "caj2pdf.ico"
ICON_ARG = str(ICON_PATH) if ICON_PATH.is_file() else None
VERSION = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text("utf-8"))["project"]["version"]
if metadata.version("caj2pdf-py") != VERSION:
    raise SystemExit("Installed metadata does not match pyproject.toml. Sync the build environment.")


def launcher_version(filename: str, description: str):
    """Use one release version for Explorer, both executables and runtime metadata."""
    if sys.platform != "win32":
        return None
    from PyInstaller.utils.win32 import versioninfo as vi

    numeric = (Version(VERSION).release + (0, 0, 0, 0))[:4]
    fields = [
        vi.StringStruct("FileDescription", description),
        vi.StringStruct("FileVersion", VERSION),
        vi.StringStruct("OriginalFilename", filename),
        vi.StringStruct("ProductName", "caj2pdf-py"),
        vi.StringStruct("ProductVersion", VERSION),
    ]
    return vi.VSVersionInfo(
        ffi=vi.FixedFileInfo(filevers=numeric, prodvers=numeric),
        kids=[
            vi.StringFileInfo([vi.StringTable("080404B0", fields)]),
            vi.VarFileInfo([vi.VarStruct("Translation", [2052, 1200])]),
        ],
    )


datas: list[tuple[str, str]] = []
binaries: list[tuple[str, str]] = []
hiddenimports: list[str] = []

# Package metadata so `importlib.metadata.version("caj2pdf-py")` works when frozen.
datas += copy_metadata("caj2pdf-py")
datas += copy_metadata("nicegui")

# NiceGUI static web assets (JS/CSS/Quasar woff2 UI icons; zero TTF/OTF/TTC document fonts).
datas += collect_data_files("nicegui")

# pywebview + pythonnet / clr_loader native Windows WebView2 bridge.
datas += collect_data_files("webview")
binaries += collect_dynamic_libs("webview")
datas += collect_data_files("clr_loader")
binaries += collect_dynamic_libs("clr_loader")
datas += collect_data_files("pythonnet")
binaries += collect_dynamic_libs("pythonnet")

# Numba / llvmlite native runtime shared library.
binaries += collect_dynamic_libs("llvmlite")

# Explicit hidden imports for lazy modules, uvicorn ASGI protocols, and WebView2 bridge.
hiddenimports += [
    "caj2pdf_py.core._jbig1_kernel",
    "caj2pdf_py.core.jbig2._jbig2_kernel",
    "caj2pdf_py.ui.app",
    "caj2pdf_py.ui.delivery",
    "caj2pdf_py.ui.intake",
    "clr",
    "webview.platforms.winforms",
    "webview.platforms.edgechromium",
    "webview.platforms.mshtml",
    "uvicorn.logging",
    "uvicorn.loops.auto",
    "uvicorn.loops.asyncio",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.protocols.http.httptools_impl",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.protocols.websockets.websockets_impl",
    "uvicorn.protocols.websockets.wsproto_impl",
    "uvicorn.lifespan.on",
    "uvicorn.lifespan.off",
    "engineio.async_drivers.asgi",
    "socketio.async_server",
]
hiddenimports += collect_submodules("clr_loader")
hiddenimports += collect_submodules("cryptography.hazmat.backends")

# Exclude dev/test/unused packages to keep the bundle lean and clean.
excludes = [
    "pytest",
    "_pytest",
    "mypy",
    "ruff",
    "hypothesis",
    "pypdf",
    "pypdfium2",
    "fontTools",
    "tkinter",
    "_tkinter",
    "matplotlib",
    "scipy",
    "pandas",
    "PIL",
    "IPython",
    "jupyter",
]

cli_a = Analysis(
    [str(SPEC_DIR / "entry_cli.py")],
    pathex=[str(SRC_DIR)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    optimize=0,
)

gui_a = Analysis(
    [str(SPEC_DIR / "entry_gui.py")],
    pathex=[str(SRC_DIR)],
    binaries=[],
    datas=[],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    optimize=0,
)

# Share `cli_pyz` and `cli_a`'s runtime bundle between both launchers so there is zero
# duplicated bytecode/DLL payload and identical module visibility in console & GUI modes.
cli_pyz = PYZ(cli_a.pure)

cli_exe = EXE(
    cli_pyz,
    cli_a.scripts,
    [],
    exclude_binaries=True,
    name="caj2pdf-py",
    version=launcher_version("caj2pdf-py.exe", "知网文档转换命令行"),
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
    icon=ICON_ARG,
)

gui_exe = EXE(
    cli_pyz,
    gui_a.scripts,
    [],
    exclude_binaries=True,
    name="caj2pdf-gui",
    version=launcher_version("caj2pdf-gui.exe", "知网文档转换桌面版"),
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    icon=ICON_ARG,
)

# Analysis hooks add distribution metadata automatically. Filter at the final
# collection point so an editable install never ships workspace paths or caches.
runtime_data = [
    entry for entry in cli_a.datas
    if Path(entry[0]).name not in {"direct_url.json", "uv_build.json", "uv_cache.json"}
]

coll = COLLECT(
    cli_exe,
    cli_a.binaries,
    runtime_data,
    gui_exe,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="caj2pdf-py",
)
