"""The wheel's package discovery and package data stay in the layout setuptools supports.

``pyproject.toml`` turns namespace discovery on so a data-only directory
(``cli/dashboard/assets/``) is a package of its own and its files ride in
``package-data`` under that package's name, the layout setuptools recommends
for a data subdirectory. Naming such a file under its parent package instead
(``"cli.dashboard" = ["assets/*.json"]``) made every build warn that
``cli.dashboard.assets`` was absent from the packages configuration, a layout
setuptools deprecates. These tests hold both halves in place: every directory
holding a ``.py`` file is a regular package with an ``__init__.py`` (so none
ships as an implicit namespace package), and no ``package-data`` pattern
reaches into a subdirectory Python could import as a package.

The last test holds ``.dockerignore`` to the same package list. Dockerfile.cli
runs ``pip install -e .`` on the root build context, and the editable finder
setuptools installs maps only the packages present at build time; a package the
context leaves out is not importable in the container even though the
bind-mounted checkout has it. From v9.5.0 (when the CLI began importing
``gco_mcp.mission`` as a package) to v9.6.1, ``gco_mcp/`` was missing from the
allowlist, so ``gco mission`` and ``gco swarm`` in the CLI container failed
with ``No module named 'gco_mcp'``.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

from setuptools.discovery import PEP420PackageFinder

REPO_ROOT = Path(__file__).resolve().parent.parent
PYPROJECT = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
SETUPTOOLS = PYPROJECT["tool"]["setuptools"]
FIND = SETUPTOOLS["packages"]["find"]
PACKAGE_ROOTS = ("cli", "gco", "gco_mcp")


def _discovered_packages() -> set[str]:
    """The packages setuptools finds with the project's find configuration."""
    return set(
        PEP420PackageFinder.find(
            where=str(REPO_ROOT), include=FIND["include"], exclude=FIND.get("exclude", ())
        )
    )


def test_namespace_discovery_is_on() -> None:
    assert FIND["namespaces"] is True


def test_every_code_directory_is_a_regular_package() -> None:
    missing = sorted(
        str(directory.relative_to(REPO_ROOT))
        for root in PACKAGE_ROOTS
        for directory in {path.parent for path in (REPO_ROOT / root).rglob("*.py")}
        if "__pycache__" not in directory.parts and not (directory / "__init__.py").is_file()
    )
    assert missing == [], f"add an __init__.py to {missing}"


def test_the_only_namespace_packages_are_package_data_directories() -> None:
    packages = _discovered_packages()
    regular = {
        ".".join(init.parent.relative_to(REPO_ROOT).parts)
        for root in PACKAGE_ROOTS
        for init in (REPO_ROOT / root).rglob("__init__.py")
        if "__pycache__" not in init.parts
    }
    assert "cli.dashboard.assets" in packages
    assert set(SETUPTOOLS["package-data"]) <= packages
    assert packages == regular | set(SETUPTOOLS["package-data"])


def test_no_package_data_pattern_reaches_into_an_importable_subdirectory() -> None:
    # setuptools' build_py (_IncludePackageDataAbuse.importable_subpackage)
    # warns when a package's data file sits under a subdirectory whose name is
    # an identifier; such a directory has to be a package of its own.
    reaching = sorted(
        f"{package}: {pattern}"
        for package, patterns in SETUPTOOLS["package-data"].items()
        for pattern in patterns
        if Path(pattern).parent.parts and Path(pattern).parent.parts[0].isidentifier()
    )
    assert reaching == []


def test_the_dashboard_assets_are_covered_by_package_data() -> None:
    """Every file in the data directory ships, except the README that documents it."""
    assets = REPO_ROOT / "cli" / "dashboard" / "assets"
    patterns = SETUPTOOLS["package-data"]["cli.dashboard.assets"]
    shipped = {path.name for pattern in patterns for path in assets.glob(pattern)}
    data = {path.name for path in assets.iterdir() if path.is_file()} - {"README.md"}
    assert shipped == data
    assert "README.md" not in shipped
    assert ".streamlit/config.toml" in SETUPTOOLS["package-data"]["cli.dashboard"]


def test_the_dev_image_build_context_holds_every_top_level_package() -> None:
    """``.dockerignore`` allowlists each package ``packages.find`` includes, bytecode excluded.

    Dockerfile.cli's ``pip install -e .`` maps only the packages in its build
    context, so a package the root ``.dockerignore`` drops is not importable
    in the CLI container at all. The re-excluded bytecode patterns keep a
    working checkout's ``__pycache__`` out of the context the way they do for
    the other packages, so the CDK image assets that share the root context
    hash the same files from a clean clone and a used checkout.
    """
    top_level = sorted({name.split(".")[0] for name in FIND["include"] if not name.endswith("*")})
    assert top_level == sorted(PACKAGE_ROOTS), top_level
    lines = [
        line.strip()
        for line in (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    ]
    assert lines[0] == "*", "the root .dockerignore must start by excluding everything"
    for package in top_level:
        assert f"!{package}/" in lines, f".dockerignore does not allowlist {package}/"
        for pattern in (f"{package}/**/__pycache__/", f"{package}/**/*.pyc", f"{package}/**/*.pyo"):
            assert pattern in lines, f".dockerignore does not re-exclude {pattern}"
