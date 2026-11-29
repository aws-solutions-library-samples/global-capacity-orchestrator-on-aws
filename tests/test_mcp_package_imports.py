"""``gco_mcp`` is one regular package that imports without any change to ``sys.path``.

Through v9.4.0 ``gco_mcp`` was a namespace package whose modules imported each
other by bare name (``from server import mcp``), so ``gco_mcp/`` itself had to
be on ``sys.path``. Its generic module names (``server``, ``tools``,
``resources``, ``audit``, ``version``) could then shadow installed packages, and
a module imported under both spellings ran twice. These tests hold the
regular-package layout in place: the package and every subpackage has an
``__init__.py``; no module imports a sibling by bare name or touches
``sys.path`` (``run_mcp.py`` does so only when run as a script); nothing in
``cli/``, ``gco/``, ``scripts/``, ``.github/scripts/`` or ``tests/`` puts
``gco_mcp/`` on ``sys.path``; importing ``gco_mcp.run_mcp`` in
a fresh interpreter leaves ``sys.path`` as it was and loads every module under
its ``gco_mcp.*`` name; and ``python gco_mcp/run_mcp.py`` swaps the package
directory Python put first on ``sys.path`` for the checkout root, runs the
server once, and exits when its stdin closes. ``_put_checkout_root_first`` is
also covered directly.
"""

from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

import gco_mcp.run_mcp as run_mcp

REPO_ROOT = Path(__file__).resolve().parent.parent
PACKAGE_DIR = REPO_ROOT / "gco_mcp"
_MARKER = "<<<GCO_MCP_IMPORT_PROBE>>>"

#: The package's own top-level names: its modules and subpackages.
_OWN_NAMES = frozenset(
    {path.stem for path in PACKAGE_DIR.glob("*.py") if path.stem != "__init__"}
    | {path.parent.name for path in PACKAGE_DIR.glob("*/__init__.py")}
)

#: Lists every module loaded from gco_mcp/ under a name outside the package.
_BARE_MODULES = """
def _bare_modules(package_dir):
    return sorted(
        name
        for name, module in list(sys.modules.items())
        if (getattr(module, "__file__", None) or "").startswith(package_dir + os.sep)
        and name not in ("__main__", "__mp_main__")
        and name != "gco_mcp"
        and not name.startswith("gco_mcp.")
    )


def _shadowing(package_dir, names):
    found = {}
    for name in names:
        spec = importlib.util.find_spec(name)
        origin = (spec.origin or "") if spec is not None else ""
        if origin.startswith(package_dir + os.sep):
            found[name] = origin
    return found
"""

_IMPORT_PROBE = (
    "import importlib.util, json, os, sys\n"
    + _BARE_MODULES
    + """
before = list(sys.path)
import gco_mcp.run_mcp
package_dir = os.path.dirname(os.path.realpath(gco_mcp.__file__))
print(MARKER + json.dumps({
    "path_unchanged": sys.path == before,
    "bare": _bare_modules(package_dir),
    "shadowing": _shadowing(package_dir, json.loads(sys.argv[1])),
    "package_file": gco_mcp.__file__,
}))
"""
)

_SCRIPT_PROBE = (
    "import importlib.util, json, os, runpy, sys\n"
    + _BARE_MODULES
    + """
names = json.loads(sys.argv[1])
script = os.path.realpath(sys.argv[2])
package_dir = os.path.dirname(script)
# What the interpreter does for ``python gco_mcp/run_mcp.py``.
sys.argv = [script]
sys.path[0] = package_dir
try:
    runpy.run_path(script, run_name="__main__")
except SystemExit as exc:
    exit_code = exc.code
else:
    exit_code = None
import gco_mcp.run_mcp as entrypoint
print(MARKER + json.dumps({
    "first_entry": sys.path[0],
    "package_dir_on_path": any(os.path.realpath(p or ".") == package_dir for p in sys.path),
    "entrypoint_name": entrypoint.__name__,
    "entrypoint_complete": bool(getattr(entrypoint, "_RUN_MCP_IMPORT_COMPLETE", False)),
    "bare": _bare_modules(package_dir),
    "shadowing": _shadowing(package_dir, names),
    "exit_code": exit_code,
}))
"""
)


def _run_probe(probe: str, *args: str) -> dict[str, object]:
    """Run ``probe`` in a fresh interpreter from the checkout root; return its report."""
    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    env.pop("GCO_MCP_ROLE_ARN", None)  # no role assumption at startup
    completed = subprocess.run(
        [sys.executable, "-c", probe.replace("MARKER", repr(_MARKER)), *args],
        cwd=REPO_ROOT,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr[-3000:]
    for line in completed.stdout.splitlines():
        if line.startswith(_MARKER):
            report: dict[str, object] = json.loads(line[len(_MARKER) :])
            return report
    raise AssertionError("probe printed no report:\n" + completed.stdout[-3000:])


def _python_sources(*roots: Path) -> list[Path]:
    return sorted(
        path for root in roots for path in root.rglob("*.py") if "__pycache__" not in path.parts
    )


def test_the_package_and_every_subpackage_has_an_init_module() -> None:
    directories = {path.parent for path in _python_sources(PACKAGE_DIR)}

    assert (
        sorted(
            str(d.relative_to(REPO_ROOT)) for d in directories if not (d / "__init__.py").is_file()
        )
        == []
    )
    assert Path(sys.modules["gco_mcp"].__file__ or "") == PACKAGE_DIR / "__init__.py"
    # The own-name set the other checks use found the real layout.
    assert {"server", "run_mcp", "tools", "resources", "mission"} <= _OWN_NAMES


def test_no_module_imports_a_sibling_by_its_bare_name() -> None:
    offenders = []
    for path in _python_sources(PACKAGE_DIR):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module]
            elif isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            else:
                continue
            for name in names:
                if name.split(".")[0] in _OWN_NAMES:
                    offenders.append(f"{path.relative_to(REPO_ROOT)}:{node.lineno}: {name}")

    assert offenders == [], (
        "import gco_mcp modules relatively (from ..server import mcp) or as "
        "gco_mcp.<module>:\n" + "\n".join(offenders)
    )


def _is_main_guard(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.If)
        and isinstance(node.test, ast.Compare)
        and isinstance(node.test.left, ast.Name)
        and node.test.left.id == "__name__"
        and any(
            isinstance(c, ast.Constant) and c.value == "__main__" for c in node.test.comparators
        )
    )


def _sys_path_uses(tree: ast.Module) -> list[int]:
    """Line numbers that read or change ``sys.path`` outside a ``__main__`` guard.

    Follows ``import sys as <alias>`` and counts ``from sys import path``.
    """
    guarded: set[int] = set()
    for node in ast.walk(tree):
        if _is_main_guard(node):
            guarded.update(id(child) for child in ast.walk(node))
    sys_names = {
        alias.asname or alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
        if alias.name == "sys"
    }
    uses = []
    for node in ast.walk(tree):
        if id(node) in guarded:
            continue
        if (
            isinstance(node, ast.Attribute)
            and node.attr == "path"
            and isinstance(node.value, ast.Name)
            and node.value.id in sys_names
        ) or (
            isinstance(node, ast.ImportFrom)
            and node.module == "sys"
            and any(alias.name == "path" for alias in node.names)
        ):
            uses.append(node.lineno)
    return sorted(uses)


def test_no_module_touches_sys_path_unless_run_as_a_script() -> None:
    offenders = {
        str(path.relative_to(REPO_ROOT)): lines
        for path in _python_sources(PACKAGE_DIR)
        if (lines := _sys_path_uses(ast.parse(path.read_text(encoding="utf-8"))))
    }

    assert offenders == {}


def test_the_sys_path_check_skips_only_main_guarded_code() -> None:
    tree = ast.parse(
        "import sys\n"
        "import sys as _s\n"
        "if __name__ == '__main__':\n"
        "    sys.path.insert(0, 'x')\n"
        "sys.path.append('y')\n"
        "_s.path.insert(0, 'z')\n"
        "from sys import path\n"
    )

    assert _sys_path_uses(tree) == [5, 6, 7]


_GCO_MCP_ON_PATH = re.compile(r"sys\.path\.(?:insert|append)\([^)\n]*gco_mcp")


@pytest.mark.parametrize("tree", ["cli", "gco", "scripts", "tests", ".github/scripts"])
def test_nothing_puts_the_package_directory_on_sys_path(tree: str) -> None:
    """Callers import ``gco_mcp.<module>``; the directory itself never joins the path.

    A text search, so snippets run in a child interpreter are covered too.
    """
    offenders = [
        f"{path.relative_to(REPO_ROOT)}:{lineno}"
        for path in _python_sources(REPO_ROOT / tree)
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if _GCO_MCP_ON_PATH.search(line)
    ]

    assert offenders == []


def test_the_path_pattern_matches_the_old_idiom() -> None:
    # Split so this file does not match its own search.
    insert = "sys.path." + "insert(0, "

    assert _GCO_MCP_ON_PATH.search(insert + 'str(ROOT / "gco_mcp"))')
    assert _GCO_MCP_ON_PATH.search("import sys; " + insert + "'gco_mcp'); import run_mcp")
    assert not _GCO_MCP_ON_PATH.search(insert + "str(REPO_ROOT))")


def test_importing_the_server_changes_neither_sys_path_nor_top_level_names() -> None:
    report = _run_probe(_IMPORT_PROBE, json.dumps(sorted(_OWN_NAMES)))

    assert report["path_unchanged"] is True
    assert report["bare"] == []
    assert report["shadowing"] == {}
    assert Path(str(report["package_file"])).resolve() == PACKAGE_DIR / "__init__.py"


def test_script_launch_puts_the_checkout_root_where_the_package_directory_was() -> None:
    """``python gco_mcp/run_mcp.py`` starts the server once; its stdin closes at once."""
    report = _run_probe(
        _SCRIPT_PROBE, json.dumps(sorted(_OWN_NAMES)), str(PACKAGE_DIR / "run_mcp.py")
    )

    assert Path(str(report["first_entry"])) == REPO_ROOT
    assert report["package_dir_on_path"] is False
    # ``import gco_mcp.run_mcp`` found the script's own module instead of
    # running the file a second time.
    assert report["entrypoint_name"] == "__main__"
    assert report["entrypoint_complete"] is True
    assert report["bare"] == []
    assert report["shadowing"] == {}
    assert report["exit_code"] in (None, 0)


class TestPutCheckoutRootFirst:
    """The script-launch bootstrap in ``run_mcp`` replaces or adds one entry."""

    def test_the_package_directory_entry_becomes_the_checkout_root(self) -> None:
        search_path = [str(PACKAGE_DIR), "/usr/lib/python3.14"]

        run_mcp._put_checkout_root_first(search_path, PACKAGE_DIR)

        assert search_path == [str(REPO_ROOT), "/usr/lib/python3.14"]

    def test_the_root_is_added_in_front_when_the_first_entry_is_something_else(self) -> None:
        search_path = ["/usr/lib/python3.14.zip", "/usr/lib/python3.14"]

        run_mcp._put_checkout_root_first(search_path, PACKAGE_DIR)

        assert search_path == [str(REPO_ROOT), "/usr/lib/python3.14.zip", "/usr/lib/python3.14"]

    def test_a_root_already_on_the_path_is_left_where_it_is(self) -> None:
        search_path = ["/usr/lib/python3.14.zip", str(REPO_ROOT)]

        run_mcp._put_checkout_root_first(search_path, PACKAGE_DIR)

        assert search_path == ["/usr/lib/python3.14.zip", str(REPO_ROOT)]

    def test_an_empty_path_gets_the_root(self) -> None:
        search_path: list[str] = []

        run_mcp._put_checkout_root_first(search_path, PACKAGE_DIR)

        assert search_path == [str(REPO_ROOT)]
