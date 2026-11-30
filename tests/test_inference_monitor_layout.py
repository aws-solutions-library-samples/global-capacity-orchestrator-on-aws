"""The inference monitor's module layout: its entry module and the
`inference_monitor_*` modules it imports.

``gco/services/inference_monitor.py`` is the service's entry point
(``python -m gco.services.inference_monitor``). ``InferenceMonitor`` is
composed of mixins that the sibling ``inference_monitor_*.py`` modules define.
These checks keep that layout sound:

* the file glob ``inference_monitor*.py``, which the source scans in other
  test modules read, names exactly the modules the entry module imports, and
  they import each other by absolute name only;
* no other module imports the entry module (under ``python -m`` that would
  load a second copy of it);
* no two classes in ``InferenceMonitor``'s MRO define the same attribute, so
  the order of the mixins never decides which method runs;
* the entry module's docstring maps every module;
* every name in the entry module's ``__all__`` resolves;
* every module logs through the entry module's logger, whose name is
  ``__main__`` while the service runs as a module, so a log line names the
  same logger it did when the monitor was a single module.
"""

from __future__ import annotations

import ast
import importlib
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import gco.services.inference_monitor as inference_monitor
from gco.services import inference_monitor_base

ROOT = Path(__file__).resolve().parent.parent
SERVICES = ROOT / "gco" / "services"
ENTRY = "gco.services.inference_monitor"


def _monitor_files() -> list[Path]:
    return sorted(SERVICES.glob("inference_monitor*.py"))


def _imports(path: Path) -> list[ast.Import | ast.ImportFrom]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return [node for node in ast.walk(tree) if isinstance(node, ast.Import | ast.ImportFrom)]


def _imported_monitor_modules(module: str, seen: set[str]) -> set[str]:
    """``module`` and every ``inference_monitor*`` module it imports, transitively."""
    if module in seen:
        return seen
    seen.add(module)
    for node in _imports(SERVICES / f"{module.rpartition('.')[2]}.py"):
        names = [node.module or ""] if isinstance(node, ast.ImportFrom) else []
        names += [alias.name for alias in node.names] if isinstance(node, ast.Import) else []
        for name in names:
            if name.startswith(ENTRY):
                _imported_monitor_modules(name, seen)
    return seen


def test_the_file_glob_names_exactly_the_modules_the_entry_module_imports() -> None:
    globbed = {f"gco.services.{path.stem}" for path in _monitor_files()}
    assert _imported_monitor_modules(ENTRY, set()) == globbed


def test_the_modules_import_by_absolute_name_and_never_import_the_entry_module() -> None:
    for path in _monitor_files():
        for node in _imports(path):
            if isinstance(node, ast.ImportFrom):
                assert node.level == 0, f"{path.name}:{node.lineno}: relative import"
                imported = [node.module] + [f"{node.module}.{alias.name}" for alias in node.names]
            else:
                imported = [alias.name for alias in node.names]
            assert ENTRY not in imported, f"{path.name}:{node.lineno} imports the entry module"


def test_no_two_classes_of_the_monitor_define_the_same_attribute() -> None:
    owners: dict[str, str] = {}
    for cls in inference_monitor.InferenceMonitor.__mro__:
        if not cls.__module__.startswith(ENTRY):
            continue
        for name in vars(cls):
            if name.startswith("__") and name.endswith("__"):
                continue
            assert name not in owners, f"{name} is defined by {owners[name]} and {cls.__name__}"
            owners[name] = cls.__name__


def test_the_entry_modules_docstring_maps_every_module() -> None:
    docstring = inference_monitor.__doc__ or ""
    unlisted = [
        path.stem
        for path in _monitor_files()
        if path.stem != "inference_monitor" and f"\n    {path.stem} " not in docstring
    ]
    assert unlisted == []


def test_every_exported_name_resolves() -> None:
    assert sorted(set(inference_monitor.__all__)) == sorted(inference_monitor.__all__)
    assert [
        name for name in inference_monitor.__all__ if not hasattr(inference_monitor, name)
    ] == []


def test_every_module_logs_through_the_entry_modules_logger() -> None:
    for path in _monitor_files():
        # The names come from the repository's own gco/services/ listing.
        # nosemgrep: python.lang.security.audit.non-literal-import.non-literal-import
        module = importlib.import_module(f"gco.services.{path.stem}")
        if path.stem not in ("inference_monitor", "inference_monitor_base"):
            assert "getLogger(" not in path.read_text(encoding="utf-8"), path.name
        if hasattr(module, "logger"):
            assert module.logger is inference_monitor.logger, path.name


@pytest.mark.parametrize(
    ("main_spec", "name"),
    [
        (SimpleNamespace(name=ENTRY), "__main__"),
        (SimpleNamespace(name="pytest.__main__"), ENTRY),
        (None, ENTRY),
    ],
    ids=["run-as-the-service", "another-program", "no-spec"],
)
def test_the_logger_name_is_the_entry_modules_name(
    monkeypatch: pytest.MonkeyPatch, main_spec: SimpleNamespace | None, name: str
) -> None:
    monkeypatch.setitem(sys.modules, "__main__", SimpleNamespace(__spec__=main_spec))
    assert inference_monitor_base._monitor_logger_name() == name


def test_without_a_main_module_the_logger_name_is_the_dotted_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delitem(sys.modules, "__main__")
    assert inference_monitor_base._monitor_logger_name() == ENTRY


def test_running_the_entry_module_as_main_logs_every_module_as_main() -> None:
    """As under ``python -m``, which runs the entry module with ``__name__ == "__main__"``."""
    script = "\n".join(
        [
            "import asyncio, runpy",
            "asyncio.run = lambda coroutine: coroutine.close()",
            f"entry = runpy.run_module({ENTRY!r}, run_name='__main__', alter_sys=True)",
            "from gco.services import inference_monitor_base",
            "print(entry['logger'].name, inference_monitor_base.logger is entry['logger'])",
        ]
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["__main__", "True"]
