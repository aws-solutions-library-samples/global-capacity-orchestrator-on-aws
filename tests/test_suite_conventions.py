"""Conventions the test suite keeps about imports between test modules.

A ``Test*`` class or ``test_*`` function imported from another test module is
bound to a private name, because pytest collects every such name a module
holds and would run those tests a second time.

The check parses the test modules (nothing is imported or run) and fails with
the offending imports, so the fix is mechanical.
"""

from __future__ import annotations

import ast
import functools
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent


def _test_modules() -> list[Path]:
    modules = sorted(TESTS_DIR.glob("test_*.py"))
    assert len(modules) > 100, f"sanity floor: only discovered {len(modules)} test modules"
    return modules


@functools.cache
def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def test_test_classes_imported_from_other_test_modules_are_not_collected_again() -> None:
    collected_again = [
        f"{path.name}:{statement.lineno}: from {statement.module} import {alias.name}"
        for path in _test_modules()
        for statement in _tree(path).body
        if isinstance(statement, ast.ImportFrom) and (statement.module or "").startswith("tests.")
        for alias in statement.names
        if (alias.asname or alias.name).startswith(("Test", "test_"))
    ]
    assert not collected_again, (
        "pytest collects every Test* class and test_* function a test module holds, so "
        "these imports run another module's tests again:\n "
        + "\n ".join(collected_again)
        + "\nImport under a private name (import TestX as _XFixtures) or move the shared "
        "code into a tests/_*.py helper module."
    )
