"""Every directory documents itself: each tracked directory has a `README.md`,
and each README has a `## Table of Contents` that lists every one of its `##`
sections. `.github/` is the one directory whose README has another name
(`.github/AUTOMATION.md`), because GitHub shows a `README.md` there in place of
the repository's front page; that document is held to the same rule, and a
`.github/README.md` fails. A README whose file table is generated
(`BEGIN FILE INDEX` markers) must be registered in
`scripts/generate_doc_indexes.py`, or its table would never be rebuilt.

The directories come from ``git ls-files``, so build output, caches and
virtual environments are never asked for a README. Headings are read the way
``tests/test_markdown_links.py`` reads them (ATX headings outside fenced code,
anchors by GitHub's slug rules, repeated headings numbered), so the two guards
agree on what a section and its anchor are; that guard already proves every
table-of-contents link resolves, and this one proves no section is left out.

Each failure lists every offender with the fix, and each scan asserts a sanity
floor on what it found, so an empty listing fails instead of passing.
"""

from __future__ import annotations

import posixpath
import re
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from scripts import generate_doc_indexes
from tests.test_markdown_links import _FENCE, _HEADING, github_slug

PROJECT_ROOT = Path(__file__).resolve().parent.parent
README = "README.md"

#: Directories whose README has another name: the document, and why. The
#: document is held to the README rules, and the directory may hold no README.
STAND_INS: dict[str, tuple[str, str]] = {
    ".github": (
        ".github/AUTOMATION.md",
        "GitHub shows a README.md in .github/ in place of the repository's root README, so "
        "the directory's README is named AUTOMATION.md",
    ),
}

_TOC_TITLE = "table of contents"
_FRAGMENT_LINK = re.compile(r"\]\(#([^)\s]+)\)")


@dataclass(frozen=True)
class Heading:
    """One ATX heading: its line (from 0), level, text and GitHub anchor."""

    line: int
    level: int
    text: str
    anchor: str


def tracked_files() -> list[str]:
    """Every tracked path, relative to the repository root."""
    result = subprocess.run(
        ["git", "ls-files", "-z"], cwd=PROJECT_ROOT, check=True, capture_output=True
    )
    return [raw.decode() for raw in result.stdout.split(b"\0") if raw]


def directories_of(files: Iterable[str]) -> list[str]:
    """Every directory that holds one of ``files`` at any depth; the root is ``""``."""
    found = {""}
    for name in files:
        found.update(parent.as_posix() for parent in PurePosixPath(name).parents if parent.parts)
    return sorted(found)


def headings(text: str) -> list[Heading]:
    """Every heading of a Markdown document outside fenced code, in order."""
    found: list[Heading] = []
    seen: dict[str, int] = {}
    fence: str | None = None
    for number, line in enumerate(text.split("\n")):
        opener = _FENCE.match(line)
        if fence is None and opener:
            fence = opener.group(1)
            continue
        if fence is not None:
            if opener and opener.group(1)[0] == fence[0] and len(opener.group(1)) >= len(fence):
                fence = None
            continue
        match = _HEADING.match(line)
        if match is None:
            continue
        slug = github_slug(match.group("text"))
        count = seen.get(slug, 0)
        seen[slug] = count + 1
        found.append(
            Heading(
                line=number,
                level=len(match.group(1)),
                text=match.group("text"),
                anchor=slug if count == 0 else f"{slug}-{count}",
            )
        )
    return found


def toc_problems(text: str) -> list[str]:
    """What is wrong with a document's table of contents; empty when it is complete."""
    found = headings(text)
    tocs = [item for item in found if item.level == 2 and item.text.lower() == _TOC_TITLE]
    if len(tocs) != 1:
        return [f"has {len(tocs)} '## Table of Contents' sections; it needs exactly one"]
    toc = tocs[0]
    lines = text.split("\n")
    end = next((item.line for item in found if item.line > toc.line), len(lines))
    linked = set(_FRAGMENT_LINK.findall("\n".join(lines[toc.line + 1 : end])))
    return [
        f"its table of contents does not list '## {item.text}'; add "
        f"'- [{item.text}](#{item.anchor})'"
        for item in found
        if item.level == 2 and item is not toc and item.anchor not in linked
    ]


def _fail(problems: list[str], summary: str) -> None:
    assert not problems, f"{summary}\n  " + "\n  ".join(problems)


def test_every_directory_has_a_readme() -> None:
    files = set(tracked_files())
    directories = directories_of(files)
    assert len(directories) > 100, f"sanity floor: only {len(directories)} tracked directories"
    missing = [
        f"{directory or '.'}/"
        for directory in directories
        if directory not in STAND_INS and posixpath.join(directory, README) not in files
    ]
    _fail(
        missing,
        "These directories have no README.md. Add one that says what the directory holds, "
        "with a '## Table of Contents':",
    )


def test_a_directory_whose_readme_has_another_name_has_no_readme() -> None:
    files = set(tracked_files())
    problems: list[str] = []
    for directory, (document, reason) in STAND_INS.items():
        if document not in files:
            problems.append(f"{document} is missing ({reason})")
        if posixpath.join(directory, README) in files:
            problems.append(f"{directory}/{README} exists, but {reason}; put its text there")
    _fail(problems, "A directory whose README has another name is out of step:")


def test_every_readme_has_a_table_of_contents_that_lists_its_sections() -> None:
    files = tracked_files()
    documents = sorted(
        {name for name in files if PurePosixPath(name).name == README}
        | {document for document, _reason in STAND_INS.values()}
    )
    assert len(documents) > 100, f"sanity floor: only {len(documents)} READMEs"
    problems = [
        f"{name} {problem}"
        for name in documents
        if (PROJECT_ROOT / name).is_file()
        for problem in toc_problems((PROJECT_ROOT / name).read_text(encoding="utf-8"))
    ]
    _fail(problems, "A README's table of contents lists every '##' section of the file:")


def test_every_readme_with_a_generated_file_table_is_registered() -> None:
    marked = sorted(
        name
        for name in tracked_files()
        if PurePosixPath(name).name == README
        and (PROJECT_ROOT / name).is_file()
        and generate_doc_indexes.FILE_INDEX_BEGIN
        in (PROJECT_ROOT / name).read_text(encoding="utf-8")
    )
    assert marked == sorted(generate_doc_indexes.FILE_INDEX_READMES), (
        "FILE_INDEX_READMES in scripts/generate_doc_indexes.py must name exactly the READMEs "
        "that carry the BEGIN FILE INDEX marker; a table it does not name is never rebuilt"
    )


# ─── the guard's own rules ───────────────────────────────────────────────────


def test_directories_of_names_every_level_and_the_root() -> None:
    assert directories_of(["a/b/c.md", "a/d.md", "e.md"]) == ["", "a", "a/b"]
    assert directories_of([]) == [""]


def test_headings_skip_fenced_code_and_number_repeated_anchors() -> None:
    text = (
        "# Title\n\n## `gco` Usage\n\n```bash\n# not a heading\n## nor this\n```\n\n"
        "### Notes\n\n~~~text\n## nor this\n~~~\n\n## Notes\n"
    )
    assert [(item.level, item.text, item.anchor) for item in headings(text)] == [
        (1, "Title", "title"),
        (2, "`gco` Usage", "gco-usage"),
        (3, "Notes", "notes"),
        (2, "Notes", "notes-1"),
    ]
    assert [item.line for item in headings(text)] == [0, 2, 9, 15]


def test_a_complete_table_of_contents_has_no_problems() -> None:
    text = (
        "# Title\n\nIntro.\n\n## Table of contents\n\n- [One](#one)\n  - [Deeper](#deeper)\n"
        "- [Two & Three](#two--three)\n\n## One\n\n### Deeper\n\n## Two & Three\n"
    )
    assert toc_problems(text) == []


def test_a_section_missing_from_the_table_of_contents_is_named_with_its_entry() -> None:
    text = "# T\n\n## Table of Contents\n\n- [One](#one)\n\n## One\n\n## Two `x`\n\n[One](#two-x)\n"
    assert toc_problems(text) == [
        "its table of contents does not list '## Two `x`'; add '- [Two `x`](#two-x)'"
    ]


def test_a_readme_needs_exactly_one_table_of_contents() -> None:
    assert toc_problems("# T\n\n## One\n") == [
        "has 0 '## Table of Contents' sections; it needs exactly one"
    ]
    twice = "## Table of Contents\n\n## Table of Contents\n"
    assert toc_problems(twice) == ["has 2 '## Table of Contents' sections; it needs exactly one"]
    assert toc_problems("### Table of Contents\n") == [
        "has 0 '## Table of Contents' sections; it needs exactly one"
    ]
