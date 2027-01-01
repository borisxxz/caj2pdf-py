"""Optional failure-path tests for wasm/verify.py, using isolated temporary copies.

Run after the normal WASM verification succeeds. No old binaries are needed.
"""

import os
import shutil
import subprocess
import sys
import venv
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PASS = "import test from 'node:test'; test('real', () => {});\n"


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    # Only the suite under test should fail. Keep the other suites minimal.
    for folder in ("wasm", "node", "tests/unit"):
        (tmp_path / folder).mkdir(parents=True)
    shutil.copyfile(ROOT / "wasm/verify.py", tmp_path / "wasm/verify.py")
    for suite in ("wasm/test.mjs", "node/test.mjs"):
        (tmp_path / suite).write_text(PASS, encoding="utf-8")
    (tmp_path / "tests/unit/test_node_native.py").write_text("def test_ok(): pass\n", "utf-8")
    # The runner checks for this file even when using synthetic test suites.
    pkg = tmp_path / "wasm/pkg"
    pkg.mkdir()
    (pkg / "caj2pdf_wasm.wasm").touch()
    return tmp_path


def _reject(root: Path, message: str, *, no_node: bool = False, no_pytest: bool = False) -> None:
    env = os.environ.copy()
    for key in ("PYTHONPATH", "PYTEST_ADDOPTS", "PYTEST_CURRENT_TEST"):
        env.pop(key, None)
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    if no_node:
        env["PATH"] = str(root)
    # verify.py starts another interpreter, so -S on the parent alone isn't enough.
    python = Path(sys.executable)
    if no_pytest:
        venv.create(root / "empty", with_pip=False)
        python = root / "empty" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    result = subprocess.run(
        [python, "-B", "wasm/verify.py"],
        cwd=root,
        env=env,
        timeout=90,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        encoding="utf-8",
        errors="replace",
    )
    assert result.returncode != 0, "a broken verification unexpectedly passed"
    assert message in result.stdout, result.stdout


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("no-node", "Node.js 22+ is required"),
        ("no-wasm", "Missing wasm/pkg"),
        ("no-pytest", "No module named pytest"),
    ],
)
def test_missing_dependencies(workspace: Path, case: str, message: str) -> None:
    if case == "no-wasm":
        (workspace / "wasm/pkg/caj2pdf_wasm.wasm").unlink()
    _reject(workspace, message, no_node=case == "no-node", no_pytest=case == "no-pytest")


@pytest.mark.parametrize(
    ("suite", "content", "message"),
    [
        ("wasm/test.mjs", "export const x = 1;", "wasm/test.mjs: no tests ran"),
        ("node/test.mjs", PASS + "test.skip('off',()=>{});", "node/test.mjs: skipped"),
        ("node/test.mjs", PASS + "test.todo('later');", "node/test.mjs: skipped"),
        (
            "node/test.mjs",
            PASS + "test('broken',()=>{throw Error('intentional failure')});",
            "intentional failure",
        ),
        (
            "tests/unit/test_node_native.py",
            "import pytest\ndef test_x(): pytest.skip('off')",
            "tests/unit/test_node_native.py: skipped",
        ),
        ("tests/unit/test_node_native.py", "# empty", "no tests ran"),
    ],
)
def test_incomplete_suites(workspace: Path, suite: str, content: str, message: str) -> None:
    (workspace / suite).write_text(content + "\n", encoding="utf-8")
    _reject(workspace, message)


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("no-browser", "ERR_MODULE_NOT_FOUND"),
        ("empty-types", "empty package file"),
        ("extra-worker", "worker-preflight.mjs"),
        ("wrong-worker", "outdated Worker"),
        ("missing-guard", "Missing WASM export caj2pdf_hnb_text_guard"),
    ],
)
def test_mixed_or_incomplete_package(workspace: Path, case: str, message: str) -> None:
    wasm = workspace / "wasm"
    for name in ("test.mjs", "selection.mjs"):
        shutil.copyfile(ROOT / "wasm" / name, wasm / name)
    pkg = wasm / "pkg"
    shutil.copytree(ROOT / "wasm/pkg", pkg, dirs_exist_ok=True)
    browser = pkg / "browser.mjs"
    if case == "no-browser":
        browser.unlink()
    elif case == "empty-types":
        (pkg / "browser.d.mts").write_bytes(b"")
    elif case == "extra-worker":
        (pkg / "internal/worker-preflight.mjs").touch()
    elif case == "wrong-worker":
        source = browser.read_text("utf-8")
        outdated = source.replace("worker-preflight-v2.mjs", "worker-preflight.mjs")
        browser.write_text(outdated, "utf-8")
    else:
        # Hide just the export in this copy. Keep the module's string lengths unchanged.
        module = pkg / "caj2pdf_wasm.wasm"
        data = module.read_bytes()
        assert b"caj2pdf_hnb_text_guard" in data
        module.write_bytes(data.replace(b"caj2pdf_hnb_text_guard", b"caj2pdf_hnb_text_other"))
    _reject(workspace, message)
