"""Every note under "Release notes for running deployments" in `docs/UPGRADING.md` opens with the release it first shipped in.

The first line under each ``###`` note heading of that section is
``Since vX.Y.Z.``, so an operator can tell which notes are new since the
release a deployment runs. A note written before its release is tagged says
``Since the release after vX.Y.Z.``, naming the latest tag, and
``scripts/bump_version.py`` rewrites that line to ``Since v<new version>.``
when the release is cut; the notes are read with the same parser the bump
uses. Either way the version is no newer than ``VERSION``, and where the
checkout has its release tags (a clone does; CI's one-commit checkout does
not) it is one of them, or the ``VERSION`` a release pull request prepares.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from scripts.bump_version import RELEASE_NOTES_SECTION as SECTION
from scripts.bump_version import SINCE_LINE as SINCE
from scripts.bump_version import release_notes

ROOT = Path(__file__).resolve().parent.parent
GUIDE = ROOT / "docs" / "UPGRADING.md"
HOW = (
    "Add the line under the heading: 'Since vX.Y.Z.' with the first release "
    "that carries the note, or 'Since the release after vX.Y.Z.' with the "
    "latest tag while the note's release is not tagged yet."
)


def _release(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def _current_version() -> str:
    return (ROOT / "VERSION").read_text(encoding="utf-8").strip()


def _named_versions() -> dict[str, str]:
    """``{heading: version}`` for every note whose first line has the right shape."""
    named = {}
    for heading, first in release_notes(GUIDE.read_text(encoding="utf-8")):
        match = SINCE.fullmatch(first)
        if match:
            named[heading] = match["version"]
    return named


def test_the_section_holds_notes() -> None:
    """A renamed section or heading level would leave the other checks nothing to check."""
    assert len(release_notes(GUIDE.read_text(encoding="utf-8"))) >= 10


def test_every_note_opens_with_its_release() -> None:
    missing = [
        f"### {heading} (first line: {first!r})"
        for heading, first in release_notes(GUIDE.read_text(encoding="utf-8"))
        if not SINCE.fullmatch(first)
    ]
    assert not missing, f"{GUIDE.relative_to(ROOT)}: {HOW}\n" + "\n".join(missing)


def test_no_note_names_a_release_after_version() -> None:
    current = _current_version()
    newer = [
        f"### {heading}: v{version}"
        for heading, version in _named_versions().items()
        if _release(version) > _release(current)
    ]
    assert not newer, f"these notes name a release after VERSION ({current}): {HOW}\n" + "\n".join(
        newer
    )


def test_every_named_release_is_tagged() -> None:
    listed = subprocess.run(
        ["git", "tag", "--list", "v*"], cwd=ROOT, capture_output=True, text=True, check=False
    )
    tags = set(listed.stdout.split()) if listed.returncode == 0 else set()
    if not tags:
        pytest.skip("this checkout has no release tags (a shallow CI checkout fetches none)")
    allowed = tags | {f"v{_current_version()}"}
    unknown = [
        f"### {heading}: v{version}"
        for heading, version in _named_versions().items()
        if f"v{version}" not in allowed
    ]
    assert not unknown, "these notes name a release that has no tag:\n" + "\n".join(unknown)


@pytest.mark.parametrize(
    ("line", "version"),
    [
        ("Since v9.4.0.", "9.4.0"),
        ("Since the release after v9.4.0.", "9.4.0"),
        ("Since v10.0.12.", "10.0.12"),
    ],
)
def test_the_since_line_shapes(line: str, version: str) -> None:
    match = SINCE.fullmatch(line)
    assert match is not None
    assert match["version"] == version


@pytest.mark.parametrize(
    "line",
    [
        "Since v9.4.",
        "Since 9.4.0.",
        "Since v9.4.0",
        "since v9.4.0.",
        "Since v9.4.0. The release that moves every hop",
        "From v8.12.0 the inference monitor starts vLLM",
    ],
)
def test_lines_that_are_not_a_since_line(line: str) -> None:
    assert SINCE.fullmatch(line) is None


def test_release_notes_reads_only_the_section_and_skips_code() -> None:
    text = "\n".join(
        [
            "## Before",
            "### Not a note",
            SECTION,
            "Intro.",
            "### First note",
            "",
            "Since v1.2.3.",
            "```bash",
            "### a shell comment, not a heading",
            "```",
            "~~~",
            "```",
            "### still code: a backtick line does not close a tilde fence",
            "~~~",
            "### Second note",
            "Body without the line.",
            "## After",
            "### Not a note either",
        ]
    )
    assert release_notes(text) == [
        ("First note", "Since v1.2.3."),
        ("Second note", "Body without the line."),
    ]


def test_a_note_at_the_end_with_nothing_under_it_has_an_empty_first_line() -> None:
    assert release_notes(f"{SECTION}\n### Last note\n\n") == [("Last note", "")]
