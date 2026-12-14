#!/usr/bin/env python3
"""Generate code flowcharts for GCO using pyflowchart + Playwright.

For each ``(source_file, function)`` target in :data:`TARGETS` whose chart is
stale:

1. Parse the function body with :mod:`pyflowchart` to produce a
   flowchart.js DSL string.
2. Emit an interactive HTML page (flowchart.js renders client-side) that
   records the digest of the drawn code in a ``<meta>`` tag.
3. Render the same diagram to a PNG using a headless Chromium via
   :mod:`playwright` and record the digest in a ``tEXt`` chunk (optional —
   when skipped or unavailable, any older PNG for that target is removed so
   the contract reports it missing rather than stale).
4. Record the digest in ``provenance.json``.

A chart is stale when the code it draws changed (see
:mod:`diagrams.code_diagrams._provenance`), when ``RENDERER_VERSION`` changed,
or when one of its artifacts is missing or records other code. Every run also
brings the marker block in each charted source, the checked-in copies of
charted shared Lambda sources, the README index and the README of each chart
directory up to date, writing only what differs, so a run with nothing to do
changes no file.

Outputs mirror the source tree under ``diagrams/code_diagrams/``:

    lambda/analytics-presigned-url/handler.py::lambda_handler
        -> diagrams/code_diagrams/lambda/analytics-presigned-url/handler.lambda_handler.{html,png}

Usage:
    python diagrams/code_diagrams/generate.py
    python diagrams/code_diagrams/generate.py --all
    python diagrams/code_diagrams/generate.py --target lambda/analytics-presigned-url/handler.py:lambda_handler
    python diagrams/code_diagrams/generate.py --skip-png
    python diagrams/code_diagrams/generate.py --skip-marker
    python diagrams/code_diagrams/generate.py --strip-markers
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path

# Add project root to path so direct script invocation works without a prior
# ``pip install -e .``. The project root is two parents up.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from diagrams.code_diagrams._provenance import (
    PROVENANCE_MANIFEST_NAME,
    RENDERER_VERSION,
    Manifest,
    ManifestError,
    chart_key,
    current_digests,
    load_manifest,
    manifest_path,
    read_html_digests,
    read_png_digest,
    write_manifest,
)
from diagrams.code_diagrams._renderer import (
    artifact_paths,
    prune_orphaned_artifacts,
    render_all,
    write_directory_readmes,
    write_readme,
)
from diagrams.code_diagrams._source_marker import (
    MARKER_SOURCE_ROOTS,
    SENTINEL,
    strip_all_markers,
    strip_markers_from,
    upsert_markers,
)
from diagrams.code_diagrams._targets import TARGETS, Target
from gco.lambda_shared_sources import LAMBDA_SHARED_SOURCE_TARGETS


@dataclass(frozen=True)
class CatalogueState:
    """How every chart in the catalogue compares with the working tree."""

    manifest: Manifest | None
    """The committed manifest, or ``None`` when it is missing or unreadable."""
    manifest_problem: str | None
    """Why every chart counts as stale: no usable manifest or another renderer."""
    digests: dict[str, str]
    """``{source::function: digest}`` of the code each chart draws now."""
    problems: dict[str, str]
    """Charts that cannot be drawn at all; regenerating does not fix these."""
    stale: dict[str, str]
    """``{source::function: reason}`` for each chart that must be re-rendered."""
    retired: list[str]
    """Manifest entries that no longer name a target."""


def assess_charts(*, project_root: Path, output_dir: Path, targets: list[Target]) -> CatalogueState:
    """Compare every chart's recorded digests with the code it draws now.

    The generator re-renders exactly the charts this reports stale, and the
    read-only contract reports the same charts, so the two cannot disagree.
    Only the standard library runs here: nothing is rendered and Git is never
    consulted.
    """
    digests, problems = current_digests(project_root, targets)
    manifest: Manifest | None = None
    manifest_problem: str | None = None
    try:
        manifest = load_manifest(project_root)
    except ManifestError as exc:
        manifest_problem = str(exc)
    else:
        if manifest.renderer_version != RENDERER_VERSION:
            manifest_problem = (
                f"{PROVENANCE_MANIFEST_NAME} records renderer version "
                f"{manifest.renderer_version} but the generator is version {RENDERER_VERSION}, "
                "so every chart must be re-rendered"
            )

    usable = manifest if manifest_problem is None else None
    stale: dict[str, str] = {}
    for target in targets:
        key = chart_key(target)
        if key not in digests:
            continue
        reason = (
            manifest_problem
            if usable is None
            else _stale_reason(target, digests[key], usable.charts.get(key), output_dir=output_dir)
        )
        if reason is not None:
            stale[key] = reason

    keys = {chart_key(target) for target in targets}
    retired = sorted(set(manifest.charts) - keys) if manifest is not None else []
    return CatalogueState(
        manifest=manifest,
        manifest_problem=manifest_problem,
        digests=digests,
        problems=problems,
        stale=stale,
        retired=retired,
    )


def _stale_reason(
    target: Target, digest: str, recorded: str | None, *, output_dir: Path
) -> str | None:
    """Why one chart must be re-rendered, or ``None`` when it is current."""
    if recorded is None:
        return f"it has no entry in {PROVENANCE_MANIFEST_NAME}"
    if recorded != digest:
        return "the code it draws changed"
    html_path, png_path = artifact_paths(target, output_dir=output_dir)
    if not html_path.is_file():
        return "its HTML is missing"
    html = html_path.read_text(encoding="utf-8")
    if read_html_digests(html) != [digest]:
        return "its HTML was rendered from other code"
    if f"<title>{target.page_title()}</title>" not in html:
        return "its HTML carries another title"
    if not png_path.is_file():
        return "its PNG is missing"
    if read_png_digest(png_path.read_bytes()) != digest:
        return "its PNG was rendered from other code"
    return None


def main() -> None:
    """CLI entry point."""
    parser = argparse.ArgumentParser(
        description="Generate GCO code flowcharts (HTML + PNG).",
    )
    parser.add_argument(
        "--target",
        action="append",
        default=None,
        metavar="PATH:FUNC",
        help=(
            "Only generate the named target(s), stale or not. Repeatable. "
            "Format: ``path/to/file.py:function_name``. "
            "Default: every stale target."
        ),
    )
    parser.add_argument(
        "--all",
        dest="force_all",
        action="store_true",
        help=(
            "Re-render every target instead of only the stale ones. Needed only "
            "to try a generator change before bumping RENDERER_VERSION."
        ),
    )
    parser.add_argument(
        "--skip-png",
        action="store_true",
        help=(
            "Skip Playwright PNG rendering, remove selected targets' stale "
            "PNGs, and still write HTML."
        ),
    )
    parser.add_argument(
        "--require-png",
        action="store_true",
        help="Fail a canonical run if any selected PNG could not be rendered.",
    )
    parser.add_argument(
        "--skip-marker",
        action="store_true",
        help="Don't insert ``# Flowchart:`` markers into source files.",
    )
    parser.add_argument(
        "--strip-markers",
        action="store_true",
        help=(
            "Remove every existing ``# <pyflowchart-code-diagram>`` "
            "block from the source tree and exit. Useful when "
            "refactoring the generator's placement rules or when "
            "tearing down the feature entirely. Does not regenerate "
            "flowcharts — combine with a normal run afterwards if "
            "you want fresh markers."
        ),
    )
    args = parser.parse_args()
    if args.require_png and args.skip_png:
        parser.error("--require-png cannot be combined with --skip-png")

    project_root = Path(__file__).resolve().parent.parent.parent
    output_dir = Path(__file__).resolve().parent

    if args.strip_markers:
        print("🧹 Stripping pyflowchart markers from source files")
        print("=" * 50)
        print(f"   Project root : {project_root}")
        modified = strip_all_markers(project_root)
        print("\n" + "=" * 50)
        print(f"✅ Stripped markers from {modified} file(s).")
        return

    selected = _filter_targets(TARGETS, args.target)
    full_catalog = args.target is None
    state = assess_charts(project_root=project_root, output_dir=output_dir, targets=TARGETS)
    broken = sorted(
        f"{key}: {state.problems[key]}"
        for key in (chart_key(target) for target in selected)
        if key in state.problems
    )
    if broken:
        sys.exit(
            "These charts cannot be drawn; fix the source or its entry in "
            f"diagrams/code_diagrams/_targets.py: {broken}"
        )
    if not full_catalog and state.manifest_problem is not None:
        sys.exit(
            f"{state.manifest_problem}. A --target run cannot record that; regenerate "
            "every stale chart instead with ``python diagrams/generate.py --code-only``."
        )

    # Incremental by default: re-render only the charts whose drawn code,
    # renderer version, or artifacts disagree with provenance.json. ``--all``
    # and an explicit ``--target`` both bypass the staleness filter.
    incremental = full_catalog and not args.force_all
    targets = (
        [target for target in selected if chart_key(target) in state.stale]
        if incremental
        else selected
    )

    print("🧭 GCO Code Flowchart Generator")
    print("=" * 50)
    print(f"   Project root : {project_root}")
    print(f"   Output dir   : {output_dir}")
    print(f"   Mode         : {'incremental' if incremental else 'full'}")
    print(f"   Targets      : {len(targets)} of {len(selected)} selected")
    if state.manifest_problem is not None:
        print(f"   Every chart is stale: {state.manifest_problem}")
    else:
        for target in targets:
            reason = state.stale.get(chart_key(target), "requested")
            print(f"     - {chart_key(target)} ({reason})")

    results = (
        render_all(
            targets=targets,
            project_root=project_root,
            output_dir=output_dir,
            render_png=not args.skip_png,
            digests=state.digests,
        )
        if targets
        else []
    )
    if args.require_png:
        missing_pngs = [
            result.target.source + ":" + result.target.function
            for result in results
            if result.png_path is None
        ]
        if missing_pngs:
            sys.exit(f"Canonical generation requires every PNG; missing: {missing_pngs}")

    if not args.skip_marker:
        # Markers are a pure function of the catalogue, so reconciling every
        # charted source writes only files whose block is missing or out of
        # date. Retired sources lose theirs; the shared Lambda copies stay in
        # the allowed set (see marker_allowed_sources) and are re-synced.
        prune_retired_markers(project_root, charted=marker_allowed_sources(TARGETS))
        upsert_markers(TARGETS, project_root=project_root, output_dir=output_dir)
        _sync_shared_lambda_copies(project_root)

    if full_catalog:
        prune_orphaned_artifacts(targets=TARGETS, output_dir=output_dir)

    # Entries for charts this run did not render are kept as recorded and
    # retired charts are dropped, so a partial run stays a partial diff.
    previous = state.manifest.charts if state.manifest is not None else {}
    keys = {chart_key(target) for target in TARGETS}
    charts = {key: digest for key, digest in previous.items() if key in keys}
    charts.update({chart_key(result.target): result.digest for result in results})
    if write_manifest(project_root, Manifest(renderer_version=RENDERER_VERSION, charts=charts)):
        print(f"📝 Wrote {manifest_path(project_root)}")
    write_readme(TARGETS, output_dir=output_dir)
    write_directory_readmes(TARGETS, output_dir=output_dir)

    print("\n" + "=" * 50)
    if targets:
        print("✅ Code flowchart generation complete!")
    else:
        print("✅ Every chart is already current; nothing to re-render.")
    print(f"   Output directory: {output_dir.absolute()}")


def marker_allowed_sources(targets: list[Target]) -> set[str]:
    """Return every source permitted to carry a generated marker block.

    That is the charted sources plus the checked-in copies of charted shared
    Lambda sources — the copies are byte-identical to their canonical source
    (a separate contract), so they carry its marker too. Omitting them makes
    marker pruning strip the copies and desynchronise them, so this
    computation is shared by the generator and the contract checker rather
    than duplicated in both.
    """
    allowed = {target.source for target in targets}
    for canonical, copies in LAMBDA_SHARED_SOURCE_TARGETS.items():
        if canonical in allowed:
            allowed.update(copies)
    return allowed


def prune_retired_markers(project_root: Path, *, charted: set[str]) -> int:
    """Strip markers from files that are no longer charted targets.

    Walks only :data:`MARKER_SOURCE_ROOTS`, as ``strip_all_markers`` and the
    repository contract do. Walking the whole project and filtering afterwards
    crossed ``.venv``, ``node_modules`` and every ``.worktrees`` checkout:
    about forty times the files, and half a minute on a developer machine.
    """
    candidates: list[Path] = []
    for root in MARKER_SOURCE_ROOTS:
        root_path = project_root / root
        candidates.extend([root_path] if root_path.is_file() else root_path.rglob("*.py"))
    modified = 0
    for source_path in sorted(candidates):
        if not source_path.is_file():
            continue
        relative = source_path.relative_to(project_root).as_posix()
        if relative in charted or "-build" in relative:
            continue
        original = source_path.read_text(encoding="utf-8")
        if SENTINEL not in original:
            continue
        stripped = strip_markers_from(original)
        if stripped != original:
            source_path.write_text(stripped, encoding="utf-8")
            print(f"   🧹 stripped retired marker from {relative}")
            modified += 1
    return modified


def _sync_shared_lambda_copies(project_root: Path) -> None:
    """Propagate refreshed canonical shared Lambda sources to their copies.

    ``upsert_markers`` rewrites the pyflowchart header inside canonical
    shared sources (``lambda/tls-shared/backend_tls.py``,
    ``lambda/proxy-shared/proxy_utils.py``) when their set of charts changes,
    but the checked-in per-function copies are not diagram targets, so the
    copies would be left one header behind. That drift is exactly what
    ``tests/test_lambda_shared_sources.py`` rejects and what made every
    deploy rewrite tracked files mid-run (``StackManager._sync_lambda_sources``
    re-syncs at deploy time). Reuse the deploy path's own map so the two
    sync points can never disagree about what a copy is.
    """
    synced = 0
    for source_rel, target_rels in LAMBDA_SHARED_SOURCE_TARGETS.items():
        source = project_root / source_rel
        if not source.is_file():
            continue
        source_bytes = source.read_bytes()
        for target_rel in target_rels:
            target = project_root / target_rel
            if not target.parent.is_dir():
                continue
            if target.is_file() and target.read_bytes() == source_bytes:
                continue
            target.write_bytes(source_bytes)
            synced += 1
            print(f"   Synced shared copy: {target_rel} <- {source_rel}")
    if synced:
        print(f"🔁 Refreshed {synced} shared Lambda cop{'y' if synced == 1 else 'ies'}.")


def _filter_targets(
    all_targets: list[Target],
    requested: list[str] | None,
) -> list[Target]:
    """Filter :data:`TARGETS` by optional ``PATH:FUNC`` arguments."""
    if not requested:
        return list(all_targets)
    wanted = set(requested)
    filtered = [t for t in all_targets if f"{t.source}:{t.function}" in wanted]
    missing = wanted - {f"{t.source}:{t.function}" for t in filtered}
    if missing:
        sys.exit(f"Unknown target(s): {sorted(missing)}")
    return filtered


if __name__ == "__main__":
    main()
