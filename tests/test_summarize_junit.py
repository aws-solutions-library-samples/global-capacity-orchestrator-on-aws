"""Unit tests for ``.github/scripts/summarize_junit.py``.

``unit:cdk:nag-compliance`` runs every cdk-nag configuration in one pytest
session and passes its JUnit report to this script, which writes one Markdown
row per configuration (outcome, seconds, first line of any failure message) to
the log and the step summary. The tests cover every outcome a ``<testcase>`` can
carry, the message trimming and escaping, both JUnit root shapes, and the exit
codes: ``0`` for any readable report, failing cases included, and ``2`` for a
missing or malformed one. Nothing here runs pytest or touches GitHub.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = PROJECT_ROOT / ".github" / "scripts" / "summarize_junit.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("summarize_junit", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Dataclasses resolve their postponed annotations through sys.modules.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


summary = _load()

REPORT = """<?xml version="1.0" encoding="utf-8"?>
<testsuites name="pytest tests">
  <testsuite name="pytest" errors="1" failures="1" skipped="1" tests="5">
    <testcase classname="tests.test_nag_compliance.TestCdkNagCompliance"
              name="test_no_unsuppressed_findings[default-regions]" time="12.34"/>
    <testcase classname="tests.test_nag_compliance.TestCdkNagCompliance"
              name="test_no_unsuppressed_findings[fsx-enabled]" time="9.5">
      <failure message="AssertionError: cdk-nag found 2 finding(s) | with config 'fsx-enabled'.&#10;more">trace</failure>
    </testcase>
    <testcase classname="tests.test_nag_compliance.TestCdkNagCompliance"
              name="test_no_unsuppressed_findings[three-regions]" time="0.1">
      <error>
fixture setup exploded
second line</error>
    </testcase>
    <testcase classname="tests.test_nag_compliance.TestCdkNagCompliance"
              name="test_skipped_case">
      <skipped message="" />
    </testcase>
    <testcase time="1"/>
  </testsuite>
</testsuites>
"""


def _report(tmp_path: Path, text: str = REPORT) -> Path:
    path = tmp_path / "report.xml"
    path.write_text(text, encoding="utf-8")
    return path


def test_every_outcome_is_read_in_report_order(tmp_path: Path) -> None:
    cases = summary.read_cases(_report(tmp_path))
    assert [(case.name, case.outcome) for case in cases] == [
        ("test_no_unsuppressed_findings[default-regions]", "passed"),
        ("test_no_unsuppressed_findings[fsx-enabled]", "failed"),
        ("test_no_unsuppressed_findings[three-regions]", "error"),
        ("test_skipped_case", "skipped"),
        ("?", "passed"),
    ]
    assert [case.seconds for case in cases] == [12.34, 9.5, 0.1, 0.0, 1.0]
    # The message attribute wins, then the element text; either way, line one.
    assert (
        cases[1].message
        == "AssertionError: cdk-nag found 2 finding(s) | with config 'fsx-enabled'."
    )
    assert cases[2].message == "fixture setup exploded"
    assert cases[3].message == ""


def test_a_bare_testsuite_root_is_a_report_too(tmp_path: Path) -> None:
    path = _report(tmp_path, '<testsuite><testcase name="only" time="2"/></testsuite>')
    assert summary.read_cases(path) == [summary.Case("only", "passed", 2.0, "")]


def test_long_messages_are_trimmed_to_one_cell() -> None:
    line = summary._first_line("x" * 500 + "\nsecond")
    assert len(line) == summary.MESSAGE_LIMIT
    assert line.endswith("…")
    assert summary._first_line("   \n  ") == ""


def test_render_counts_outcomes_marks_rows_and_escapes_pipes(tmp_path: Path) -> None:
    table = summary.render(summary.read_cases(_report(tmp_path)), "cdk-nag by configuration")
    lines = table.splitlines()
    assert lines[0] == "### cdk-nag by configuration"
    assert lines[2] == "1 error, 1 failed, 2 passed, 1 skipped"
    assert lines[4] == "| Case | Result | Seconds | Message |"
    assert "| `test_no_unsuppressed_findings[default-regions]` | ✅ passed | 12.3 |  |" in lines
    assert any(
        row.startswith("| `test_no_unsuppressed_findings[fsx-enabled]` | ❌ failed |")
        for row in lines
    )
    assert "finding(s) \\| with config" in table
    assert any("⏭️ skipped" in row for row in lines)
    assert any("❌ error" in row for row in lines)


def test_an_empty_report_says_so() -> None:
    assert "\nno cases\n" in summary.render([], "Empty")


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (None, "no JUnit report"),
        ("<testsuites", "not XML"),
        ("<html><body/></html>", "is not a JUnit report"),
    ],
)
def test_unreadable_reports_exit_two(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], content: str | None, reason: str
) -> None:
    path = tmp_path / "report.xml"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    assert summary.main([str(path)]) == 2
    assert reason in capsys.readouterr().err


def test_main_prints_and_appends_to_the_step_summary(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    step_summary = tmp_path / "summary.md"
    step_summary.write_text("earlier step\n", encoding="utf-8")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(step_summary))
    # A failing case still exits 0: the pytest step decides the job.
    assert summary.main([str(_report(tmp_path)), "--title", "Nag"]) == 0
    printed = capsys.readouterr().out
    assert printed.startswith("### Nag\n")
    written = step_summary.read_text(encoding="utf-8")
    assert written.startswith("earlier step\n### Nag\n")


def test_main_without_a_step_summary_only_prints(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    assert summary.main([str(_report(tmp_path))]) == 0
    assert capsys.readouterr().out.startswith("### Test cases\n")


def test_script_runs_as_a_file(tmp_path: Path) -> None:
    """The workflow invokes it with the runner's ``python3``: stdlib only."""
    completed = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), str(_report(tmp_path))],
        capture_output=True,
        text=True,
        check=False,
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin"},
    )
    assert completed.returncode == 0, completed.stderr
    assert "| Case | Result | Seconds | Message |" in completed.stdout
