"""`.github/scripts/bash_coverage.py`, which `unit:bats:shell` runs to measure the
shell scripts' line coverage with kcov and hold it at 100%: `run` against a
scripted kcov and, through real bash, the filter that lets kcov trace only a
tracked script run in place; `check` against synthetic kcov reports.

`run` is driven against a scripted kcov: the argv, the include path, the
environment and the working directory it hands kcov, the earlier run it
removes, the filter and wrapper it writes, the status it returns, and a missing
kcov; and, with a stand-in kcov that starts the wrapper the way kcov does, real
bash shows that the filter sources kcov's helper only in a process running a
tracked script (by absolute, relative or symlinked path, under `-eu` too) and
never for bats-like callers, untracked scripts or copies, and leaks no variable
into the script. `check` reads synthetic kcov output: the one run's Cobertura
report (kcov's link and merged directory skipped, none or two refused),
relative and single-file absolute names, files outside the checkout, malformed
or non-numeric documents; the verdicts (every line run, lines that never ran
with their `::error` annotation and ranges, a script absent from the report)
and the `--report` copy with its `summary.json`, which leaves kcov's state
behind and replaces an earlier copy. `main` wires both subcommands and turns
every error into exit 2.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests._ci_scripts import load_ci_script

gate = load_ci_script("bash_coverage")

DOCTYPE = "<!DOCTYPE coverage SYSTEM 'http://cobertura.sourceforge.net/xml/coverage-04.dtd'>"


def _write_program(path: Path, source: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!{sys.executable} -S\n{source}", encoding="utf-8")
    path.chmod(0o755)
    return path


def _repo(tmp_path: Path) -> Path:
    """A git checkout with two tracked scripts, a tracked test helper and an untracked script."""
    root = tmp_path / "repo"
    for rel in ("scripts/a.sh", "docs/b.sh", "tests/BATS/helpers.sh", "untracked.sh", "README.md"):
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('#!/usr/bin/env bash\necho "$0"\n', encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(
        ["git", "add", "scripts/a.sh", "docs/b.sh", "tests/BATS/helpers.sh", "README.md"],
        cwd=root,
        check=True,
    )
    return root


def _cobertura(source: str, files: dict[str, dict[int, int]]) -> str:
    classes = "".join(
        f'<class name="c{index}" filename="{name}"><lines>'
        + "".join(f'<line number="{number}" hits="{hits}"/>' for number, hits in lines.items())
        + "</lines></class>"
        for index, (name, lines) in enumerate(files.items())
    )
    return (
        f'<?xml version="1.0" ?>\n{DOCTYPE}\n<coverage><sources><source>{source}</source></sources>'
        f'<packages><package name="bats"><classes>{classes}</classes></package></packages></coverage>\n'
    )


def _kcov_run(out: Path, source: str, files: dict[str, dict[int, int]], name: str = "bats") -> Path:
    """kcov's layout for one run: ``<name>.<hash>/`` with its report, a link and kcov-merged."""
    kcov = out / "kcov"
    run_dir = kcov / f"{name}.0123abcd"
    (run_dir / "metadata").mkdir(parents=True)
    (run_dir / "metadata" / "state").write_text("kcov state", encoding="utf-8")
    (run_dir / "coverage.db").write_bytes(b"kcov db")
    (run_dir / "index.html").write_text("<html>kcov</html>", encoding="utf-8")
    (run_dir / "cobertura.xml").write_text(_cobertura(source, files), encoding="utf-8")
    (kcov / name).symlink_to(run_dir)
    (kcov / "kcov-merged").mkdir(exist_ok=True)
    return run_dir


def _full() -> dict[str, dict[int, int]]:
    return {"scripts/a.sh": {2: 3, 4: 1}, "docs/b.sh": {2: 1}}


# --------------------------------------------------------------------------
# tracked_scripts
# --------------------------------------------------------------------------


def test_the_inventory_is_every_tracked_script_outside_tests(tmp_path: Path) -> None:
    assert gate.tracked_scripts(_repo(tmp_path)) == ["docs/b.sh", "scripts/a.sh"]


def test_a_failing_git_is_an_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "no-such-git-dir"))
    with pytest.raises(gate.CoverageError, match="git ls-files failed in"):
        gate.tracked_scripts(tmp_path)


def test_a_checkout_without_scripts_is_an_error(tmp_path: Path) -> None:
    root = tmp_path / "empty"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    with pytest.raises(gate.CoverageError, match=r"lists no \*\.sh outside tests/"):
        gate.tracked_scripts(root)


# --------------------------------------------------------------------------
# run
# --------------------------------------------------------------------------

#: Records what kcov was handed and exits with $FAKE_KCOV_STATUS.
RECORDING_KCOV = """
import json, os, sys
with open(os.environ["FAKE_KCOV_LOG"], "w", encoding="utf-8") as log:
    json.dump(
        {
            "argv": sys.argv[1:],
            "cwd": os.getcwd(),
            "scripts": os.environ.get("GCO_KCOV_SCRIPTS"),
            "earlier_run_left": os.path.exists(os.path.join(sys.argv[2], "stale")),
        },
        log,
    )
sys.exit(int(os.environ.get("FAKE_KCOV_STATUS", "0")))
"""


@pytest.fixture
def recording_kcov(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    _write_program(tmp_path / "bin" / "kcov", RECORDING_KCOV)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    log = tmp_path / "kcov.json"
    monkeypatch.setenv("FAKE_KCOV_LOG", str(log))
    return log


def test_run_hands_kcov_the_inventory_and_the_wrapper(
    tmp_path: Path, recording_kcov: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repo(tmp_path)
    out = tmp_path / "coverage"
    (out / "kcov" / "stale").mkdir(parents=True)
    monkeypatch.setenv("FAKE_KCOV_STATUS", "3")
    assert gate.run(out, ["bats", "tests/BATS/"], root) == 3
    seen = json.loads(recording_kcov.read_text(encoding="utf-8"))
    scripts = [str((root / rel).resolve()) for rel in ("docs/b.sh", "scripts/a.sh")]
    wrapper = out.resolve() / "filter" / "bats"
    assert seen["argv"] == [
        f"--include-path={','.join(scripts)}",
        str(out.resolve() / "kcov"),
        str(wrapper),
        "bats",
        "tests/BATS/",
    ]
    assert seen["scripts"] == f"|{scripts[0]}|{scripts[1]}|"
    assert Path(seen["cwd"]).resolve() == root.resolve()
    assert seen["earlier_run_left"] is False, "kcov would merge into an earlier run"
    assert wrapper.read_text(encoding="utf-8") == gate.WRAPPER
    assert os.access(wrapper, os.X_OK)
    assert (out / "filter" / "env.sh").read_text(encoding="utf-8") == gate.ENV_FILTER


def test_run_without_kcov_is_an_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    monkeypatch.setattr(gate.shutil, "which", lambda name: None)
    with pytest.raises(gate.CoverageError, match="kcov is not installed"):
        gate.run(tmp_path / "coverage", ["bats", "tests/BATS/"], root)


#: Starts the wrapper the way kcov does: with kcov's helper in BASH_ENV.
STAND_IN_KCOV = """
import os, sys
args = sys.argv[1:]
os.environ["BASH_ENV"] = os.environ["FAKE_KCOV_HELPER"]
os.execvp("bash", ["bash", args[2], *args[3:]])
"""

#: Runs scripts every way a suite might, then exits with 7.
CALLER = """
bash "$REPO/scripts/a.sh"
bash -eu "$REPO/scripts/a.sh"
(cd "$REPO/scripts" && bash ./a.sh)
bash "$LINKED/a.sh"
bash "$REPO/untracked.sh"
bash "$COPY"
bash -c 'echo bats-like'
exit 7
"""


def test_the_filter_traces_only_a_tracked_script_run_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    root = _repo(tmp_path)
    (root / "scripts" / "a.sh").write_text(
        'printf "%s %s\\n" "$0" "${__gco_kcov_dir-clean}"\n', encoding="utf-8"
    )
    copy = tmp_path / "copy" / "a.sh"
    copy.parent.mkdir()
    copy.write_text((root / "scripts" / "a.sh").read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "linked").symlink_to(root / "scripts")
    traced = tmp_path / "traced.log"
    helper = tmp_path / "kcov-helper.sh"
    helper.write_text(f'printf "%s\\n" "$0" >> "{traced}"\n', encoding="utf-8")
    _write_program(tmp_path / "bin" / "kcov", STAND_IN_KCOV)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_KCOV_HELPER", str(helper))
    monkeypatch.setenv("REPO", str(root))
    monkeypatch.setenv("LINKED", str(tmp_path / "linked"))
    monkeypatch.setenv("COPY", str(copy))
    out = tmp_path / "coverage"
    capfd.readouterr()
    assert gate.run(out, ["bash", "-c", CALLER], root) == 7
    printed = capfd.readouterr().out
    # kcov's helper runs once in the wrapper itself (which turns tracing off
    # before anything else), then only in the four runs of the tracked script.
    assert traced.read_text(encoding="utf-8").splitlines() == [
        str(out.resolve() / "filter" / "bash"),
        str(root / "scripts" / "a.sh"),
        str(root / "scripts" / "a.sh"),
        "./a.sh",
        str(tmp_path / "linked" / "a.sh"),
    ]
    # The tracked script, its copy and the untracked one ran, and the filter
    # left no variable behind in any of them.
    ran = [line for line in printed.splitlines() if line.endswith(".sh clean")]
    assert len(ran) == 5, printed
    assert f"{root / 'untracked.sh'}" in printed
    assert "bats-like" in printed


# --------------------------------------------------------------------------
# find_report and read_hits
# --------------------------------------------------------------------------


def test_the_report_is_the_one_run_past_the_link_and_the_merged_directory(tmp_path: Path) -> None:
    run_dir = _kcov_run(tmp_path, f"{tmp_path}/", {})
    (tmp_path / "kcov" / "kcov-merged" / "cobertura.xml").write_text("merged", encoding="utf-8")
    assert gate.find_report(tmp_path / "kcov") == run_dir / "cobertura.xml"


def test_no_report_and_two_runs_are_errors(tmp_path: Path) -> None:
    with pytest.raises(gate.CoverageError, match="no kcov report"):
        gate.find_report(tmp_path / "kcov")
    _kcov_run(tmp_path, f"{tmp_path}/", {}, name="bats")
    _kcov_run(tmp_path, f"{tmp_path}/", {}, name="bash")
    with pytest.raises(
        gate.CoverageError, match=r"more than one kcov run .*bash\.0123abcd, bats\.0123abcd"
    ):
        gate.find_report(tmp_path / "kcov")


def test_hits_are_read_relative_to_the_source_and_kept_inside_the_checkout(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "scripts").mkdir(parents=True)
    files = {
        "repo/scripts/a.sh": {2: 0, 4: 5},
        "elsewhere/bats-core/test_functions.bash": {380: 9},
    }
    report = _kcov_run(tmp_path, f"{tmp_path}/", files) / "cobertura.xml"
    assert gate.read_hits(report, root.resolve()) == {"scripts/a.sh": {2: 0, 4: 5}}


def test_a_lone_file_is_named_absolutely_and_a_repeated_line_keeps_its_highest_count(
    tmp_path: Path,
) -> None:
    root = tmp_path / "repo"
    script = root / "scripts" / "a.sh"
    script.parent.mkdir(parents=True)
    # kcov's shape for a single file: the file itself, slash-terminated, as the source.
    report = tmp_path / "cobertura.xml"
    report.write_text(
        _cobertura(f"{script}/", {str(script): {2: 0}}).replace(
            "</lines>", '<line number="2" hits="4"/><line number="2" hits="1"/></lines>'
        ),
        encoding="utf-8",
    )
    assert gate.read_hits(report, root.resolve()) == {"scripts/a.sh": {2: 4}}


def test_a_document_that_is_not_xml_is_an_error(tmp_path: Path) -> None:
    report = tmp_path / "cobertura.xml"
    report.write_text("<coverage><sources>", encoding="utf-8")
    with pytest.raises(gate.CoverageError, match="could not read"):
        gate.read_hits(report, tmp_path)


@pytest.mark.parametrize(
    ("line", "message"),
    [
        ('<line number="x" hits="1"/>', "a line number is not a number: 'x'"),
        ('<line number="3"/>', "the hit count of line 3 is not a number: None"),
    ],
)
def test_a_line_that_is_not_kcovs_is_an_error(tmp_path: Path, line: str, message: str) -> None:
    report = tmp_path / "cobertura.xml"
    document = _cobertura(f"{tmp_path}/", {"a.sh": {}})
    report.write_text(document.replace("</lines>", f"{line}</lines>"), encoding="utf-8")
    with pytest.raises(gate.CoverageError, match=message):
        gate.read_hits(report, tmp_path)


def test_a_missing_report_file_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(gate.CoverageError, match="could not read"):
        gate.read_hits(tmp_path / "absent.xml", tmp_path)


# --------------------------------------------------------------------------
# The verdict
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("numbers", "text"),
    [([], ""), ([4], "4"), ([3, 1, 2, 7, 9, 8], "1-3, 7-9"), ([5, 6, 10], "5-6, 10")],
)
def test_line_ranges(numbers: list[int], text: str) -> None:
    assert gate.line_ranges(numbers) == text


def test_the_summary_counts_every_script_and_an_empty_one_is_zero_percent() -> None:
    results = gate.evaluate(["a.sh", "b.sh", "c.sh"], {"a.sh": {1: 1, 2: 0, 3: 2}, "b.sh": {1: 1}})
    assert gate.summary(results) == {
        "ok": False,
        "percent": 75.0,
        "lines_covered": 3,
        "lines_counted": 4,
        "scripts": {
            "a.sh": {"in_report": True, "lines_counted": 3, "lines_missed": [2]},
            "b.sh": {"in_report": True, "lines_counted": 1, "lines_missed": []},
            "c.sh": {"in_report": False, "lines_counted": 0, "lines_missed": []},
        },
    }
    assert gate.totals([]).percent == 0.0


# --------------------------------------------------------------------------
# check
# --------------------------------------------------------------------------


def test_every_line_run_passes_and_the_report_is_published_without_kcovs_state(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _repo(tmp_path)
    out = tmp_path / "coverage"
    _kcov_run(out, f"{root}/", _full())
    destination = out / "report"
    destination.mkdir(parents=True)
    (destination / "left-over.html").write_text("an earlier copy", encoding="utf-8")
    assert gate.check(out, destination, root) == 0
    assert capsys.readouterr().out.splitlines() == [
        "docs/b.sh: 1/1 lines",
        "scripts/a.sh: 2/2 lines",
        "Shell coverage: 3/3 lines (100.00%) in 2 of 2 scripts.",
        f"kcov's report and summary.json are in {destination}",
    ]
    assert sorted(path.name for path in destination.iterdir()) == [
        "cobertura.xml",
        "index.html",
        "summary.json",
    ]
    document = json.loads((destination / "summary.json").read_text(encoding="utf-8"))
    assert document["ok"] is True
    assert document["percent"] == 100.0


def test_lines_that_never_ran_fail_with_an_annotation_at_the_first(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _repo(tmp_path)
    out = tmp_path / "coverage"
    files = {"scripts/a.sh": {2: 1, 4: 0, 5: 0, 6: 0, 9: 0, 11: 2}, "docs/b.sh": {2: 1}}
    _kcov_run(out, f"{root}/", files)
    assert gate.check(out, out / "report", root) == 1
    printed = capsys.readouterr().out.splitlines()
    assert printed[1] == (
        "::error file=scripts/a.sh,line=4::scripts/a.sh: 2/6 lines; never ran: 4-6, 9"
    )
    assert printed[2] == "Shell coverage: 3/7 lines (42.86%) in 2 of 2 scripts."
    document = json.loads((out / "report" / "summary.json").read_text(encoding="utf-8"))
    assert document["ok"] is False
    assert document["scripts"]["scripts/a.sh"]["lines_missed"] == [4, 5, 6, 9]


def test_a_script_missing_from_the_report_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _repo(tmp_path)
    out = tmp_path / "coverage"
    _kcov_run(out, f"{root}/", {"scripts/a.sh": {2: 1}})
    assert gate.check(out, None, root) == 1
    printed = capsys.readouterr().out.splitlines()
    assert printed == [
        "::error file=docs/b.sh::docs/b.sh is not in kcov's report: no BATS suite ran it in "
        "place (a copy or a sourced script is not traced)",
        "scripts/a.sh: 1/1 lines",
        "Shell coverage: 1/1 lines (100.00%) in 1 of 2 scripts; 1 not in the report.",
    ]
    assert not (out / "report").exists()


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------


def test_main_runs_check_on_this_checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Path, Path | None]] = []

    def check(out: Path, report: Path | None) -> int:
        calls.append((out, report))
        return 0

    monkeypatch.setattr(gate, "check", check)
    assert gate.main(["check", str(tmp_path), "--report", str(tmp_path / "r")]) == 0
    assert gate.main(["check", str(tmp_path)]) == 0
    assert calls == [(tmp_path, tmp_path / "r"), (tmp_path, None)]


def test_main_runs_the_command_after_the_double_dash(tmp_path: Path, recording_kcov: Path) -> None:
    out = tmp_path / "coverage"
    assert gate.main(["run", str(out), "--", "bats", "--tap", "tests/BATS/"]) == 0
    seen = json.loads(recording_kcov.read_text(encoding="utf-8"))
    assert seen["argv"][-3:] == ["bats", "--tap", "tests/BATS/"]
    assert Path(seen["cwd"]).resolve() == gate.REPO_ROOT


def test_main_turns_every_error_into_exit_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert gate.main(["check", str(tmp_path)]) == 2
    assert capsys.readouterr().err.startswith("ERROR: no kcov report (*/cobertura.xml) under ")


def test_main_needs_a_subcommand() -> None:
    with pytest.raises(SystemExit) as excinfo:
        gate.main([])
    assert excinfo.value.code == 2
