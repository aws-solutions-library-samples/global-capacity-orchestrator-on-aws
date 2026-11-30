"""The print-then-exit ratchet, at zero: no `cli/` code prints an error and then exits.

A command reports an expected failure with `raise GCOError(message)`
(`cli/errors.py`), from wherever the failure is found: Click prints
`✗ <message>` to stderr and exits 1, or with the `exit_code` of the subclass
raised (`GCOUsageError` exits 2). Raising replaced an error line printed by
hand with a failing exit as the next statement (`formatter.print_error(...)`
then `sys.exit(1)`, `click.echo(..., err=True)` then `raise SystemExit(2)`).
The ratchet counted the pairs each module had left until the last one was
converted; now this module fails on any pair in a `cli/` module, with the fix
in the message. A sample module with an example of every shape the counter
reports, and of the near misses it leaves alone, shows that it still finds
what it looks for.
"""

from __future__ import annotations

import ast
from itertools import pairwise
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

#: What a test failure tells the author.
ADVICE = (
    "report an expected failure with `raise GCOError(message)` from cli/errors.py "
    "instead of printing the error and exiting: Click prints it as `✗ <message>` on "
    "stderr and exits 1. For another exit status, raise a subclass named for the "
    "reason that sets its own `exit_code`, such as `GCOUsageError` (2). Inside a "
    "try whose `except Exception` would catch it, add `except GCOError: raise` "
    "before that handler. See CONTRIBUTING.md (CLI Errors)."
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


def test_no_module_prints_an_error_and_then_exits() -> None:
    found = _counted()
    assert not found, f"print-then-exit pairs (module: lines of the pairs in it): {found}. {ADVICE}"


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
