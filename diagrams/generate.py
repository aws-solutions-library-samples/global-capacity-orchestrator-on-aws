#!/usr/bin/env python3
"""Regenerate or structurally verify every committed diagram catalogue."""

from __future__ import annotations

import argparse
import itertools
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from diagrams.api_specs.generate import api_contract_issues  # noqa: E402
from diagrams.code_diagrams._provenance import REGENERATION_COMMAND  # noqa: E402
from diagrams.code_diagrams._readme import (  # noqa: E402
    orphaned_directory_readmes,
    render_directory_readmes,
    render_readme,
)
from diagrams.code_diagrams._renderer import artifact_paths  # noqa: E402
from diagrams.code_diagrams._source_marker import (  # noqa: E402
    MARKER_SOURCE_ROOTS,
    SENTINEL,
    existing_marker_block,
    marker_block_lines,
)
from diagrams.code_diagrams._targets import TARGETS, Target  # noqa: E402
from diagrams.code_diagrams.generate import (  # noqa: E402
    assess_charts,
    marker_allowed_sources,
)
from diagrams.infra_diagrams._catalog import INFRA_DIAGRAM_NAMES  # noqa: E402
from diagrams.reference_diagrams.generate import reference_contract_issues  # noqa: E402
from gco.lambda_shared_sources import LAMBDA_SHARED_SOURCE_TARGETS  # noqa: E402


def _shared_source_copy_issues(project_root: Path, target_sources: set[str]) -> list[str]:
    """Require every checked-in shared Lambda copy to equal its target source."""
    issues: list[str] = []
    for source, copies in LAMBDA_SHARED_SOURCE_TARGETS.items():
        if source not in target_sources:
            continue
        canonical_path = project_root / source
        if not canonical_path.is_file():
            issues.append(f"missing canonical shared source: {source}")
            continue
        canonical = canonical_path.read_bytes()
        for copy in copies:
            copy_path = project_root / copy
            if not copy_path.is_file():
                issues.append(f"missing shared source copy: {copy}")
            elif copy_path.read_bytes() != canonical:
                issues.append(f"shared source copy drifted: {copy} != {source}")
    return issues


def _marker_issues(source: str, expected: list[str], source_name: str) -> list[str]:
    """Compare a source's one marker block with the block its targets call for."""
    if SENTINEL not in source:
        return [f"source marker missing: {source_name}"]
    actual = existing_marker_block(source) if source.count(SENTINEL) == 2 else None
    if actual is None:
        return [
            f"source marker delimiters invalid: {source_name} "
            "(expected one BEGIN line, then one END line, and no other mention)"
        ]
    if actual == expected:
        return []
    wanted, found = next(
        pair
        for pair in itertools.zip_longest(expected, actual, fillvalue="<end of block>")
        if pair[0] != pair[1]
    )
    return [f"source marker out of date: {source_name}: expected {wanted!r}, found {found!r}"]


def _code_artifact_contract(project_root: Path) -> list[str]:
    """Every chart current, every artifact, marker, README and index entry exactly as generated.

    Freshness compares the digest of the code each chart draws with the digest
    recorded in ``provenance.json`` and embedded in the chart's HTML and PNG
    (see ``diagrams/code_diagrams/_provenance.py``). Nothing is rendered and Git
    is never consulted, so the result is the same in every clone, shallow or
    squash-merged, and needs only the standard library.
    """
    output_dir = project_root / "diagrams" / "code_diagrams"
    issues: list[str] = []
    regenerate = False

    state = assess_charts(project_root=project_root, output_dir=output_dir, targets=TARGETS)
    issues.extend(
        f"chart cannot be drawn: {key}: {problem}"
        for key, problem in sorted(state.problems.items())
    )
    if state.manifest_problem is not None:
        issues.append(state.manifest_problem)
        regenerate = True
    else:
        issues.extend(
            f"stale code flowchart: {key} ({reason})" for key, reason in sorted(state.stale.items())
        )
        issues.extend(
            f"provenance.json records a chart that is no longer in _targets.py: {key}"
            for key in state.retired
        )
        regenerate = bool(state.stale or state.retired)

    expected: set[Path] = set()
    for target in TARGETS:
        expected.update(artifact_paths(target, output_dir=output_dir))
    orphans = sorted(
        path
        for path in output_dir.rglob("*")
        if path.suffix in {".html", ".png"} and path.is_file() and path not in expected
    )
    issues.extend(f"orphan code artifact: {path.relative_to(project_root)}" for path in orphans)

    readme = output_dir / "README.md"
    expected_index = render_readme(TARGETS, output_dir=output_dir)
    index_current = readme.is_file() and readme.read_text(encoding="utf-8") == expected_index
    if not index_current:
        issues.append("stale code flowchart index: diagrams/code_diagrams/README.md")
    stale_readmes = [
        path
        for path, text in render_directory_readmes(TARGETS, output_dir=output_dir).items()
        if not path.is_file() or path.read_text(encoding="utf-8") != text
    ]
    issues.extend(
        f"stale code flowchart directory README: {path.relative_to(project_root).as_posix()}"
        for path in stale_readmes
    )
    orphan_readmes = orphaned_directory_readmes(TARGETS, output_dir=output_dir)
    issues.extend(
        f"orphan code flowchart directory README: {path.relative_to(project_root).as_posix()}"
        for path in orphan_readmes
    )

    by_source: dict[str, list[Target]] = defaultdict(list)
    for target in TARGETS:
        by_source[target.source].append(target)
    marker_issues: list[str] = []
    for source, source_targets in by_source.items():
        source_path = project_root / source
        if not source_path.is_file():
            continue  # reported above as a chart that cannot be drawn
        marker_issues.extend(
            _marker_issues(
                source_path.read_text(encoding="utf-8"),
                marker_block_lines(
                    source_targets, project_root=project_root, output_dir=output_dir
                ),
                source,
            )
        )
    marker_issues.extend(_shared_source_copy_issues(project_root, set(by_source)))
    # Shared with the generator's marker pruning so the two can never disagree
    # about which files may legitimately carry a marker.
    allowed_marker_sources = marker_allowed_sources(TARGETS)
    for marker_root in (project_root / root for root in MARKER_SOURCE_ROOTS):
        paths = [marker_root] if marker_root.is_file() else marker_root.rglob("*.py")
        for path in paths:
            # Relative, so a checkout that itself sits under a "-build"
            # directory (a CI workspace, a worktree) is not skipped whole.
            relative = path.relative_to(project_root).as_posix()
            if not path.is_file() or "-build" in relative:
                continue
            if SENTINEL not in path.read_text(encoding="utf-8"):
                continue
            if relative not in allowed_marker_sources:
                marker_issues.append(f"retired source marker: {relative}")
    issues.extend(marker_issues)

    readmes_current = index_current and not stale_readmes and not orphan_readmes
    if regenerate or orphans or not readmes_current or marker_issues:
        issues.append(f"regenerate with `{REGENERATION_COMMAND}`")
    return issues


def _infra_artifact_contract(project_root: Path) -> list[str]:
    output_dir = project_root / "diagrams" / "infra_diagrams"
    expected = {output_dir / f"{name}.png" for name in INFRA_DIAGRAM_NAMES}
    actual = set(output_dir.glob("*.png"))
    issues = [
        *(f"missing infrastructure artifact: {path.name}" for path in sorted(expected - actual)),
        *(f"orphan infrastructure artifact: {path.name}" for path in sorted(actual - expected)),
    ]
    issues.extend(
        f"transient Graphviz sidecar: {path.name}" for path in sorted(output_dir.glob("*.dot"))
    )
    return issues


def check_diagram_contract(
    project_root: Path = ROOT,
    *,
    code: bool = True,
    infra: bool = True,
    api: bool = True,
    reference: bool = True,
) -> list[str]:
    """Return structural catalogue violations without modifying the checkout.

    The code flowcharts are checked against the digest of the code each chart
    draws. The API spec sheets and the reference figures are deterministic
    renderings, of the committed OpenAPI documents and of the Kubernetes
    manifests, compared byte for byte
    (``diagrams.api_specs.generate.api_contract_issues``,
    ``diagrams.reference_diagrams.generate.reference_contract_issues``). None
    of the three involves a timestamp or a commit.
    """
    issues: list[str] = []
    if code:
        issues.extend(_code_artifact_contract(project_root))
    if infra:
        issues.extend(_infra_artifact_contract(project_root))
    if api:
        issues.extend(api_contract_issues(project_root))
    if reference:
        issues.extend(reference_contract_issues(project_root))
    return issues


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--code-only", action="store_true")
    selection.add_argument("--infra-only", action="store_true")
    selection.add_argument("--api-only", action="store_true")
    selection.add_argument("--reference-only", action="store_true")
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify freshness and artifact/index/marker structure without rendering",
    )
    args = parser.parse_args()
    only = [
        args.code_only,
        args.infra_only,
        args.api_only,
        args.reference_only,
    ]
    # Every catalogue unless one was singled out.
    code, infra, api, reference = (selected or not any(only) for selected in only)

    if args.check:
        issues = check_diagram_contract(code=code, infra=infra, api=api, reference=reference)
        if issues:
            for issue in issues:
                print(f"ERROR: {issue}", file=sys.stderr)
            raise SystemExit(1)
        print("Diagram artifact contract is current")
        return

    if code:
        subprocess.run(
            [sys.executable, "diagrams/code_diagrams/generate.py", "--require-png"],
            cwd=ROOT,
            check=True,
        )
    if infra:
        subprocess.run(
            [sys.executable, "diagrams/infra_diagrams/generate.py", "--stack", "all"],
            cwd=ROOT,
            check=True,
        )
    if api:
        subprocess.run(
            [sys.executable, "diagrams/api_specs/generate.py"],
            cwd=ROOT,
            check=True,
        )
    if reference:
        subprocess.run(
            [sys.executable, "diagrams/reference_diagrams/generate.py"],
            cwd=ROOT,
            check=True,
        )

    issues = check_diagram_contract(code=code, infra=infra, api=api, reference=reference)
    if issues:
        raise RuntimeError(
            "diagram generation completed with structural drift: " + "; ".join(issues)
        )


if __name__ == "__main__":
    main()
