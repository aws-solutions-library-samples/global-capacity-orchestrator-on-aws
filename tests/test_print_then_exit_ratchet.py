"""The print-then-exit ratchet: `cli/` code that prints an error and then exits only shrinks.

A command reports an expected failure with `raise GCOError(message)`
(`cli/errors.py`), from wherever the failure is found; Click prints
`✗ <message>` to stderr and exits 1. The shape it replaced, an error line
printed by hand and an exit right after it (`formatter.print_error(...)` then
`sys.exit(1)`, `click.echo(..., err=True)` then `raise SystemExit(2)`), is
left where the block does more than that or exits with another status. This
module counts those pairs in every `cli/` module and requires each count to
equal the one recorded here: a new pair fails, with the fix in the message,
and a removed pair fails until its count is lowered. A sample module with an
example of every shape the counter reports, and of the near misses it leaves
alone, shows that it still finds what it looks for.
"""

from __future__ import annotations

import ast
from itertools import pairwise
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

#: Print-then-exit pairs per module, as counted by ``_pairs``. A count may only
#: come down: raise ``GCOError`` instead of adding a pair.
RECORDED: dict[str, int] = {
    "cli/commands/analytics_cmd.py": 10,
    "cli/commands/autopilot_cmd.py": 1,
    "cli/commands/capacity_cmd.py": 6,
    "cli/commands/dashboard_cmd.py": 2,
    "cli/commands/inference_cmd.py": 1,
    "cli/commands/jobs_cmd.py": 2,
    "cli/commands/mission_cmd.py": 1,
    "cli/commands/slurm_cmd.py": 1,
    "cli/commands/stacks_cmd.py": 2,
    "cli/commands/swarm_cmd.py": 1,
    "cli/commands/tasks_cmd.py": 3,
    "cli/commands/upgrade_cmd.py": 1,
}

#: What a test failure tells the author.
ADVICE = (
    "report an expected failure with `raise GCOError(message)` from cli/errors.py "
    "instead of printing the error and exiting: Click prints it as `✗ <message>` on "
    "stderr and exits 1 (a subclass sets another `exit_code`). Inside a try whose "
    "`except Exception` would catch it, add `except GCOError: raise` before that "
    "handler. See CONTRIBUTING.md (CLI Errors)."
)


def _is_error_print(statement: ast.stmt) -> bool:
    """An expression statement that writes an error or warning line to stderr.

    ``<formatter>.print_error(...)`` and ``print_warning(...)``,
    ``click.echo(..., err=True)`` and ``click.secho(..., err=True)``, and
    ``print(..., file=sys.stderr)``.
    """
    if not (isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call)):
        return False
    call = statement.value
    func = call.func
    name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
    keywords = {keyword.arg: keyword.value for keyword in call.keywords}
    if name in {"print_error", "print_warning"}:
        return True
    if name in {"echo", "secho"}:
        err = keywords.get("err")
        return isinstance(err, ast.Constant) and err.value is True
    if name == "print":
        return "file" in keywords and ast.unparse(keywords["file"]) == "sys.stderr"
    return False


def _exit_status(statement: ast.stmt) -> ast.expr | None:
    """The status a ``sys.exit(...)`` or ``raise SystemExit(...)`` statement exits with."""
    if isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call):
        call = statement.value
        if ast.unparse(call.func) == "sys.exit" and call.args:
            return call.args[0]
    if (
        isinstance(statement, ast.Raise)
        and isinstance(statement.exc, ast.Call)
        and ast.unparse(statement.exc.func) == "SystemExit"
        and statement.exc.args
    ):
        return statement.exc.args[0]
    return None


def _is_failing_exit(statement: ast.stmt) -> bool:
    status = _exit_status(statement)
    if status is None:
        return False
    return not (isinstance(status, ast.Constant) and status.value in (0, None, False))


def _pairs(source: str) -> list[int]:
    """The line of every error print that the next statement of its block follows with an exit."""
    lines: list[int] = []
    for node in ast.walk(ast.parse(source)):
        for _field, value in ast.iter_fields(node):
            if not isinstance(value, list):
                continue
            statements = [item for item in value if isinstance(item, ast.stmt)]
            for printed, after in pairwise(statements):
                if _is_error_print(printed) and _is_failing_exit(after):
                    lines.append(printed.lineno)
    return sorted(lines)


def _counted() -> dict[str, list[int]]:
    found: dict[str, list[int]] = {}
    for path in sorted((ROOT / "cli").rglob("*.py")):
        lines = _pairs(path.read_text(encoding="utf-8"))
        if lines:
            found[path.relative_to(ROOT).as_posix()] = lines
    return found


def test_no_module_prints_an_error_and_exits_more_than_recorded() -> None:
    grown = {
        path: lines for path, lines in _counted().items() if len(lines) > RECORDED.get(path, 0)
    }
    assert not grown, (
        "new print-then-exit pairs (module: lines of the pairs in it): "
        f"{grown}. {ADVICE} Do not raise the counts in RECORDED."
    )


def test_the_recorded_counts_come_down_with_the_code() -> None:
    counted = {path: len(lines) for path, lines in _counted().items()}
    shrunk = {
        path: (recorded, counted.get(path, 0))
        for path, recorded in RECORDED.items()
        if counted.get(path, 0) < recorded
    }
    assert not shrunk, (
        "these modules have fewer print-then-exit pairs than RECORDED says "
        f"(module: (recorded, now)); lower or drop their entries: {shrunk}"
    )


SAMPLE = """
import sys
import click


def reported(formatter, flag, err):
    if flag:
        formatter.print_error("one")
        sys.exit(1)
    try:
        flag()
    except Exception as exc:
        formatter.print_warning(f"two: {exc}")
        raise SystemExit(2) from exc
    click.echo("three", err=True)
    sys.exit(err)
    click.secho("four", err=True, fg="red")
    raise SystemExit(3)
    print("five", file=sys.stderr)
    sys.exit(1)


def left_alone(formatter, flag):
    formatter.print_error("printed, then something else")
    formatter.print_info("hint")
    sys.exit(1)
    formatter.print_info("a note, not an error")
    sys.exit(1)
    click.echo("to stdout")
    sys.exit(1)
    click.echo("err is not True", err=flag)
    sys.exit(1)
    formatter.print_error("then a successful exit")
    sys.exit(0)
    formatter.print_error("then an exit without a status")
    sys.exit()
    print("to stdout")
    raise SystemExit(1)
"""


def test_the_counter_finds_every_shape_it_names_and_nothing_else() -> None:
    reported = [
        index + 1
        for index, line in enumerate(SAMPLE.splitlines())
        if any(word in line for word in ('"one"', '"two:', '"three"', '"four"', '"five"'))
    ]
    assert len(reported) == 5
    assert _pairs(SAMPLE) == reported


def test_every_recorded_module_exists() -> None:
    missing = sorted(path for path in RECORDED if not (ROOT / path).is_file())
    assert not missing, f"RECORDED names modules that no longer exist: {missing}"
