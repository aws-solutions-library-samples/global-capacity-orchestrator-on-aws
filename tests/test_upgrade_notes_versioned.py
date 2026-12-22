"""The release notes in `docs/UPGRADING.md` and `docs/UPGRADING_ARCHIVE.md` sit in one group per release, newest first, each note opening with the release it first shipped in, under a generated contents list.

Under "Release notes for running deployments", every ``####`` note sits in a
``###`` group: ``### Unreleased`` on top while notes wait for the next release,
then ``### vX.Y.Z`` per release, newest first, none of them empty. The first
line under each note heading is ``Since vX.Y.Z.``, the release whose group
holds the note, so an operator can read the groups above the release a
deployment runs and stop. A note written before its release is tagged says
``Since the release after vX.Y.Z.``, naming the latest tag, and sits under
``### Unreleased``; ``scripts/bump_version.py`` rewrites that line to
``Since v<new version>.`` when the release is cut and moves the note into the
new release's group. Either way the version is no newer than ``VERSION``, and
where the checkout has its release tags (a clone does; CI's one-commit
checkout does not) it is one of them, or the ``VERSION`` a release pull
request prepares. A group may open with one ``#### Component updates`` note,
a table with a row per routine component bump.

``docs/UPGRADING.md`` keeps the groups of the current major release, the
major of ``VERSION``, and ends with ``### Earlier major releases``, which
points to ``docs/UPGRADING_ARCHIVE.md``: the same section with the groups of
every earlier major, released notes only, which the release script moves
there on a major release. Each guide's contents list is what
``scripts/upgrade_notes.py`` generates from its headings
(``python scripts/generate_doc_indexes.py --write upgrade-notes``), with the
anchors GitHub gives them.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from scripts import upgrade_notes
from scripts.bump_version import release_notes
from tests.test_markdown_links import anchors_in, github_slug, heading_lines

ROOT = Path(__file__).resolve().parent.parent
GUIDE = ROOT / "docs" / "UPGRADING.md"
ARCHIVE = ROOT / "docs" / "UPGRADING_ARCHIVE.md"
GUIDES = pytest.mark.parametrize("guide", [GUIDE, ARCHIVE], ids=lambda path: path.name)
SINCE = upgrade_notes.SINCE_LINE
HOW = (
    "Add the line under the heading: 'Since vX.Y.Z.' with the first release "
    "that carries the note, or 'Since the release after vX.Y.Z.' with the "
    "latest tag while the note's release is not tagged yet."
)
HOW_GROUPED = (
    "Put each note, a '#### <heading>' with its first line, under the '### vX.Y.Z' group "
    "its first line names, or under '### Unreleased' (the first group) while it says "
    "'Since the release after vX.Y.Z.'; groups go newest first."
)


def _release(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def _current_version() -> str:
    return (ROOT / "VERSION").read_text(encoding="utf-8").strip()


def _text(guide: Path = GUIDE) -> str:
    return guide.read_text(encoding="utf-8")


def _groups(guide: Path = GUIDE) -> list[upgrade_notes.Group]:
    return upgrade_notes.parse(_text(guide)).groups


def _release_groups(guide: Path = GUIDE) -> list[upgrade_notes.Group]:
    return [group for group in _groups(guide) if group.title != upgrade_notes.ARCHIVE_POINTER]


def _named_versions(guide: Path) -> dict[str, str]:
    """``{heading: version}`` for every note whose first line has the right shape."""
    named = {}
    for heading, first in release_notes(_text(guide)):
        match = SINCE.fullmatch(first)
        if match:
            named[heading] = match["version"]
    return named


def test_the_sections_hold_notes() -> None:
    """A renamed section or heading level would leave the other checks nothing to check."""
    assert len(release_notes(_text())) >= 10
    assert len(_release_groups()) >= 5
    assert release_notes(_text(ARCHIVE))


@GUIDES
def test_every_note_opens_with_its_release(guide: Path) -> None:
    missing = [
        f"#### {heading} (first line: {first!r})"
        for heading, first in release_notes(_text(guide))
        if not SINCE.fullmatch(first)
    ]
    assert not missing, f"{guide.relative_to(ROOT)}: {HOW}\n" + "\n".join(missing)


@GUIDES
def test_no_note_names_a_release_after_version(guide: Path) -> None:
    current = _current_version()
    newer = [
        f"#### {heading}: v{version}"
        for heading, version in _named_versions(guide).items()
        if _release(version) > _release(current)
    ]
    assert not newer, f"these notes name a release after VERSION ({current}): {HOW}\n" + "\n".join(
        newer
    )


@GUIDES
def test_every_named_release_is_tagged(guide: Path) -> None:
    listed = subprocess.run(
        ["git", "tag", "--list", "v*"], cwd=ROOT, capture_output=True, text=True, check=False
    )
    tags = set(listed.stdout.split()) if listed.returncode == 0 else set()
    if not tags:
        pytest.skip("this checkout has no release tags (a shallow CI checkout fetches none)")
    allowed = tags | {f"v{_current_version()}"}
    unknown = [
        f"#### {heading}: v{version}"
        for heading, version in _named_versions(guide).items()
        if f"v{version}" not in allowed
    ]
    assert not unknown, "these notes name a release that has no tag:\n" + "\n".join(unknown)


@GUIDES
def test_every_group_is_a_release(guide: Path) -> None:
    titles = [group.title for group in _release_groups(guide)]
    wrong = [
        title
        for title in titles
        if title != upgrade_notes.UNRELEASED and not upgrade_notes.RELEASE_TITLE.fullmatch(title)
    ]
    assert not wrong, f"these ### headings name no release: {wrong}. {HOW_GROUPED}"
    assert len(set(titles)) == len(titles), f"a release has two groups: {titles}"


@GUIDES
def test_the_groups_are_newest_first_with_unreleased_on_top(guide: Path) -> None:
    titles = [group.title for group in _release_groups(guide)]
    releases = [title for title in titles if title != upgrade_notes.UNRELEASED]
    assert releases == sorted(releases, key=lambda title: _release(title[1:]), reverse=True), (
        f"the release groups are not newest first: {releases}"
    )
    if upgrade_notes.UNRELEASED in titles:
        assert titles[0] == upgrade_notes.UNRELEASED, f"### Unreleased must come first: {titles}"


@GUIDES
def test_every_note_sits_in_the_group_its_first_line_names(guide: Path) -> None:
    misplaced = [
        f"#### {note.heading} is under ### {group.title} but opens {note.first_line!r}"
        for group in _release_groups(guide)
        for note in group.notes
        if note.target() != group.title
    ]
    assert not misplaced, f"{guide.relative_to(ROOT)}: {HOW_GROUPED}\n" + "\n".join(misplaced)


@GUIDES
def test_no_group_is_empty_or_holds_text_outside_its_notes(guide: Path) -> None:
    empty = [group.title for group in _release_groups(guide) if not group.notes]
    assert not empty, f"these groups hold no note; remove them: {empty}"
    loose = [group.title for group in _release_groups(guide) if not group.bare]
    assert not loose, f"these groups hold text before their first note; put it in a note: {loose}"


@GUIDES
def test_component_updates_open_their_group_as_one_table(guide: Path) -> None:
    """A group's routine component bumps are one table, the group's first note."""
    for group in _release_groups(guide):
        tables = [note for note in group.notes if note.heading == upgrade_notes.COMPONENT_UPDATES]
        if not tables:
            continue
        assert len(tables) == 1, f"### {group.title} has {len(tables)} Component updates notes"
        assert group.notes[0] is tables[0], f"### {group.title}: Component updates must be first"
        body = [line.rstrip("\n") for line in tables[0].lines[1:] if line.strip()]
        assert body[0] == tables[0].first_line
        header, separator, *rows = body[1:]
        assert header == upgrade_notes.COMPONENT_UPDATES_HEADER, header
        assert separator.replace(" ", "") == "|---|---|---|---|", separator
        assert rows, f"### {group.title}: the Component updates table has no rows"
        for row in rows:
            cells = row.split(" | ")
            assert row.startswith("| ") and row.endswith(" |") and len(cells) == 4, row


@GUIDES
def test_the_guide_needs_no_regrouping(guide: Path) -> None:
    """What the release script would leave of the guide is the guide."""
    text = _text(guide)
    assert upgrade_notes.regroup(text) == text, HOW_GROUPED


def test_the_guide_keeps_the_current_major_and_points_to_the_archive() -> None:
    major = _release(_current_version())[0]
    older = [
        group.title
        for group in _release_groups()
        if group.version is not None and _release(group.version)[0] < major
    ]
    assert not older, (
        f"docs/UPGRADING.md keeps the groups of v{major} only; these belong at the top of "
        f"docs/UPGRADING_ARCHIVE.md: {older}"
    )
    last = _groups()[-1]
    assert last.title == upgrade_notes.ARCHIVE_POINTER, "the section must end with the pointer"
    assert "](UPGRADING_ARCHIVE.md)" in "".join(last.lines), "the pointer must link the archive"


def test_the_archive_holds_released_notes_of_earlier_majors_only() -> None:
    major = _release(_current_version())[0]
    groups = _groups(ARCHIVE)
    titles = [group.title for group in groups]
    assert upgrade_notes.UNRELEASED not in titles, "the archive holds released notes only"
    assert upgrade_notes.ARCHIVE_POINTER not in titles
    newer = [
        group.title
        for group in groups
        if group.version is None or _release(group.version)[0] >= major
    ]
    assert not newer, f"these groups belong in docs/UPGRADING.md: {newer}"


@GUIDES
def test_the_contents_list_is_the_generated_one(guide: Path) -> None:
    text = _text(guide)
    assert upgrade_notes.with_contents(text) == text, (
        "the contents list is generated: run python scripts/generate_doc_indexes.py "
        "--write upgrade-notes"
    )
    groups = [group.title for group in _groups(guide)]
    listed = [entry for entry in upgrade_notes.contents(text) if entry.startswith("  - [")]
    assert all(any(entry.startswith(f"  - [{title}](") for entry in listed) for title in groups)


@GUIDES
def test_the_contents_anchors_are_the_ones_github_renders(guide: Path) -> None:
    """The generated anchors agree with the slug rules the link check uses."""
    text = _text(guide)
    headings = heading_lines(text)
    assert [heading for _level, heading, _anchor in upgrade_notes.heading_anchors(text)] == headings
    for heading in headings:
        assert upgrade_notes.github_slug(heading) == github_slug(heading), heading
    anchors = {anchor for _level, _heading, anchor in upgrade_notes.heading_anchors(text)}
    assert anchors == set(anchors_in(guide))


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
            "#### Not a note",
            upgrade_notes.SECTION,
            "Intro.",
            "### v1.2.3",
            "#### First note",
            "",
            "Since v1.2.3.",
            "```bash",
            "#### a shell comment, not a heading",
            "```",
            "~~~",
            "```",
            "#### still code: a backtick line does not close a tilde fence",
            "~~~",
            "#### Second note",
            "Body without the line.",
            "## After",
            "#### Not a note either",
        ]
    )
    assert release_notes(text) == [
        ("First note", "Since v1.2.3."),
        ("Second note", "Body without the line."),
    ]


def test_a_note_with_nothing_under_it_has_an_empty_first_line() -> None:
    text = f"{upgrade_notes.SECTION}\n### Unreleased\n#### Empty\n#### Last note\n\n"
    assert release_notes(text) == [("Empty", ""), ("Last note", "")]
