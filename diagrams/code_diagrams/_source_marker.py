"""Idempotently insert ``# Flowchart:`` markers into source files.

The marker sits right under the module docstring and imports, and tells a
reader which functions of the file are charted and where the charts are. It is
a pure function of the file's targets, so it changes only when the set of
charts changes. Re-running the generator is safe: an existing marker block
(identified by a sentinel) is replaced in place rather than duplicated.
"""

from __future__ import annotations

import ast
import re
import subprocess
import sys
import warnings
from collections import defaultdict
from pathlib import Path

from diagrams.code_diagrams._provenance import REGENERATION_COMMAND
from diagrams.code_diagrams._renderer import artifact_paths
from diagrams.code_diagrams._targets import Target

SENTINEL = "pyflowchart-code-diagram"
MARKER_BEGIN = f"# <{SENTINEL}> BEGIN - auto-inserted, do not edit"
MARKER_END = f"# <{SENTINEL}> END"
_BLOCK_RE = re.compile(
    rf"(?s)# <{re.escape(SENTINEL)}> BEGIN.*?# <{re.escape(SENTINEL)}> END\n?",
)

#: Project paths whose Python sources may be charted, and so may carry a
#: generated marker block. Marker stripping, the generator's retired-marker
#: pruning, and the repository contract all walk exactly these, so the three
#: can never disagree about where a marker may live. A source charted outside
#: them could never have its marker retired or checked.
MARKER_SOURCE_ROOTS: tuple[str, ...] = ("app.py", "cli", "gco", "gco_mcp", "lambda", "scripts")


def is_marker_source(relative: str) -> bool:
    """Return whether the POSIX project path ``relative`` lies under a marker root."""
    return any(relative == root or relative.startswith(f"{root}/") for root in MARKER_SOURCE_ROOTS)


def marker_block_lines(targets: list[Target], *, project_root: Path, output_dir: Path) -> list[str]:
    """Return the marker block for one source's ``targets``, BEGIN to END.

    ``targets`` are that source's charts in catalogue order. The block names
    each charted function with its HTML and PNG and the command that refreshes
    them; it carries no timestamp or commit, so it is the same in every
    checkout until a chart is added, renamed or retired.
    """
    lines = [MARKER_BEGIN, "# Flowchart(s) generated from this file:"]
    for target in targets:
        html_path, png_path = artifact_paths(target, output_dir=output_dir)
        lines.append(
            f"#   * ``{target.function}`` -> ``{html_path.relative_to(project_root).as_posix()}``"
        )
        lines.append(f"#     (PNG: ``{png_path.relative_to(project_root).as_posix()}``)")
    lines.append(f"# After changing one of these functions, run ``{REGENERATION_COMMAND}``.")
    lines.append(MARKER_END)
    return lines


def upsert_markers(
    targets: list[Target],
    *,
    project_root: Path,
    output_dir: Path,
) -> list[Path]:
    """Add or refresh the marker block in every charted source file.

    Multiple targets from the same source file collapse into a single
    comment block that lists every flowchart produced for that file.
    After writing a marker, each touched file is normalised with
    ``ruff format`` so the resulting layout is formatter-stable —
    otherwise the marker's leading/trailing blank lines can compose
    with the source file's existing PEP 8 spacing into three-blank-line
    runs that break ``ruff format --check``. Returns the files rewritten.
    """
    by_source: dict[str, list[Target]] = defaultdict(list)
    for target in targets:
        by_source[target.source].append(target)

    touched: list[Path] = []
    for source, source_targets in by_source.items():
        source_path = project_root / source
        if _update_file(
            source_path=source_path,
            block_lines=marker_block_lines(
                source_targets, project_root=project_root, output_dir=output_dir
            ),
            project_root=project_root,
        ):
            touched.append(source_path)

    if touched:
        _ruff_format(touched, project_root=project_root)
    return touched


def _ruff_format(paths: list[Path], *, project_root: Path) -> None:
    """Run ``ruff format`` on ``paths`` so the marker insertion is formatter-stable.

    Uses ``python -m ruff`` from the current interpreter so the check
    works whether ``ruff`` is on PATH or only importable. Silently
    no-ops if ``ruff`` isn't importable at all — the generator still
    works, the contributor just has to run ``ruff format`` themselves later.
    """
    try:
        import ruff  # noqa: F401
    except ImportError:
        warnings.warn(
            "ruff is not installed — skipping post-marker normalisation. "
            "Install with ``pip install -e '.[diagrams]'``; the marker block "
            "may still land in a shape ruff later reformats.",
            stacklevel=2,
        )
        return

    rels = [str(p.relative_to(project_root)) for p in paths]
    # Invoke ruff directly so we inherit its exit code + stdout.
    subprocess.run(  # args are fully-known paths we just generated
        [sys.executable, "-m", "ruff", "format", "--quiet", *rels],
        cwd=str(project_root),
        check=True,
    )


def _update_file(
    *,
    source_path: Path,
    block_lines: list[str],
    project_root: Path,
) -> bool:
    """Insert or replace the marker block in ``source_path``.

    Returns ``True`` iff the file was rewritten, which happens only when its
    block is missing or differs from ``block_lines``. Such a block is stripped
    and re-inserted at the current ``_insertion_point`` offset rather than
    replaced in place, so a block an older generator put elsewhere (for
    example after ``from __future__ import ...`` instead of after all imports)
    moves to where the placement rules now put it. A current block stays where
    it is; to apply a new placement rule everywhere, run ``--strip-markers``
    and then the generator.

    We don't try to normalise whitespace here — :func:`upsert_markers`
    runs ``ruff format`` on every touched file after all insertions
    complete, which handles the PEP 8 blank-line spacing consistently.
    """
    original = source_path.read_text(encoding="utf-8")
    if existing_marker_block(original) == block_lines:
        # Already current. Re-inserting would only re-run ruff format to undo
        # the extra blank line the insertion leaves before a class or def.
        return False
    stripped = strip_markers_from(original)
    insertion_point = _insertion_point(stripped)
    updated = stripped[:insertion_point] + _format_block(block_lines) + stripped[insertion_point:]
    source_path.write_text(updated, encoding="utf-8")
    print(f"   🖋  marker inserted/refreshed in {source_path.relative_to(project_root)}")
    return True


def existing_marker_block(source: str) -> list[str] | None:
    """Return the lines of ``source``'s one marker block, BEGIN to END.

    ``None`` when there is no block, more than one, or the delimiters are out
    of order.
    """
    begin = f"# <{SENTINEL}> BEGIN"
    lines = source.splitlines()
    begins = [index for index, line in enumerate(lines) if begin in line]
    ends = [index for index, line in enumerate(lines) if MARKER_END in line]
    if len(begins) != 1 or len(ends) != 1 or ends[0] < begins[0]:
        return None
    return lines[begins[0] : ends[0] + 1]


def strip_markers_from(source: str) -> str:
    """Return ``source`` with any existing marker block removed.

    Kept as a public helper so the CLI ``--strip-markers`` flag can
    reuse the exact same regex. If no marker block is present the
    source is returned unchanged. When a marker block is removed we
    collapse the resulting *four*-or-more consecutive newlines down
    to a single three-newline run (i.e. two blank lines) — that
    preserves the PEP 8 ``two-blank-lines-between-top-level-defs``
    requirement ruff format enforces, which would otherwise be broken
    when the marker block lived between two top-level defs and removing
    it fused their trailing and leading blank-line padding into a
    four-newline run. Files with legitimate triple-blank-line runs
    unrelated to a marker are left unchanged.
    """
    if SENTINEL not in source:
        return source
    without_block = _BLOCK_RE.sub("", source)
    return re.sub(r"\n{4,}", "\n\n\n", without_block)


def strip_all_markers(project_root: Path) -> int:
    """Remove every marker block under ``project_root``.

    Walks :data:`MARKER_SOURCE_ROOTS` — ``app.py``, ``cli/``, ``gco/``,
    ``gco_mcp/``, ``lambda/``, and ``scripts/`` (excluding the
    kubectl-applier-simple-build and helm-installer-build packaged bundles) —
    and rewrites any file that actually contains a marker. Files without the
    sentinel are left untouched (even if they have triple-blank-line runs
    unrelated to this feature). Returns the number of files modified.
    """
    modified = 0
    search_roots: list[Path] = []
    for root in MARKER_SOURCE_ROOTS:
        root_path = project_root / root
        search_roots.extend([root_path] if root_path.is_file() else root_path.rglob("*.py"))
    skip_fragments = ("kubectl-applier-simple-build", "helm-installer-build")
    for source_path in search_roots:
        if not source_path.is_file():
            continue
        # Relative, so a checkout whose own path contains a fragment is still
        # walked.
        relative = source_path.relative_to(project_root).as_posix()
        if any(frag in relative for frag in skip_fragments):
            continue
        original = source_path.read_text(encoding="utf-8")
        if SENTINEL not in original:
            continue
        stripped = strip_markers_from(original)
        if stripped != original:
            source_path.write_text(stripped, encoding="utf-8")
            print(f"   🧹 stripped marker from {source_path.relative_to(project_root)}")
            modified += 1
    return modified


def _format_block(block_lines: list[str]) -> str:
    """Return the block as inserted: framed by a blank line on each side.

    The block is preceded *and* followed by a blank line so it cleanly
    separates from the surrounding statements — otherwise ruff's
    ``I001`` rule treats the comment as part of the import block above,
    and PEP 8 enforcement complains about the single blank line between
    the marker and a class/def below. Two blank-line separators work in
    every context we insert into (after docstring, after ``from __future__``
    imports, after a regular import block, before a class/def/module-level
    statement).
    """
    # The trailing "" plus the final "\n" from ``join`` ensures the block
    # ends with an empty line — combined with whatever line-terminator is
    # already present in the source at the insertion point, this gives the
    # two-blank-line separator ruff format expects before the next class or def.
    return "\n".join(["", *block_lines, ""]) + "\n"


def _insertion_point(source: str) -> int:
    """Return the character offset where the marker block should go.

    Places the block immediately after the module docstring and the
    full block of top-level imports (``import``, ``from`` — including
    ``from __future__ import …``), but before the first real
    statement. This placement keeps ruff's import sorter happy: it
    groups consecutive imports, and a comment block slotted in the
    middle of that group would be treated as a section boundary that
    forces reordering.

    Falls back to offset 0 if the file has no docstring and no imports.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:  # pragma: no cover - defensive
        return 0

    last_prelude_end_line = 0

    # Module docstring: the first statement is a bare string expression.
    body_iter = iter(tree.body)
    first = next(body_iter, None)
    if (
        first is not None
        and isinstance(first, ast.Expr)
        and isinstance(first.value, ast.Constant)
        and isinstance(first.value.value, str)
    ):
        last_prelude_end_line = first.end_lineno or 0
    else:
        # No docstring — the first statement (if any) is already
        # imports / code, so reset the iterator to include it.
        body_iter = iter(tree.body)

    # Walk every subsequent top-level ``import`` / ``from ... import ...``
    # statement. The first non-import node terminates the prelude.
    for node in body_iter:
        if isinstance(node, ast.Import | ast.ImportFrom):
            last_prelude_end_line = max(last_prelude_end_line, node.end_lineno or 0)
        else:
            break

    if last_prelude_end_line == 0:
        return 0

    # Convert line number (1-indexed, inclusive) -> char offset after
    # the newline that terminates that line.
    offset = 0
    for _ in range(last_prelude_end_line):
        newline = source.find("\n", offset)
        if newline == -1:
            return len(source)
        offset = newline + 1
    return offset
