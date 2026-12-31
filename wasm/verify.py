"""Run the three WASM integration suites and reject empty or skipped runs."""

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[1]


def check_report(report: Path, suite: str) -> None:
    cases = ElementTree.parse(report).findall(".//testcase")
    # With no registered tests, node --test reports the file itself as a pass.
    if not cases or (
        suite.endswith(".mjs")
        and len(cases) == 1
        and Path(cases[0].get("name", "")).name == Path(suite).name
    ):
        raise ValueError(f"{suite}: no tests ran")
    for status in ("skipped", "failure", "error"):
        names = [case.get("name", "?") for case in cases if case.find(status) is not None]
        if names:
            raise ValueError(f"{suite}: {status}: {', '.join(names)}")
    print(f"{suite}: {len(cases)} tests passed", flush=True)


def main() -> None:
    node = shutil.which("node")
    if node is None:
        raise SystemExit("Node.js 22+ is required to verify the WASM package")
    version = subprocess.check_output([node, "--version"], text=True).strip()
    if int(version.removeprefix("v").split(".")[0]) < 22:
        raise SystemExit(f"Node.js 22+ required, found {version}")
    if not (ROOT / "wasm/pkg/caj2pdf_wasm.wasm").is_file():
        raise SystemExit("Missing wasm/pkg/caj2pdf_wasm.wasm. Run python wasm/build.py first.")
    print(f"Verifying wasm/pkg with Node.js {version}", flush=True)
    with tempfile.TemporaryDirectory(prefix="caj2pdf-tests-") as tmp:
        for suite in ("wasm/test.mjs", "node/test.mjs", "tests/unit/test_node_native.py"):
            report = Path(tmp) / f"{Path(suite).parent.name}.xml"
            if suite.endswith(".mjs"):
                command = [
                    node,
                    "--test",
                    "--test-reporter=spec",
                    "--test-reporter-destination=stdout",
                    "--test-reporter=junit",
                    f"--test-reporter-destination={report}",
                ]
            else:
                command = [sys.executable, "-m", "pytest", "-q", "-rs", f"--junitxml={report}"]
            subprocess.run([*command, suite], cwd=ROOT, check=True)
            check_report(report, suite)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as exc:
        raise SystemExit(exc.returncode) from None
    except (OSError, ValueError, ElementTree.ParseError) as exc:
        raise SystemExit(f"WASM verification failed: {exc}") from None
