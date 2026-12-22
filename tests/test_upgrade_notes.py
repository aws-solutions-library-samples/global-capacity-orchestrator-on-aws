"""Tests for scripts/upgrade_notes.py, which reads and rewrites the release-notes sections of docs/UPGRADING.md and docs/UPGRADING_ARCHIVE.md.

Covers the parser (groups and notes outside fenced code, the exact round
trip, the errors for a note outside a group and for headings that name no
release), the regrouping the release script runs after dating the notes (new
groups in their newest-first place, an emptied group dropped, Component
updates tables first and merged), the archive move of a major release's
earlier majors, and the contents list generated from a guide's headings with
GitHub's anchors.
"""

from __future__ import annotations

import pytest

from scripts import upgrade_notes as notes
from scripts.upgrade_notes import (
    COMPONENT_UPDATES_HEADER,
    CONTENTS_BEGIN,
    CONTENTS_END,
    SECTION,
    NotesError,
)

SEPARATOR = "|---|---|---|---|"


def guide(*body: str, pointer: bool = False) -> str:
    """A guide with a contents block, the section holding ``body``, and a closing section."""
    lines = ["# Guide", "", "## Table of Contents", "", CONTENTS_BEGIN, CONTENTS_END, ""]
    lines += [SECTION, "", "How to read the notes.", "", *body]
    if pointer:
        lines += [f"### {notes.ARCHIVE_POINTER}", "", "See the archive.", ""]
    return "\n".join(lines) + "\n"


def note(heading: str, since: str, *body: str) -> list[str]:
    return [f"#### {heading}", "", since, "", *body]


def group(title: str, *members: list[str]) -> list[str]:
    lines = [f"### {title}", ""]
    for member in members:
        lines += member
    return lines


def titles(text: str) -> list[tuple[str, list[str]]]:
    return [(g.title, [n.heading for n in g.notes]) for g in notes.parse(text).groups]


def components(since: str, *rows: str) -> list[str]:
    return note(notes.COMPONENT_UPDATES, since, COMPONENT_UPDATES_HEADER, SEPARATOR, *rows, "")


# ─── parse and render ────────────────────────────────────────────────────────


def test_parse_splits_groups_and_notes_and_renders_the_text_back() -> None:
    text = guide(
        *group(
            "v1.1.0",
            note("First", "Since v1.1.0.", "```text", "#### a comment in code", "```", ""),
            note("Second", "Since v1.1.0.", "##### A heading inside the note", "", "Text.", ""),
        ),
        *group("v1.0.0", note("Third", "Since v1.0.0.")),
    )
    section = notes.parse(text)
    assert [g.title for g in section.groups] == ["v1.1.0", "v1.0.0"]
    assert [[n.heading for n in g.notes] for g in section.groups] == [
        ["First", "Second"],
        ["Third"],
    ]
    assert section.groups[0].notes[1].lines[4] == "##### A heading inside the note\n"
    assert section.intro[0] == f"{SECTION}\n"
    assert section.after == []
    assert notes.render(section) == text


def test_the_section_ends_at_the_next_second_level_heading() -> None:
    text = guide(*group("v1.0.0", note("One", "Since v1.0.0.")), "## After", "", "### Not a group")
    section = notes.parse(text)
    assert [g.title for g in section.groups] == ["v1.0.0"]
    assert section.after[0] == "## After\n"
    assert notes.render(section) == text


def test_parse_keeps_crlf_line_endings_and_a_missing_last_newline() -> None:
    text = guide(*group("v1.0.0", note("One", "Since v1.0.0."))).replace("\n", "\r\n")
    assert notes.render(notes.parse(text)) == text
    assert notes.parse(text).newline == "\r\n"
    bare = f"{SECTION}\n### v1.0.0\n#### One\nSince v1.0.0."
    assert notes.render(notes.parse(bare)) == bare


def test_a_guide_without_the_section_or_with_a_note_outside_a_group_is_refused() -> None:
    with pytest.raises(NotesError, match="no '## Release notes for running deployments' line"):
        notes.parse("# Guide\n\n```text\n" + SECTION + "\n```\n")
    with pytest.raises(NotesError, match="comes before the first release group"):
        notes.parse(f"{SECTION}\n\n#### Loose\n\nSince v1.0.0.\n")


def test_a_note_names_its_group_by_its_first_line() -> None:
    section = notes.parse(
        guide(
            *group(
                "Unreleased",
                note("Waiting", "Since the release after v1.0.0."),
                note("Dated", "Since v1.0.0."),
                note("Unnamed", "No release named here."),
            )
        )
    )
    waiting, dated, unnamed = section.groups[0].notes
    assert (waiting.target(), dated.target(), unnamed.target()) == ("Unreleased", "v1.0.0", None)
    assert unnamed.first_line == "No release named here."
    assert notes.Note(["#### Empty\n"]).first_line == ""
    assert section.groups[0].version is None
    assert notes.parse(guide(*group("v2.3.4"))).groups[0].version == "2.3.4"


def test_first_lines_index_every_note_and_skip_code() -> None:
    lines = guide(
        *group("Unreleased", note("One", "Since the release after v1.0.0."), ["#### Empty"]),
        *group("v1.0.0", ["#### Two", "```text", "#### code", "```", "Since v1.0.0."]),
    ).splitlines()
    found = notes.first_lines(lines)
    assert [heading for heading, _ in found] == ["One", "Empty", "Two"]
    one, empty, two = (first for _, first in found)
    assert one is not None and lines[one] == "Since the release after v1.0.0."
    assert empty is None
    assert two is not None and lines[two] == "```text"


def test_outside_fences_needs_a_closing_fence_of_the_same_kind() -> None:
    lines = ["a", "~~~", "```", "b", "~~~~", "c", "````", "d", "```", "e", "````", "f"]
    assert [lines[index] for index in notes.outside_fences(lines)] == ["a", "c", "f"]


# ─── regroup ─────────────────────────────────────────────────────────────────


def test_regroup_moves_dated_notes_into_their_groups_newest_first() -> None:
    text = guide(
        *group(
            "Unreleased",
            note("New one", "Since v1.3.0."),
            note("Waiting", "Since the release after v1.2.0."),
            note("Old one", "Since v1.1.0."),
            note("New two", "Since v1.3.0."),
        ),
        *group("v1.2.0", note("Shipped", "Since v1.2.0.")),
        *group("v1.1.0", note("Shipped before", "Since v1.1.0.")),
        pointer=True,
    )
    regrouped = notes.regroup(text)
    assert titles(regrouped) == [
        ("Unreleased", ["Waiting"]),
        ("v1.3.0", ["New one", "New two"]),
        ("v1.2.0", ["Shipped"]),
        ("v1.1.0", ["Shipped before", "Old one"]),
        ("Earlier major releases", []),
    ]
    assert "### v1.3.0\n\n#### New one\n" in regrouped
    assert notes.regroup(regrouped) == regrouped


def test_regroup_drops_an_emptied_group_and_keeps_one_with_text() -> None:
    text = guide(
        *group("Unreleased", note("Dated", "Since v1.0.0.")),
        "### v1.1.0",
        "",
        "Text that belongs in a note.",
        "",
        *group("v1.0.0"),
    )
    assert titles(notes.regroup(text)) == [("v1.1.0", []), ("v1.0.0", ["Dated"])]


def test_regroup_leaves_a_note_that_names_no_release_and_moves_notes_out_of_the_pointer() -> None:
    text = guide(
        *group("v1.0.0", note("Unnamed", "Text first."), note("Kept", "Since v1.0.0.")),
        f"### {notes.ARCHIVE_POINTER}",
        "",
        *note("Late", "Since v1.0.0."),
        *note("Late and unnamed", "No release."),
    )
    assert titles(notes.regroup(text)) == [
        ("v1.0.0", ["Unnamed", "Kept", "Late"]),
        (notes.ARCHIVE_POINTER, ["Late and unnamed"]),
    ]


def test_a_moved_note_at_the_end_of_the_guide_gets_a_blank_line_before_the_next_heading() -> None:
    text = f"{SECTION}\n\n### v1.0.0\n\n#### Kept\n\nSince v1.0.0.\n\n### Unreleased\n\n#### Moved\nSince v1.0.0."
    assert notes.regroup(text) == (
        f"{SECTION}\n\n### v1.0.0\n\n#### Kept\n\nSince v1.0.0.\n\n#### Moved\nSince v1.0.0.\n\n"
    )


def test_component_updates_go_first_and_merge_into_the_groups_table() -> None:
    text = guide(
        *group(
            "Unreleased",
            note("A note", "Since v1.1.0."),
            components("Since v1.1.0.", "| new | 1 | 2 | Rolls. |"),
            components("Since v1.0.0.", "| late | 3 | 4 | Rolls once. |"),
        ),
        *group(
            "v1.0.0",
            components("Since v1.0.0.", "| old | 5 | 6 | Rolls. |"),
            note("Old note", "Since v1.0.0."),
        ),
    )
    regrouped = notes.regroup(text)
    assert titles(regrouped) == [
        ("v1.1.0", ["Component updates", "A note"]),
        ("v1.0.0", ["Component updates", "Old note"]),
    ]
    table = notes.parse(regrouped).groups[1].notes[0]
    rows = [
        line.rstrip("\n") for line in table.lines if line.startswith("| ") and "---" not in line
    ]
    assert rows == [
        COMPONENT_UPDATES_HEADER,
        "| old | 5 | 6 | Rolls. |",
        "| late | 3 | 4 | Rolls once. |",
    ]


def test_a_second_component_updates_note_with_prose_or_a_table_less_one_is_refused() -> None:
    prose = guide(
        *group("Unreleased", components("Since v1.0.0.", "| a | 1 | 2 | x |", "Extra text.")),
        *group("v1.0.0", components("Since v1.0.0.", "| b | 1 | 2 | x |")),
    )
    with pytest.raises(NotesError, match="text outside its table"):
        notes.regroup(prose)
    tableless = guide(
        *group("Unreleased", components("Since v1.0.0.", "| a | 1 | 2 | x |")),
        *group("v1.0.0", note(notes.COMPONENT_UPDATES, "Since v1.0.0.", "No table.")),
    )
    with pytest.raises(NotesError, match="has no table"):
        notes.regroup(tableless)


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (["### v1.0", ""], "### v1.0 is not a release group"),
        ([*group("v1.0.0"), *group("v1.0.0")], "### v1.0.0 appears twice"),
        (
            [f"### {notes.ARCHIVE_POINTER}", "", *group("v1.0.0")],
            "### v1.0.0 follows ### Earlier major releases",
        ),
    ],
)
def test_regroup_refuses_headings_it_cannot_place(body: list[str], message: str) -> None:
    with pytest.raises(NotesError, match=message):
        notes.regroup(guide(*body))


# ─── archive ─────────────────────────────────────────────────────────────────


def test_archive_moves_the_earlier_majors_to_the_top_of_the_archive() -> None:
    text = guide(
        *group("Unreleased", note("Waiting", "Since the release after v2.0.0.")),
        *group("v2.0.0", note("Major", "Since v2.0.0.")),
        *group(
            "v1.9.0",
            components("Since v1.9.0.", "| c | 1 | 2 | x |"),
            note("Late one", "Since v1.9.0."),
        ),
        *group("v1.8.0", note("Earlier one", "Since v1.8.0.")),
        pointer=True,
    )
    archive_text = guide(*group("v0.9.0", note("Oldest", "Since v0.9.0.")))

    kept, archived, moved = notes.archive(text, archive_text, 2)

    assert moved == ["v1.9.0", "v1.8.0"]
    assert titles(kept) == [
        ("Unreleased", ["Waiting"]),
        ("v2.0.0", ["Major"]),
        (notes.ARCHIVE_POINTER, []),
    ]
    assert titles(archived) == [
        ("v1.9.0", ["Component updates", "Late one"]),
        ("v1.8.0", ["Earlier one"]),
        ("v0.9.0", ["Oldest"]),
    ]


def test_archive_repoints_the_links_between_the_guides_to_the_moved_headings() -> None:
    text = "\n".join(
        [
            "## The procedure",
            "",
            "See [the old note](#old-note) and [the oldest](UPGRADING_ARCHIVE.md#oldest).",
            "",
            guide(
                *group(
                    "v2.0.0",
                    note("New note", "Since v2.0.0.", "Follows [the old note](#old-note)."),
                ),
                *group(
                    "v1.0.0",
                    note(
                        "Old note",
                        "Since v1.0.0.",
                        "See [the procedure](#the-procedure), [the new note](#new-note),",
                        "[the oldest](UPGRADING_ARCHIVE.md#oldest) and [a doc](CLI.md#old-note).",
                        "```text",
                        "[in code](#the-procedure)",
                        "```",
                        "",
                    ),
                ),
            ),
        ]
    )
    archive_text = guide(
        *group(
            "v0.9.0",
            note(
                "Oldest",
                "Since v0.9.0.",
                "Later: [the old note](UPGRADING.md#old-note), [new](UPGRADING.md#new-note).",
            ),
        )
    )

    kept, archived, moved = notes.archive(text, archive_text, 2)

    assert moved == ["v1.0.0"]
    # The guide's links to the moved note go to the archive.
    assert (
        "See [the old note](UPGRADING_ARCHIVE.md#old-note) and "
        "[the oldest](UPGRADING_ARCHIVE.md#oldest)."
    ) in kept
    assert "Follows [the old note](UPGRADING_ARCHIVE.md#old-note)." in kept
    # The moved note's links to what stays go to the guide; a link to the archive's
    # own heading still resolves, and code and other files are left alone.
    assert (
        "See [the procedure](UPGRADING.md#the-procedure), [the new note](UPGRADING.md#new-note),"
    ) in archived
    assert "[the oldest](UPGRADING_ARCHIVE.md#oldest) and [a doc](CLI.md#old-note)." in archived
    assert "[in code](#the-procedure)" in archived
    # The archive's links to the note that moved in become links within it.
    assert "Later: [the old note](#old-note), [new](UPGRADING.md#new-note)." in archived


def test_archive_changes_nothing_without_an_earlier_major() -> None:
    text = guide(*group("v2.0.0", note("Major", "Since v2.0.0.")), pointer=True)
    assert notes.archive(text, "not read", 2) == (text, "not read", [])


def test_archive_refuses_a_group_with_text_before_its_first_note() -> None:
    text = guide("### v1.0.0", "", "Loose text.", "", *note("One", "Since v1.0.0."))
    with pytest.raises(NotesError, match="holds text before its first note"):
        notes.archive(text, guide(), 2)


# ─── contents ────────────────────────────────────────────────────────────────


def test_with_contents_lists_the_second_and_third_level_headings() -> None:
    text = "\n".join(
        [
            "# Guide",
            "",
            "## Table of Contents",
            "",
            CONTENTS_BEGIN,
            "- stale",
            CONTENTS_END,
            "",
            "## The `gco` procedure",
            "",
            "### 1. Check",
            "",
            "```text",
            "## not a heading",
            "```",
            "",
            "#### Not listed",
            "",
            SECTION,
            "",
            "### v1.0.0",
            "",
            "### The `gco` procedure",
            "",
        ]
    )
    assert notes.with_contents(text) == text.replace(
        "- stale\n",
        "\n".join(
            [
                "",
                "- [The `gco` procedure](#the-gco-procedure)",
                "  - [1. Check](#1-check)",
                "- [Release notes for running deployments](#release-notes-for-running-deployments)",
                "  - [v1.0.0](#v100)",
                "  - [The `gco` procedure](#the-gco-procedure-1)",
                "",
                "",
            ]
        ),
    )


def test_with_contents_keeps_crlf_line_endings() -> None:
    text = f"## Table of Contents\r\n{CONTENTS_BEGIN}\r\n{CONTENTS_END}\r\n## One\r\n"
    assert notes.with_contents(text) == (
        f"## Table of Contents\r\n{CONTENTS_BEGIN}\r\n\r\n- [One](#one)\r\n\r\n{CONTENTS_END}\r\n"
        "## One\r\n"
    )


@pytest.mark.parametrize(
    "text",
    [
        "## One\n",
        f"{CONTENTS_BEGIN}\n{CONTENTS_BEGIN}\n{CONTENTS_END}\n",
        f"{CONTENTS_END}\n{CONTENTS_BEGIN}\n",
    ],
)
def test_with_contents_needs_one_block_in_order(text: str) -> None:
    with pytest.raises(NotesError, match="one contents block"):
        notes.with_contents(text)


@pytest.mark.parametrize(
    ("heading", "anchor"),
    [
        ("`gco upgrade --in-place` no longer stops", "gco-upgrade---in-place-no-longer-stops"),
        ("Kueue's controller is not preempted", "kueues-controller-is-not-preempted"),
        (
            "[Linked](https://example.invalid) <b>bold</b> *star* _under_ score",
            "linked-bold-star-under-score",
        ),
        ("v9.13.0", "v9130"),
        ("`mission_memory.dimensions` is retired", "mission_memorydimensions-is-retired"),
    ],
)
def test_github_slug(heading: str, anchor: str) -> None:
    assert notes.github_slug(heading) == anchor


def test_release_key_sorts_in_release_order() -> None:
    assert sorted(["1.10.0", "1.9.2", "2.0.0", "1.9.10"], key=notes.release_key) == [
        "1.9.2",
        "1.9.10",
        "1.10.0",
        "2.0.0",
    ]
