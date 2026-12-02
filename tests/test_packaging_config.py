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
    assets = REPO_ROOT / "cli" / "dashboard" / "assets"
    patterns = SETUPTOOLS["package-data"]["cli.dashboard.assets"]
    shipped = {path.name for pattern in patterns for path in assets.glob(pattern)}
    assert shipped == {path.name for path in assets.iterdir() if path.is_file()}
    assert ".streamlit/config.toml" in SETUPTOOLS["package-data"]["cli.dashboard"]
