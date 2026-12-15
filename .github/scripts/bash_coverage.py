#!/usr/bin/env python3
"""Measure the shell scripts' line coverage with kcov and hold it at 100%.

The shell that stays shell (the CLI container installer, the two client
examples and the PCS and HyperPod node scripts) has BATS behavior tests, and
``unit:bats:shell`` runs them under kcov (Ubuntu's ``kcov`` package) to see
which lines of each script they run. The floor is the one the Python and
Node.js jobs enforce: every line kcov counts, in every tracked ``*.sh``
outside ``tests/``, must run. There is no exclusion list and no exclusion
marker; a script kcov cannot measure is restructured until it can.

``run OUT -- COMMAND...``
    Runs COMMAND (``bats tests/BATS/``) under kcov, which writes to
    ``OUT/kcov``; an earlier run there is removed first, since kcov would
    merge into it. Exits with COMMAND's status.

    kcov's bash engine turns on ``set -x`` in every bash process through
    ``BASH_ENV`` and reads all of their traces from one stream. Its reader
    takes a trace line with an odd number of unescaped apostrophes for a
    quoted string that goes on, and skips lines until the count evens out.
    Bash traces a word holding both a line break and an apostrophe as
    ``$'...\\'...'``, which counts odd, and bats' own functions trace such
    words for any test whose output has both, so tracing the whole run drops
    records of the scripts under test. The command therefore runs through a
    wrapper that puts a filter in ``BASH_ENV`` in place of kcov's helper; the
    filter sources the helper only in a bash process whose ``$0`` is a
    tracked script. A suite has to run the script itself (``bash
    "$REPO_ROOT/scripts/x.sh"``), not a copy and not by sourcing it, for its
    lines to count, and a script must not trace such a word itself.

``check OUT [--report DIR]``
    Reads kcov's Cobertura report under ``OUT/kcov`` and fails unless every
    tracked script is in it with every counted line run. A script missing
    from the report fails too: that is what a suite that never runs its
    script, or runs only a copy of it, looks like. ``--report DIR`` copies
    kcov's HTML report to DIR with a ``summary.json``, whatever the verdict;
    ``pages.yml`` publishes it at ``/bash-coverage/`` and renders the README's
    Bash badge from the summary.

Run both on Linux, as CI does (kcov on macOS hangs under bats)::

    python3 .github/scripts/bash_coverage.py run coverage -- bats tests/BATS/
    python3 .github/scripts/bash_coverage.py check coverage --report coverage/report

Exit codes::

    0  check: every tracked script is fully covered
    1  check: a tracked script has lines that never ran, or is not in the report
    2  kcov is not installed, git cannot list the scripts, or the report is
       missing or unreadable
    run exits with COMMAND's status, or 2 for the errors above.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess  # nosec B404  # fixed argv lists, no shell
import sys

# The XML-attack rules suppressed on the next lines are about untrusted input.
# The only document this script parses is the report kcov wrote a step earlier
# in the same job, so there is no attacker to feed it entities, and defusedxml
# would add a dependency to a standard-library-only script.
import xml.etree.ElementTree as ET  # nosec B405  # nosemgrep: python.lang.security.use-defused-xml.use-defused-xml
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent

#: Where ``run`` points kcov, and where it writes the filter and the wrapper.
KCOV_DIR = "kcov"
FILTER_DIR = "filter"

#: kcov's directory of results merged across runs, which ``check`` ignores:
#: ``run`` makes one run, and that run's report is the one published.
MERGED_DIR = "kcov-merged"

#: kcov's own state in a run's directory, left out of the published report.
REPORT_IGNORE = ("*.db", "metadata")

#: ``BASH_ENV`` for every bash process the command starts. It sources kcov's
#: helper (``set -x`` with kcov's ``PS4``) only when ``$0`` is a tracked
#: script, resolved through symbolic links so the comparison is with the
#: physical paths ``GCO_KCOV_SCRIPTS`` lists.
ENV_FILTER = """\
# Written by .github/scripts/bash_coverage.py: kcov traces only the tracked scripts.
case "$0" in
    */*) __gco_kcov_dir="$(CDPATH= cd -P -- "${0%/*}" 2>/dev/null && pwd -P)" || __gco_kcov_dir= ;;
    *) __gco_kcov_dir="$(pwd -P 2>/dev/null)" || __gco_kcov_dir= ;;
esac
case "${GCO_KCOV_SCRIPTS-}" in
    *"|$__gco_kcov_dir/${0##*/}|"*) unset __gco_kcov_dir; . "$GCO_KCOV_HELPER" ;;
    *) unset __gco_kcov_dir ;;
esac
"""

#: The program kcov runs: it keeps kcov's helper for the filter and runs the
#: command with the filter in ``BASH_ENV``. kcov traces its first line only.
WRAPPER = """\
#!/usr/bin/env bash
set +x
export GCO_KCOV_HELPER="$BASH_ENV"
export BASH_ENV="${0%/*}/env.sh"
exec "$@"
"""


class CoverageError(Exception):
    """kcov, git or the report is not there or not what it should be."""


def tracked_scripts(root: Path = REPO_ROOT) -> list[str]:
    """Every tracked ``*.sh`` outside ``tests/``, repository-relative and sorted."""
    result = subprocess.run(  # nosec B603 B607  # fixed argv, git from PATH
        ["git", "ls-files", "-z", "--", "*.sh", ":!:tests/"],
        cwd=root,
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        detail = result.stderr.decode(errors="replace").strip()
        raise CoverageError(f"git ls-files failed in {root}: {detail}")
    scripts = sorted(raw.decode() for raw in result.stdout.split(b"\0") if raw)
    if not scripts:
        raise CoverageError(f"git ls-files lists no *.sh outside tests/ in {root}")
    return scripts


def run(out: Path, command: list[str], root: Path = REPO_ROOT) -> int:
    """Run ``command`` under kcov, tracing only the tracked scripts."""
    scripts = [str((root / rel).resolve()) for rel in tracked_scripts(root)]
    kcov = shutil.which("kcov")
    if kcov is None:
        raise CoverageError("kcov is not installed; on Ubuntu: sudo apt-get install kcov")
    out = out.resolve()
    shutil.rmtree(out / KCOV_DIR, ignore_errors=True)
    filters = out / FILTER_DIR
    filters.mkdir(parents=True, exist_ok=True)
    (filters / "env.sh").write_text(ENV_FILTER, encoding="utf-8")
    # Named after the command, which is the name kcov's report shows.
    wrapper = filters / Path(command[0]).name
    wrapper.write_text(WRAPPER, encoding="utf-8")
    wrapper.chmod(0o755)
    env = dict(os.environ, GCO_KCOV_SCRIPTS="|" + "|".join(scripts) + "|")
    argv = [kcov, f"--include-path={','.join(scripts)}", str(out / KCOV_DIR), str(wrapper)]
    print(f"kcov: tracing {len(scripts)} scripts while running: {' '.join(command)}", flush=True)
    return subprocess.run([*argv, *command], cwd=root, env=env, check=False).returncode  # nosec B603  # fixed argv


def find_report(kcov_dir: Path) -> Path:
    """The Cobertura report of the one kcov run under ``kcov_dir``.

    kcov writes a run to ``<command>.<hash>/`` and links ``<command>`` to it,
    so the link is skipped along with the merged directory.
    """
    reports = sorted(
        path
        for path in kcov_dir.glob("*/cobertura.xml")
        if path.parent.name != MERGED_DIR and not path.parent.is_symlink()
    )
    if not reports:
        raise CoverageError(f"no kcov report (*/cobertura.xml) under {kcov_dir}")
    if len(reports) > 1:
        runs = ", ".join(path.parent.name for path in reports)
        raise CoverageError(f"more than one kcov run under {kcov_dir} ({runs}); run `run` again")
    return reports[0]


def _number(value: str | None, what: str, report: Path) -> int:
    try:
        return int(value or "")
    except ValueError:
        raise CoverageError(f"{report}: {what} is not a number: {value!r}") from None


def read_hits(report: Path, root: Path = REPO_ROOT) -> dict[str, dict[int, int]]:
    """Line number to hit count for each file in the report under ``root``.

    kcov names a file relative to the report's ``<source>`` directory, or
    absolutely when it is the only file; ``Path(source) / filename`` gives
    the path either way. Files outside ``root`` are left out.
    """
    try:
        tree = ET.parse(report)  # nosec B314  # nosemgrep: python.lang.security.use-defused-xml-parse.use-defused-xml-parse
    except (OSError, ET.ParseError) as exc:
        raise CoverageError(f"could not read {report}: {exc}") from exc
    source = tree.getroot().findtext("sources/source") or ""
    hits: dict[str, dict[int, int]] = {}
    for element in tree.getroot().iter("class"):
        path = (Path(source) / (element.get("filename") or "")).resolve()
        if not path.is_relative_to(root):
            continue
        lines = hits.setdefault(path.relative_to(root).as_posix(), {})
        for line in element.iter("line"):
            number = _number(line.get("number"), "a line number", report)
            count = _number(line.get("hits"), f"the hit count of line {number}", report)
            lines[number] = max(lines.get(number, 0), count)
    return hits


def line_ranges(numbers: list[int]) -> str:
    """``[1, 2, 3, 5]`` as ``1-3, 5``."""
    spans: list[list[int]] = []
    for number in sorted(numbers):
        if spans and number == spans[-1][1] + 1:
            spans[-1][1] = number
        else:
            spans.append([number, number])
    return ", ".join(str(a) if a == b else f"{a}-{b}" for a, b in spans)


@dataclass(frozen=True)
class Result:
    """One tracked script's lines: those kcov counts, and those that never ran."""

    path: str
    counted: int
    missed: tuple[int, ...]
    in_report: bool


def evaluate(scripts: list[str], hits: dict[str, dict[int, int]]) -> list[Result]:
    """The result for every tracked script, in inventory order."""
    results = []
    for path in scripts:
        lines = hits.get(path)
        if lines is None:
            results.append(Result(path, 0, (), in_report=False))
            continue
        missed = tuple(sorted(number for number, count in lines.items() if count == 0))
        results.append(Result(path, len(lines), missed, in_report=True))
    return results


@dataclass(frozen=True)
class Totals:
    """The verdict over every tracked script, and the lines behind it."""

    ok: bool
    covered: int
    counted: int

    @property
    def percent(self) -> float:
        return 100.0 * self.covered / self.counted if self.counted else 0.0


def totals(results: list[Result]) -> Totals:
    counted = sum(result.counted for result in results)
    covered = counted - sum(len(result.missed) for result in results)
    ok = all(result.in_report and not result.missed for result in results)
    return Totals(ok, covered, counted)


def summary(results: list[Result]) -> dict[str, object]:
    """``summary.json``: the verdict, the total and each script's numbers."""
    total = totals(results)
    return {
        "ok": total.ok,
        "percent": total.percent,
        "lines_covered": total.covered,
        "lines_counted": total.counted,
        "scripts": {
            result.path: {
                "in_report": result.in_report,
                "lines_counted": result.counted,
                "lines_missed": list(result.missed),
            }
            for result in results
        },
    }


def write_report(report: Path, destination: Path, document: dict[str, object]) -> None:
    """Copy kcov's HTML report of the run to ``destination``, with ``summary.json``."""
    shutil.rmtree(destination, ignore_errors=True)
    shutil.copytree(report.parent, destination, ignore=shutil.ignore_patterns(*REPORT_IGNORE))
    (destination / "summary.json").write_text(
        json.dumps(document, indent=2) + "\n", encoding="utf-8"
    )


def check(out: Path, report_dir: Path | None = None, root: Path = REPO_ROOT) -> int:
    """Hold every tracked script at 100% of the lines kcov counts."""
    scripts = tracked_scripts(root)
    report = find_report(out / KCOV_DIR)
    results = evaluate(scripts, read_hits(report, root.resolve()))
    for result in results:
        if not result.in_report:
            print(
                f"::error file={result.path}::{result.path} is not in kcov's report: no BATS "
                "suite ran it in place (a copy or a sourced script is not traced)"
            )
        elif result.missed:
            ran = result.counted - len(result.missed)
            print(
                f"::error file={result.path},line={result.missed[0]}::{result.path}: "
                f"{ran}/{result.counted} lines; never ran: {line_ranges(list(result.missed))}"
            )
        else:
            print(f"{result.path}: {result.counted}/{result.counted} lines")
    total = totals(results)
    absent = sum(not result.in_report for result in results)
    print(
        f"Shell coverage: {total.covered}/{total.counted} lines ({total.percent:.2f}%) "
        f"in {len(results) - absent} of {len(results)} scripts"
        + (f"; {absent} not in the report." if absent else ".")
    )
    if report_dir is not None:
        write_report(report, report_dir, summary(results))
        print(f"kcov's report and summary.json are in {report_dir}")
    return 0 if total.ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    actions = parser.add_subparsers(dest="action", required=True)
    run_parser = actions.add_parser("run", help="run a command under kcov")
    run_parser.add_argument("out", type=Path, help="kcov writes to OUT/kcov")
    run_parser.add_argument("command", nargs="+", help="the command, after --")
    check_parser = actions.add_parser("check", help="hold the tracked scripts at 100%%")
    check_parser.add_argument("out", type=Path, help="the directory `run` wrote to")
    check_parser.add_argument(
        "--report", type=Path, help="copy kcov's HTML report here, with summary.json"
    )
    args = parser.parse_args(argv)
    try:
        if args.action == "run":
            return run(args.out, args.command)
        return check(args.out, args.report)
    except CoverageError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
