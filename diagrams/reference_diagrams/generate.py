#!/usr/bin/env python3
"""Draw the reference architecture figures the README and the wiki embed.

Three figures tell the platform's story at three levels: the multi-Region
architecture, one Region, and the security controls on a request. Each is an
SVG under ``images/`` that this catalogue writes; none has any other source,
so a figure is changed here and never by editing the SVG.

* ``_multi_region.py``, ``_regional.py`` and ``_security.py`` each hold one
  figure: what it says and where each box goes.
* ``_inventory.py`` reads the NodePools and the ``gco-system`` platform
  services out of the Kubernetes manifests, so the regional figure lists the
  ones the regional stack applies.
* ``_svg.py`` draws, with the elements the SVG content policy
  (``.github/scripts/validate_svg_assets.py``) allows.

Every figure is a deterministic function of the repository, rendered with the
standard library alone, so freshness is checked by rendering in memory and
comparing bytes (``--check``, and ``python diagrams/generate.py --check``).
Adding a NodePool manifest without regenerating therefore fails the check.

Usage::

    python diagrams/reference_diagrams/generate.py           # write the figures that changed
    python diagrams/reference_diagrams/generate.py --check   # exit 1 if a committed figure is stale
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

#: The checkout this generator draws; tests point the functions at a temporary
#: root instead, which is why every entry point takes one.
REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from diagrams.reference_diagrams import _multi_region, _regional, _security  # noqa: E402
from diagrams.reference_diagrams._inventory import InventoryError, read_inventory  # noqa: E402
from diagrams.reference_diagrams._svg import LayoutError  # noqa: E402

#: Where the figures are written: the directory the README and the wiki embed images from.
OUTPUT_DIR = Path("images")

#: The regeneration command every figure and every stale-figure report names.
REGENERATION_COMMAND = "python diagrams/generate.py --reference-only"


class FigureError(ValueError):
    """The repository cannot be drawn: its manifests or a label do not fit a figure."""


def expected_outputs(project_root: Path) -> dict[Path, str]:
    """``{path: content}`` for every figure this catalogue owns, rendered in memory."""
    output_dir = project_root / OUTPUT_DIR
    try:
        return {
            output_dir / _multi_region.FILE: _multi_region.render(),
            output_dir / _regional.FILE: _regional.render(read_inventory(project_root)),
            output_dir / _security.FILE: _security.render(),
        }
    except (InventoryError, LayoutError, OSError) as exc:
        raise FigureError(str(exc)) from exc


def reference_contract_issues(project_root: Path) -> list[str]:
    """Stale and missing figures, by repository path; empty when current.

    A checkout that cannot be drawn at all is reported as one issue rather than
    raised, so the aggregate ``--check`` prints an actionable line per
    catalogue instead of a traceback.
    """
    try:
        expected = expected_outputs(project_root)
    except FigureError as exc:
        return [f"reference figures cannot be drawn: {exc}"]
    issues: list[str] = []
    for path, content in sorted(expected.items()):
        relative = path.relative_to(project_root).as_posix()
        if not path.is_file():
            issues.append(f"missing reference figure: {relative}")
        elif path.read_text(encoding="utf-8") != content:
            issues.append(f"stale reference figure: {relative}")
    if issues:
        issues.append(f"regenerate with `{REGENERATION_COMMAND}`")
    return issues


def write_outputs(project_root: Path) -> list[str]:
    """Write every figure; return the repository paths that changed."""
    changed: list[str] = []
    for path, content in sorted(expected_outputs(project_root).items()):
        current = path.read_text(encoding="utf-8") if path.is_file() else None
        if current != content:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
            changed.append(path.relative_to(project_root).as_posix())
    return changed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--check",
        action="store_true",
        help="Do not write; exit non-zero if any committed figure is stale.",
    )
    args = parser.parse_args(argv)
    if args.check:
        issues = reference_contract_issues(REPO_ROOT)
        for issue in issues:
            print(f"ERROR: {issue}", file=sys.stderr)
        if issues:
            return 1
        print("Reference figures are current")
        return 0
    try:
        changed = write_outputs(REPO_ROOT)
    except FigureError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    for path in changed:
        print(f"{path}: written")
    if not changed:
        print("Reference figures unchanged")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
