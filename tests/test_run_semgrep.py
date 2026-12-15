"""`.github/scripts/run_semgrep.py`: semgrep with the repository's rule suppressions.

Every line of `.github/config/semgrep-excluded-rules.txt` that is not blank or
a comment names one rule and becomes a `--exclude-rule` flag (an inline
comment after the id is ignored, and a last line without a newline counts).
Covered here: the flags built from a fixture file, a missing file (no
excludes, the scan still runs), the committed file and its location relative
to the script, the caller's arguments forwarded ahead of the excludes, the
whole command (`semgrep scan --config auto --error ... --json -o
semgrep-report.json .`), and that the script replaces itself with semgrep, so
semgrep's exit status is the job's. It also parses with the Python 3.12
grammar, the python3 of the semgrep image the job runs it in.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from tests._ci_scripts import REPO_ROOT, load_ci_script

run_semgrep = load_ci_script("run_semgrep")


class _Exec(Exception):
    """Stands in for the process replacement ``os.execvp`` performs."""


@pytest.fixture
def executed(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    calls: list[list[str]] = []

    def execvp(file: str, args: list[str]) -> None:
        assert file == args[0]
        calls.append(list(args))
        raise _Exec

    monkeypatch.setattr(run_semgrep.os, "execvp", execvp)
    return calls


def _run(monkeypatch: pytest.MonkeyPatch, rules_file: Path | None, *arguments: str) -> None:
    if rules_file is None:
        monkeypatch.delenv("SEMGREP_EXCLUDE_RULES_FILE", raising=False)
    else:
        monkeypatch.setenv("SEMGREP_EXCLUDE_RULES_FILE", str(rules_file))
    with pytest.raises(_Exec):
        run_semgrep.main(list(arguments))


def _excludes(command: list[str]) -> list[str]:
    return [command[i + 1] for i, word in enumerate(command) if word == "--exclude-rule"]


class TestRulesFile:
    @pytest.mark.parametrize(
        ("content", "rules"),
        [
            ("# header comment\n\nrule.one\nrule.two\n", ["rule.one", "rule.two"]),
            ("# only comments\n\n   \n# another\n", []),
            ("rule.alpha  # keep only the id\n", ["rule.alpha"]),
            ("rule.one\nrule.last", ["rule.one", "rule.last"]),
            ("   rule.indented\n", ["rule.indented"]),
        ],
        ids=("rules", "comments-and-blanks", "inline-comment", "no-final-newline", "indented"),
    )
    def test_each_listed_rule_becomes_one_exclude(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        executed: list[list[str]],
        content: str,
        rules: list[str],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        rules_file = tmp_path / "excluded.txt"
        rules_file.write_text(content, encoding="utf-8")
        _run(monkeypatch, rules_file)
        assert _excludes(executed[0]) == rules
        assert f"applied rule suppressions from {rules_file}" in capsys.readouterr().out

    def test_a_missing_file_excludes_nothing_and_still_scans(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        executed: list[list[str]],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _run(monkeypatch, tmp_path / "does-not-exist.txt")
        assert _excludes(executed[0]) == []
        assert executed[0][:2] == ["semgrep", "scan"]
        assert "no suppression file" in capsys.readouterr().out

    def test_the_committed_file_is_found_from_the_scripts_own_location(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        executed: list[list[str]],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.chdir(tmp_path)
        _run(monkeypatch, None)
        committed = REPO_ROOT / ".github" / "config" / "semgrep-excluded-rules.txt"
        assert f"applied rule suppressions from {committed}" in capsys.readouterr().out
        assert _excludes(executed[0]) == run_semgrep.excluded_rules(committed)

    def test_the_committed_file_excludes_no_rule(self) -> None:
        """The elliptic-curve minimum it held for one release went when the PKIs moved to P-384.

        A rule in the list is a decision this test makes someone state.
        """
        committed = REPO_ROOT / ".github" / "config" / "semgrep-excluded-rules.txt"
        assert run_semgrep.excluded_rules(committed) == []


class TestCommand:
    def test_the_caller_arguments_come_before_the_excludes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, executed: list[list[str]]
    ) -> None:
        rules_file = tmp_path / "excluded.txt"
        rules_file.write_text("rule.one\n", encoding="utf-8")
        _run(monkeypatch, rules_file, "--verbose", "--metrics=off")
        assert executed[0] == [
            "semgrep",
            "scan",
            "--config",
            "auto",
            "--error",
            "--verbose",
            "--metrics=off",
            "--exclude-rule",
            "rule.one",
            "--json",
            "-o",
            "semgrep-report.json",
            ".",
        ]

    def test_the_command_is_printed_before_it_runs(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        executed: list[list[str]],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _run(monkeypatch, tmp_path / "none.txt")
        assert "+ semgrep scan --config auto --error --json -o semgrep-report.json ." in (
            capsys.readouterr().out
        )

    def test_without_arguments_main_reads_the_command_line(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, executed: list[list[str]]
    ) -> None:
        monkeypatch.setattr(sys, "argv", ["run_semgrep.py", "--quiet"])
        monkeypatch.setenv("SEMGREP_EXCLUDE_RULES_FILE", str(tmp_path / "none.txt"))
        with pytest.raises(_Exec):
            run_semgrep.main()
        assert "--quiet" in executed[0]


def test_semgreps_exit_status_is_the_scripts(tmp_path: Path) -> None:
    """The script replaces itself with semgrep, so CI sees semgrep's own status."""
    stub = tmp_path / "bin" / "semgrep"
    stub.parent.mkdir()
    stub.write_text('#!/bin/sh\nprintf \'%s\\n\' "$@" > "$ARGS_OUT"\nexit 7\n', encoding="utf-8")
    stub.chmod(0o755)
    environment: dict[str, Any] = {
        **os.environ,
        "PATH": f"{stub.parent}{os.pathsep}{os.environ['PATH']}",
        "ARGS_OUT": str(tmp_path / "args"),
        "SEMGREP_EXCLUDE_RULES_FILE": str(tmp_path / "none.txt"),
    }
    result = subprocess.run(
        [sys.executable, str(REPO_ROOT / ".github" / "scripts" / "run_semgrep.py")],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 7, result.stderr
    assert (tmp_path / "args").read_text(encoding="utf-8").splitlines()[0] == "scan"


def test_the_script_parses_as_the_semgrep_images_python() -> None:
    """The job runs this with the semgrep image's python3 3.12; 3.14-only syntax would stop it."""
    script = REPO_ROOT / ".github" / "scripts" / "run_semgrep.py"
    ast.parse(script.read_text(encoding="utf-8"), feature_version=(3, 12))
