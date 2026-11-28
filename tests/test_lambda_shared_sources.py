"""Checked-in Lambda shared-source copies stay identical to their canonical
files. Commit-time enforcement of
`gco.lambda_shared_sources.LAMBDA_SHARED_SOURCE_TARGETS`: every checked-in
Lambda shared-source copy (`proxy_utils.py`, `backend_tls.py` per consumer) is
byte-identical to its canonical file, plus sanity checks on the map itself.
Prevents the drift where a deploy's `_sync_lambda_sources` rewrites tracked
files and dirties the worktree mid-run.

``StackManager._sync_lambda_sources`` copies the canonical shared sources
(``lambda/proxy-shared/proxy_utils.py``, ``lambda/tls-shared/backend_tls.py``)
over their per-function copies before every synth. When the copies drift from
canonical — as happened when ``diagrams/code_diagrams/generate.py`` refreshed
the canonical pyflowchart headers without touching the copies — every deploy
rewrites tracked files, dirtying the worktree mid-run and failing the next
run's clean-worktree preflight (observed live: the release-validation harness
left five modified files behind on an otherwise green run).

This module enforces the sync at commit time instead of deploy time. The map
of canonical sources to copies is
``gco.lambda_shared_sources.LAMBDA_SHARED_SOURCE_TARGETS`` — the same one the
deploy path consumes — so the test cannot drift from the code. On failure,
refresh the copies and commit the result::

    python -m gco.lambda_shared_sources --write

The second half tests that command (``--check`` lists the copies out of step,
``--write`` replaces them) against synthetic trees.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from gco import lambda_shared_sources
from gco.lambda_shared_sources import LAMBDA_SHARED_SOURCE_TARGETS

PROJECT_ROOT = Path(__file__).resolve().parent.parent

_PAIRS: list[tuple[str, str]] = [
    (source, target)
    for source, targets in LAMBDA_SHARED_SOURCE_TARGETS.items()
    for target in targets
]


class TestSharedSourceMap:
    """The map itself stays sane before any byte comparison runs."""

    def test_map_is_not_empty(self):
        assert LAMBDA_SHARED_SOURCE_TARGETS, "shared-source map unexpectedly empty"

    def test_every_canonical_source_exists(self):
        missing = [s for s in LAMBDA_SHARED_SOURCE_TARGETS if not (PROJECT_ROOT / s).is_file()]
        assert not missing, f"canonical shared sources missing from the checkout: {missing}"

    def test_every_target_exists(self):
        missing = [t for _, t in _PAIRS if not (PROJECT_ROOT / t).is_file()]
        assert not missing, f"checked-in copies missing from the checkout: {missing}"

    def test_no_target_is_also_a_source_of_itself(self):
        overlap = [t for s, t in _PAIRS if s == t]
        assert not overlap, f"map copies a file onto itself: {overlap}"


class TestSharedSourceIdentity:
    """Each checked-in copy is byte-identical to its canonical source."""

    @pytest.mark.parametrize(("source", "target"), _PAIRS, ids=[t for _, t in _PAIRS])
    def test_copy_matches_canonical(self, source: str, target: str):
        source_bytes = (PROJECT_ROOT / source).read_bytes()
        target_bytes = (PROJECT_ROOT / target).read_bytes()
        assert source_bytes == target_bytes, (
            f"{target} has drifted from its canonical source {source}. "
            f"Deploy would silently rewrite it and dirty the worktree; run "
            f"`python -m gco.lambda_shared_sources --write` and commit the result."
        )

    def test_the_command_agrees_with_the_checkout(self):
        assert lambda_shared_sources.copies_out_of_step(PROJECT_ROOT) == []


_CANONICAL = "lambda/shared/util.py"
_COPIES = ("lambda/fn-a/util.py", "lambda/fn-b/util.py")


@pytest.fixture
def tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A checkout with one canonical source and two copies, the first in step."""
    monkeypatch.setattr(
        lambda_shared_sources, "LAMBDA_SHARED_SOURCE_TARGETS", {_CANONICAL: _COPIES}
    )
    for relative, content in ((_CANONICAL, "VALUE = 2\n"), (_COPIES[0], "VALUE = 2\n")):
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    (tmp_path / _COPIES[1]).parent.mkdir(parents=True)
    return tmp_path


def _run(root: Path, *flags: str) -> int:
    return lambda_shared_sources.main([*flags, "--root", str(root)])


class TestSyncCommand:
    def test_check_lists_a_missing_and_a_drifted_copy(
        self, tree: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (tree / _COPIES[0]).write_text("VALUE = 1\n", encoding="utf-8")

        assert _run(tree, "--check") == 1
        captured = capsys.readouterr()
        assert captured.out.splitlines() == [
            f"{_COPIES[0]} differs from {_CANONICAL}",
            f"{_COPIES[1]} is missing (a copy of {_CANONICAL})",
        ]
        assert "Out of step: 2. Run python -m gco.lambda_shared_sources --write" in captured.err
        assert (tree / _COPIES[0]).read_text(encoding="utf-8") == "VALUE = 1\n"
        assert not (tree / _COPIES[1]).exists()

    def test_write_copies_the_canonical_bytes_and_leaves_no_temporary_file(
        self, tree: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert _run(tree, "--write") == 0

        assert capsys.readouterr().out == f"updated {_COPIES[1]} from {_CANONICAL}\n"
        for copy in _COPIES:
            assert (tree / copy).read_bytes() == (tree / _CANONICAL).read_bytes()
        assert sorted(p.name for p in (tree / _COPIES[1]).parent.iterdir()) == ["util.py"]
        assert _run(tree, "--check") == 0
        assert capsys.readouterr().out == (
            "Every shared Lambda source copy matches its canonical file.\n"
        )

    def test_write_leaves_copies_in_step_alone(self, tree: Path) -> None:
        (tree / _COPIES[1]).write_text("VALUE = 2\n", encoding="utf-8")
        before = [(tree / copy).stat().st_mtime_ns for copy in _COPIES]

        assert _run(tree, "--write") == 0
        assert [(tree / copy).stat().st_mtime_ns for copy in _COPIES] == before

    def test_a_copy_in_a_missing_lambda_directory_is_an_error(
        self, tree: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (tree / _COPIES[1]).parent.rmdir()

        assert _run(tree, "--write") == 2
        assert capsys.readouterr().err.startswith("error: ")
        assert not (tree / _COPIES[1]).parent.exists()

    def test_a_missing_canonical_source_is_an_error(
        self, tree: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (tree / _CANONICAL).unlink()

        assert _run(tree, "--check") == 2
        assert _CANONICAL in capsys.readouterr().err

    def test_check_or_write_is_required(self, tree: Path) -> None:
        with pytest.raises(SystemExit) as exit_info:
            _run(tree)
        assert exit_info.value.code == 2

    def test_the_default_root_is_this_checkout(self) -> None:
        assert lambda_shared_sources.REPO_ROOT == PROJECT_ROOT
