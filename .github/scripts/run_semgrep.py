#!/usr/bin/env python3
"""Run semgrep with the repository-wide rule suppressions in a data file.

The suppressed rule ids, each with its justification, live in
``.github/config/semgrep-excluded-rules.txt``. Every line that is not blank
and not a ``#`` comment names one rule (anything after the id is ignored, so a
rule may carry an inline comment) and becomes a ``--exclude-rule`` flag.
Keeping the ids in a version-controlled data file, as ``.trivyignore`` and
``.pip-audit-ignore`` do, makes a suppression a reviewed data change rather
than a flag hardwired into workflow YAML, and every caller runs this one
script instead of repeating the flags.

Arguments are passed to ``semgrep scan`` ahead of the scan target, the
repository root. The script then replaces itself with semgrep, so the exit
status is semgrep's. It uses the standard library only: CI runs it inside the
semgrep container image::

    python3 .github/scripts/run_semgrep.py [semgrep scan arguments...]
    SEMGREP_EXCLUDE_RULES_FILE=/path/to/list python3 .github/scripts/run_semgrep.py
"""

from __future__ import annotations

import os
import shlex
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import NoReturn

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_RULES_FILE = REPO_ROOT / ".github" / "config" / "semgrep-excluded-rules.txt"


def excluded_rules(path: Path) -> list[str]:
    """The rule ids ``path`` lists: the first word of each line that is not blank or a comment."""
    rules: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        words = line.split()
        if words and not words[0].startswith("#"):
            rules.append(words[0])
    return rules


def semgrep_command(arguments: Sequence[str], rules: Sequence[str]) -> list[str]:
    """The ``semgrep scan`` command: the caller's arguments, then one exclude flag per rule."""
    excludes = [flag for rule in rules for flag in ("--exclude-rule", rule)]
    return [
        "semgrep",
        "scan",
        "--config",
        "auto",
        "--error",
        *arguments,
        *excludes,
        "--json",
        "-o",
        "semgrep-report.json",
        ".",
    ]


def main(argv: Sequence[str] | None = None) -> NoReturn:
    arguments = list(sys.argv[1:] if argv is None else argv)
    rules_file = Path(os.environ.get("SEMGREP_EXCLUDE_RULES_FILE") or DEFAULT_RULES_FILE)
    if rules_file.is_file():
        rules = excluded_rules(rules_file)
        print(f"run_semgrep: applied rule suppressions from {rules_file}", flush=True)
    else:
        rules = []
        print(f"run_semgrep: no suppression file at {rules_file} (no rule excludes)", flush=True)
    command = semgrep_command(arguments, rules)
    print(f"+ {shlex.join(command)}", flush=True)
    # Replaces this process, so semgrep's exit status is the job's; returns only by raising.
    os.execvp(command[0], command)  # nosec B606  # a fixed semgrep argv, no shell


if __name__ == "__main__":
    main()
