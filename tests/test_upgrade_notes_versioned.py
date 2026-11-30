"""Every note under "Release notes for running deployments" in `docs/UPGRADING.md` opens with the release it first shipped in and has an entry in the guide's contents list.

The first line under each ``###`` note heading of that section is
``Since vX.Y.Z.``, so an operator can tell which notes are new since the
release a deployment runs. A note written before its release is tagged says
``Since the release after vX.Y.Z.``, naming the latest tag, and
``scripts/bump_version.py`` rewrites that line to ``Since v<new version>.``
when the release is cut; the notes are read with the same parser the bump
uses. Either way the version is no newer than ``VERSION``, and where the
checkout has its release tags (a clone does; CI's one-commit checkout does
not) it is one of them, or the ``VERSION`` a release pull request prepares.

The guide's contents list nests one entry under the section's own entry for
each note, in the notes' order, with the note's heading as its text and the
anchor GitHub gives that heading (``tests/test_markdown_links.py``'s slug
rules, a repeated slug numbered ``-1``, ``-2``, ...), so a note added without
its entry, or an entry left behind by a renamed or removed note, fails here.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

from scripts.bump_version import RELEASE_NOTES_SECTION as SECTION
from scripts.bump_version import SINCE_LINE as SINCE
from scripts.bump_version import release_notes
from tests.test_markdown_links import github_slug, heading_lines

ROOT = Path(__file__).resolve().parent.parent
GUIDE = ROOT / "docs" / "UPGRADING.md"
HOW = (
    "Add the line under the heading: 'Since vX.Y.Z.' with the first release "
    "that carries the note, or 'Since the release after vX.Y.Z.' with the "
    "latest tag while the note's release is not tagged yet."
)
SECTION_TITLE = SECTION.removeprefix("## ")
#: The contents list's entry for the section; the notes' entries follow it.
SECTION_ENTRY = f"- [{SECTION_TITLE}](#{github_slug(SECTION_TITLE)})"
NOTE_ENTRY = re.compile(r"  - \[(?P<text>.+)\]\(#(?P<anchor>[^)\s]+)\)")
HOW_LISTED = (
    f"List each note under '{SECTION_ENTRY}' in the contents list at the top "
    "of the guide, in the notes' order, as '  - [<heading>](#<anchor>)'."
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


def _note_anchors(text: str) -> list[tuple[str, str]]:
    """``(heading, anchor)`` for every note of ``text``, in order.

    Anchors are numbered as on GitHub: a slug that an earlier heading of the
    page already has gets ``-1``, ``-2``, ... The notes are the ``###``
    headings after the section's heading, and the section holds no other
    heading level, so they are the headings that follow it on the page.
    """
    seen: dict[str, int] = {}
    page: list[tuple[str, str]] = []
    for heading in heading_lines(text):
        slug = github_slug(heading)
        count = seen.get(slug, 0)
        seen[slug] = count + 1
        page.append((heading, slug if count == 0 else f"{slug}-{count}"))
    notes = [heading for heading, _first in release_notes(text)]
    start = page.index((SECTION_TITLE, github_slug(SECTION_TITLE))) + 1
    anchors = page[start : start + len(notes)]
    assert [heading for heading, _anchor in anchors] == notes
    return anchors


def _listed_notes(text: str) -> list[tuple[str, str]]:
    """``(text, anchor)`` for every entry the contents list nests under the section's entry."""
    lines = text.splitlines()
    assert SECTION_ENTRY in lines, f"no '{SECTION_ENTRY}' line: {HOW_LISTED}"
    entries = []
    for line in lines[lines.index(SECTION_ENTRY) + 1 :]:
        match = NOTE_ENTRY.fullmatch(line)
        if match is None:
            break
        entries.append((match["text"], match["anchor"]))
    return entries


def test_every_note_has_an_entry_in_the_contents_list() -> None:
    text = GUIDE.read_text(encoding="utf-8")
    listed = set(_listed_notes(text))
    missing = [
        f"  - [{heading}](#{anchor})"
        for heading, anchor in _note_anchors(text)
        if (heading, anchor) not in listed
    ]
    assert not missing, f"{GUIDE.relative_to(ROOT)}: {HOW_LISTED}\n" + "\n".join(missing)


def test_every_entry_of_the_contents_list_names_a_note() -> None:
    text = GUIDE.read_text(encoding="utf-8")
    notes = set(_note_anchors(text))
    stale = [
        f"  - [{entry}](#{anchor})"
        for entry, anchor in _listed_notes(text)
        if (entry, anchor) not in notes
    ]
    assert not stale, (
        f"{GUIDE.relative_to(ROOT)}: these contents entries name no note heading "
        "of the section; fix or remove them:\n" + "\n".join(stale)
    )


def test_the_contents_list_keeps_the_notes_order() -> None:
    text = GUIDE.read_text(encoding="utf-8")
    assert _listed_notes(text) == _note_anchors(text), HOW_LISTED


def test_the_contents_helpers_read_entries_and_number_repeated_anchors() -> None:
    text = "\n".join(
        [
            "# Guide",
            "## Contents",
            "- [Intro](#intro)",
            SECTION_ENTRY,
            "  - [First note](#first-note)",
            "  - [`gco` runs here](#gco-runs-here-1)",
            "- [After](#after)",
            "  - [Not a note](#not-a-note)",
            "## Intro",
            "### `gco` runs here",
            SECTION,
            "### First note",
            "Since v1.2.3.",
            "### `gco` runs here",
            "Since v1.2.3.",
            "## After",
        ]
    )
    assert _listed_notes(text) == [
        ("First note", "first-note"),
        ("`gco` runs here", "gco-runs-here-1"),
    ]
    assert _note_anchors(text) == [
        ("First note", "first-note"),
        ("`gco` runs here", "gco-runs-here-1"),
    ]
