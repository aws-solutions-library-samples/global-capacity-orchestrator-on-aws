#!/usr/bin/env python3
"""Render a pytest JUnit report as one Markdown row per test case.

``unit:cdk:nag-compliance`` runs every cdk-nag configuration in one pytest
session. The log already lists each case, but a failure in one configuration
should be readable from the run page without opening the log, so the job
hands its ``--junitxml`` report to this script, which prints a table with each
case's outcome, duration and the first line of any failure message, and
appends the same table to ``$GITHUB_STEP_SUMMARY``.

The table describes the report; it does not judge it. The exit code is ``0``
for any readable report, failures included, because the pytest step already
decides the job, and ``2`` when the report is missing or is not a JUnit
document, so a summary that never ran cannot pass for an empty one. Standard
library only.
"""

from __future__ import annotations

import argparse
import os
import sys

# The XML-attack rules suppressed on the next lines are about untrusted input.
# The only document this script reads is the report pytest wrote a step
# earlier in the same job, so there is no attacker to feed it entities, and
# defusedxml would add a dependency to a standard-library-only script.
import xml.etree.ElementTree as ET  # nosec B405  # nosemgrep: python.lang.security.use-defused-xml.use-defused-xml
from dataclasses import dataclass
from pathlib import Path

#: Longest failure message shown in a table cell.
MESSAGE_LIMIT = 160


@dataclass(frozen=True)
class Case:
    """One ``<testcase>``: its name, outcome, seconds and first message line."""

    name: str
    outcome: str
    seconds: float
    message: str


class ReportError(ValueError):
    """The report is missing or is not a JUnit document (exit 2)."""


def _first_line(text: str) -> str:
    line = text.strip().splitlines()[0] if text.strip() else ""
    if len(line) > MESSAGE_LIMIT:
        line = line[: MESSAGE_LIMIT - 1] + "…"
    return line


def _outcome(element: ET.Element) -> tuple[str, str]:
    """``(outcome, message)`` from a ``<testcase>``'s child elements."""
    for tag, outcome in (("failure", "failed"), ("error", "error"), ("skipped", "skipped")):
        child = element.find(tag)
        if child is not None:
            return outcome, _first_line(child.get("message") or child.text or "")
    return "passed", ""


def read_cases(path: Path) -> list[Case]:
    """Every test case in the report, in report order."""
    if not path.is_file():
        raise ReportError(f"{path}: no JUnit report (did the test step run?)")
    try:
        root = ET.parse(path).getroot()  # nosec B314  # nosemgrep: python.lang.security.use-defused-xml-parse.use-defused-xml-parse
    except ET.ParseError as exc:
        raise ReportError(f"{path}: not XML: {exc}") from exc
    if root.tag not in ("testsuites", "testsuite"):
        raise ReportError(f"{path}: root element <{root.tag}> is not a JUnit report")
    cases: list[Case] = []
    for element in root.iter("testcase"):
        outcome, message = _outcome(element)
        cases.append(
            Case(
                name=element.get("name", "?"),
                outcome=outcome,
                seconds=float(element.get("time") or 0),
                message=message,
            )
        )
    return cases


def render(cases: list[Case], title: str) -> str:
    """Markdown: a heading, the outcome counts, and one row per case."""
    counts: dict[str, int] = {}
    for case in cases:
        counts[case.outcome] = counts.get(case.outcome, 0) + 1
    tally = ", ".join(f"{counts[outcome]} {outcome}" for outcome in sorted(counts)) or "no cases"
    marks = {"passed": "✅", "skipped": "⏭️"}
    lines = [
        f"### {title}",
        "",
        tally,
        "",
        "| Case | Result | Seconds | Message |",
        "|------|--------|--------:|---------|",
    ]
    for case in cases:
        message = case.message.replace("|", "\\|")
        mark = marks.get(case.outcome, "❌")
        lines.append(f"| `{case.name}` | {mark} {case.outcome} | {case.seconds:.1f} | {message} |")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("report", type=Path, help="pytest --junitxml output")
    parser.add_argument("--title", default="Test cases", help="heading of the table")
    args = parser.parse_args(argv)
    try:
        cases = read_cases(args.report)
    except ReportError as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 2
    table = render(cases, args.title)
    print(table)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with Path(summary).open("a", encoding="utf-8") as handle:
            handle.write(table + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
