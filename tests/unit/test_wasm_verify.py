"""Exercise CI's strict report checks without requiring Node or a WASM build."""

import runpy
from pathlib import Path

import pytest

VERIFY = runpy.run_path(str(Path(__file__).resolve().parents[2] / "wasm/verify.py"))


@pytest.mark.parametrize(
    ("suite", "cases", "reason"),
    [
        ("wasm/test.mjs", "", "no tests ran"),
        ("node/test.mjs", '<testcase name="node/test.mjs"/>', "no tests ran"),
        ("wasm/test.mjs", '<testcase name="later"><skipped type="todo"/></testcase>', "skipped"),
        (
            "tests/unit/test_node_native.py",
            '<testsuite><testcase name="ok"/>'
            '<testcase name="mixed"><skipped/></testcase></testsuite>',
            "skipped: mixed",
        ),
        ("node/test.mjs", '<testcase name="failed"><failure/></testcase>', "failure: failed"),
        ("node/test.mjs", '<testcase name="setup"><error/></testcase>', "error: setup"),
    ],
)
def test_reject_incomplete_suite(tmp_path: Path, suite: str, cases: str, reason: str) -> None:
    report = tmp_path / "results.xml"
    report.write_text(f"<testsuites>{cases}</testsuites>", encoding="utf-8")
    with pytest.raises(ValueError, match=reason):
        VERIFY["check_report"](report, suite)


def test_accept_nested_report(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    report = tmp_path / "results.xml"
    report.write_text(
        '<testsuites><testsuite><testcase name="mixed"/><testcase name="outline"/>'
        "</testsuite></testsuites>",
        encoding="utf-8",
    )
    VERIFY["check_report"](report, "tests/unit/test_node_native.py")
    assert "2 tests passed" in capsys.readouterr().out
