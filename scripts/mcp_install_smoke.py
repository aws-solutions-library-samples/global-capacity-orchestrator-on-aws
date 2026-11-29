"""Smoke-test that an installed GCO exposes a working, self-contained gco-mcp.

Run with the target environment interpreter:

    <venv>/bin/python scripts/mcp_install_smoke.py

Asserts the package imports from site-packages (not a working-tree checkout)
as a regular package, importing it neither puts gco_mcp/ on sys.path nor loads
any of its modules under a bare name, the PyPI mcp SDK is not shadowed by
gco_mcp, main() is callable, and the server resolves its OWN bundled gco CLI
rather than an unrelated one earlier on PATH.
"""

import os
import sys
from pathlib import Path

import mcp

import gco_mcp
import gco_mcp.cli_runner as cli_runner
import gco_mcp.run_mcp as run_mcp

bindir = str(Path(sys.executable).parent)
# None when gco_mcp was installed as a namespace package (no __init__.py). Read
# it with getattr: type checkers take a module's __file__ to be a str.
pkg: str | None = getattr(gco_mcp, "__file__", None)
pkg_dir = os.path.realpath(os.path.dirname(pkg)) if pkg else ""
mcp_file = mcp.__file__ or ""
gco_exe = cli_runner._gco_executable()
# A module loaded from gco_mcp/ under a name outside the package is a second
# copy of it (the generic names, ``server`` or ``tools``, also shadow others).
bare_modules = []
for name, module in list(sys.modules.items()):
    source = getattr(module, "__file__", None)
    if not pkg_dir or not source or name in ("__main__", "__mp_main__"):
        continue
    if name == "gco_mcp" or name.startswith("gco_mcp."):
        continue
    if os.path.realpath(source).startswith(pkg_dir + os.sep):
        bare_modules.append(name)
bare_modules.sort()

problems = []
if pkg is None:
    problems.append("gco_mcp has no __init__.py: it was installed as a namespace package")
elif "site-packages" not in pkg:
    problems.append("gco_mcp not imported from site-packages: " + pkg)
if pkg_dir and pkg_dir in {os.path.realpath(entry or ".") for entry in sys.path}:
    problems.append("importing gco_mcp put its own directory on sys.path: " + pkg_dir)
if bare_modules:
    problems.append("gco_mcp modules loaded under bare names: " + ", ".join(bare_modules))
if not callable(getattr(run_mcp, "main", None)):
    problems.append("gco_mcp.run_mcp.main is not callable")
if "site-packages/mcp/" not in mcp_file:
    problems.append("mcp SDK shadowed by gco_mcp: " + mcp_file)
if not gco_exe.startswith(bindir):
    problems.append("server resolved a non-bundled gco: " + gco_exe)

if problems:
    print("MCP install smoke test FAILED:")
    for p in problems:
        print("- " + p)
    sys.exit(1)

print("MCP install smoke test OK")
print("gco_mcp: " + str(pkg))
print("mcp SDK: " + str(mcp.__file__))
print("bundled gco: " + gco_exe)
