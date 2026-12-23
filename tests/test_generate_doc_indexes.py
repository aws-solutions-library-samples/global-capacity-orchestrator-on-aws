"""`scripts/generate_doc_indexes.py`, which renders the test index in
`tests/README.md` from the module docstrings and `tests/categories.toml`, the
`@test` counts in `tests/BATS/README.md`, the MCP tool counts the docs quote,
the file tables of the package READMEs and the upgrade guides' contents
lists, in `--check` and `--write` mode.

Every target runs against a synthetic checkout under ``tmp_path``: category
parsing and every validation error, name-over-pattern assignment and its
failure modes (a module with no category, two matching patterns, a stale or
repeated name, an empty category), first-paragraph extraction and pipe
escaping, the generated block's replacement, BATS row and total rewriting, the
MCP count sentences and the Files-table counts against a faked enumeration
subprocess, a package README's file table (the subdirectory and module rows,
rebased links, and every reason a table cannot be built), the upgrade
guides' contents lists (every guide rendered, a guide without the markers
named), the script run as a file from a checkout's root, and the command
line's check and write modes, exit codes and messages. The real checkout's
indexes are checked by ``tests/test_docs_coverage.py`` and
``tests/test_mcp_tool_count_docs.py``.
"""

from __future__ import annotations

import json
import runpy
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from scripts import generate_doc_indexes as gdi
from scripts import upgrade_notes


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _module(root: Path, name: str, docstring: str | None) -> None:
    body = "" if docstring is None else f'"""{docstring}"""\n'
    _write(root / "tests" / name, body + "VALUE = 1\n")


_CATEGORIES = """\
[[category]]
title = "Alpha Tests"
intro = '''
Alpha intro.
'''
modules = ["test_alpha_*.py", "test_zeta.py"]

[[category]]
title = "Helpers"
level = 4
header = ["Helper", "Purpose"]
modules = ["_*.py"]
"""

_README = f"""\
# Tests

## Index

{gdi.TESTS_INDEX_BEGIN}
stale
{gdi.TESTS_INDEX_END}

## After
"""


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    """A checkout with two categories, three test modules and a helper."""
    _write(tmp_path / gdi.CATEGORIES_FILE, _CATEGORIES)
    _write(tmp_path / gdi.TESTS_README, _README)
    _module(tmp_path, "test_alpha_one.py", "First alpha.\n\nMore detail.")
    _module(tmp_path, "test_alpha_Two.py", "Second | alpha \\\\| kept.")
    _module(tmp_path, "test_zeta.py", "Zeta,\n   wrapped\n   over lines.\n  \nNext.")
    _module(tmp_path, "_helper.py", "A helper.")
    return tmp_path


# ─── shared helpers ──────────────────────────────────────────────────────────


def test_command_names_the_mode_and_targets() -> None:
    assert gdi.command("check") == "python scripts/generate_doc_indexes.py --check"
    assert gdi.command("write", ["tests-index", "bats-index"]) == (
        "python scripts/generate_doc_indexes.py --write tests-index bats-index"
    )


def test_replace_block_swaps_the_block_and_keeps_the_rest() -> None:
    text = "head\n<B>\nold\n<E>\ntail\n"
    assert gdi.replace_block(text, "<B>", "<E>", "<B>\nnew\n<E>", "f.md") == (
        "head\n<B>\nnew\n<E>\ntail\n"
    )


@pytest.mark.parametrize(
    "text",
    ["no markers", "<B> only", "<E> then <B>", "<B> <B> <E>", "<B> <E> <E>"],
    ids=["none", "no-end", "reversed", "two-begins", "two-ends"],
)
def test_replace_block_refuses_anything_but_one_ordered_block(text: str) -> None:
    with pytest.raises(gdi.DocIndexError, match=r"f\.md must hold exactly one generated block"):
        gdi.replace_block(text, "<B>", "<E>", "x", "f.md")


# ─── tests-index: categories ─────────────────────────────────────────────────


def test_load_categories_reads_every_key(checkout: Path) -> None:
    alpha, helpers = gdi.load_categories(checkout / gdi.CATEGORIES_FILE)
    assert alpha == gdi.Category(
        "Alpha Tests", ("test_alpha_*.py", "test_zeta.py"), intro="Alpha intro."
    )
    assert alpha.names == ("test_zeta.py",)
    assert alpha.patterns == ("test_alpha_*.py",)
    assert (helpers.level, helpers.header, helpers.intro) == (4, ("Helper", "Purpose"), "")


@pytest.mark.parametrize(
    ("toml", "message"),
    [
        ("this is = not toml", "is not valid TOML"),
        ('title = "x"', r"must hold \[\[category\]\] tables and nothing else"),
        ("category = []", r"must hold \[\[category\]\] tables"),
        ('category = "x"', r"must hold \[\[category\]\] tables"),
        ('other = 1\n[[category]]\ntitle = "A"\nmodules = ["a.py"]', r"\[\[category\]\] tables"),
        ("category = [1]", "category 1: expected a table with a title and modules"),
        ('[[category]]\ntitle = "A"\nmodules = ["a.py"]\ncolour = 1', r"unknown keys \['colour'\]"),
        ('[[category]]\nmodules = ["a.py"]', "title must be a non-empty string"),
        ('[[category]]\ntitle = " "\nmodules = ["a.py"]', "title must be a non-empty string"),
        ('[[category]]\ntitle = "A"', r"\(A\): modules must be a non-empty list"),
        ('[[category]]\ntitle = "A"\nmodules = []', "modules must be a non-empty list"),
        ('[[category]]\ntitle = "A"\nmodules = ["a.py", 2]', "modules must be a non-empty list"),
        ('[[category]]\ntitle = "A"\nmodules = [""]', "modules must be a non-empty list"),
        ('[[category]]\ntitle = "A"\nmodules = ["a.py"]\nlevel = 2', "level must be 3 or 4"),
        ('[[category]]\ntitle = "A"\nmodules = ["a.py"]\nlevel = true', "level must be 3 or 4"),
        ('[[category]]\ntitle = "A"\nmodules = ["a.py"]\nheader = ["One"]', "two column titles"),
        ('[[category]]\ntitle = "A"\nmodules = ["a.py"]\nheader = "One"', "two column titles"),
        ('[[category]]\ntitle = "A"\nmodules = ["a.py"]\nintro = 3', "intro must be a string"),
        (
            '[[category]]\ntitle = "A"\nmodules = ["a.py"]\n[[category]]\ntitle = "A"\nmodules = ["b.py"]',
            r"titles must be unique; repeated: \['A'\]",
        ),
    ],
)
def test_load_categories_rejects_malformed_files(tmp_path: Path, toml: str, message: str) -> None:
    path = _write(tmp_path / "categories.toml", toml + "\n")
    with pytest.raises(gdi.DocIndexError, match=message):
        gdi.load_categories(path, "categories.toml")


def test_load_categories_reports_a_missing_file(tmp_path: Path) -> None:
    with pytest.raises(gdi.DocIndexError, match=r"tests/categories\.toml is missing"):
        gdi.load_categories(tmp_path / "absent.toml")


def _categories(*specs: tuple[str, tuple[str, ...]]) -> list[gdi.Category]:
    return [gdi.Category(title, modules) for title, modules in specs]


def test_assign_prefers_names_then_the_one_matching_pattern_and_sorts() -> None:
    categories = _categories(
        ("A", ("test_a_*.py", "test_b_special.py")),
        ("B", ("test_b_*.py",)),
    )
    members = gdi.assign(
        ["test_b_x.py", "test_a_Z.py", "test_b_special.py", "test_a_y.py"], categories
    )
    assert members == {
        "A": ["test_a_y.py", "test_a_Z.py", "test_b_special.py"],
        "B": ["test_b_x.py"],
    }


def test_assign_lists_every_problem_with_the_fix() -> None:
    categories = _categories(
        ("A", ("test_dup.py", "test_gone.py", "test_*.py")),
        ("B", ("test_dup.py", "test_?mbiguous.py")),
        ("C", ("test_never_*.py",)),
    )
    with pytest.raises(gdi.DocIndexError) as error:
        gdi.assign(["test_dup.py", "test_ambiguous.py", "helper.py"], categories)
    message = str(error.value)
    assert "test_dup.py is listed under both 'A' and 'B'" in message
    assert "test_gone.py is listed under 'A' but tests/test_gone.py does not exist" in message
    assert "tests/test_ambiguous.py matches the patterns of ['A', 'B']" in message
    assert "tests/helper.py has no category; add its name to one" in message
    assert "category 'C' has no modules" in message
    assert message.endswith("\nEdit tests/categories.toml.")


# ─── tests-index: docstrings and rendering ───────────────────────────────────


def test_first_paragraph_joins_lines_and_stops_at_a_blank_line() -> None:
    assert gdi.first_paragraph("\n  One\n  two  three.\n \t\nRest.") == "One two three."
    assert gdi.first_paragraph("") == ""


def test_module_summary_reads_the_docstring(tmp_path: Path) -> None:
    path = _write(tmp_path / "m.py", '"""Summary\nline.\n\nBody."""\n')
    assert gdi.module_summary(path, "tests/m.py") == "Summary line."


@pytest.mark.parametrize("source", ["VALUE = 1\n", '""" """\n', "# comment only\n"])
def test_module_summary_requires_a_docstring(tmp_path: Path, source: str) -> None:
    path = _write(tmp_path / "m.py", source)
    with pytest.raises(gdi.DocIndexError, match=r"tests/m\.py has no module docstring"):
        gdi.module_summary(path, "tests/m.py")


def test_module_summary_reports_a_syntax_error(tmp_path: Path) -> None:
    path = _write(tmp_path / "m.py", '"""Doc."""\ndef broken(:\n')
    with pytest.raises(gdi.DocIndexError, match=r"tests/m\.py does not parse: .* \(line 2\)"):
        gdi.module_summary(path, "tests/m.py")


def test_render_tests_index_writes_headings_intros_and_escaped_rows() -> None:
    categories = [
        gdi.Category("Alpha", ("x",), intro="Intro text."),
        gdi.Category("Helpers", ("x",), level=4, header=("Helper", "Purpose")),
    ]
    block = gdi.render_tests_index(
        categories,
        {"Alpha": ["test_a.py"], "Helpers": ["_h.py"]},
        {"test_a.py": "a | b \\| c", "_h.py": "Help for :mod:`x` and :py:func:`y`, not a:`z`."},
    )
    assert block == "\n".join(
        [
            gdi.TESTS_INDEX_BEGIN,
            "",
            "### Alpha",
            "",
            "Intro text.",
            "",
            "| File | Description |",
            "|------|-------------|",
            "| `test_a.py` | a \\| b \\| c |",
            "",
            "#### Helpers",
            "",
            "| Helper | Purpose |",
            "|--------|---------|",
            "| `_h.py` | Help for `x` and `y`, not a:`z`. |",
            "",
            gdi.TESTS_INDEX_END,
        ]
    )


def test_tests_index_rebuilds_only_the_generated_block(checkout: Path) -> None:
    [rendered] = gdi.tests_index(checkout)
    assert rendered.path == gdi.TESTS_README
    head, _, rest = rendered.text.partition(gdi.TESTS_INDEX_BEGIN)
    block, _, tail = rest.partition(gdi.TESTS_INDEX_END)
    assert head == "# Tests\n\n## Index\n\n"
    assert tail == "\n\n## After\n"
    assert block.splitlines()[2:] == [
        "### Alpha Tests",
        "",
        "Alpha intro.",
        "",
        "| File | Description |",
        "|------|-------------|",
        "| `test_alpha_one.py` | First alpha. |",
        "| `test_alpha_Two.py` | Second \\| alpha \\| kept. |",
        "| `test_zeta.py` | Zeta, wrapped over lines. |",
        "",
        "#### Helpers",
        "",
        "| Helper | Purpose |",
        "|--------|---------|",
        "| `_helper.py` | A helper. |",
        "",
    ]


def test_tests_index_collects_every_docstring_problem(checkout: Path) -> None:
    _module(checkout, "test_alpha_three.py", None)
    _write(checkout / "tests" / "_broken.py", "def broken(:\n")
    with pytest.raises(gdi.DocIndexError) as error:
        gdi.tests_index(checkout)
    message = str(error.value)
    assert "tests/_broken.py does not parse" in message
    assert "tests/test_alpha_three.py has no module docstring" in message
    assert message.endswith("Then run: python scripts/generate_doc_indexes.py --write tests-index")


def test_tests_index_reports_a_missing_docstring_and_category_together(checkout: Path) -> None:
    """A new module that lacks both learns about both from one run."""
    _module(checkout, "test_new.py", None)
    with pytest.raises(gdi.DocIndexError) as error:
        gdi.tests_index(checkout)
    assert str(error.value).splitlines() == [
        "tests/test_new.py has no module docstring; give it one whose first paragraph says "
        "what the module tests",
        "tests/categories.toml does not place every test module:",
        "  tests/test_new.py has no category; add its name to one",
        "Edit tests/categories.toml.",
        "Then run: python scripts/generate_doc_indexes.py --write tests-index",
    ]


def test_tests_index_requires_the_markers(checkout: Path) -> None:
    _write(checkout / gdi.TESTS_README, "# Tests\n")
    with pytest.raises(gdi.DocIndexError, match=r"tests/README\.md must hold exactly one"):
        gdi.tests_index(checkout)


# ─── bats-index ──────────────────────────────────────────────────────────────

_BATS_README = """\
# BATS

| Test File | Script Under Test | Tests | What It Covers |
|---|---|---|---|
| `test_one.bats` | `a.sh` \\| `b.sh` | 99 | One. |
| `test_two.bats` | `c.sh` | ? | Two | with a pipe. |

Total: **1 tests** across 9 files.
"""


@pytest.fixture
def bats(tmp_path: Path) -> Path:
    _write(tmp_path / gdi.BATS_DIR / "test_one.bats", '@test "a" {\n}\n@test "b" {\n}\n  @test x\n')
    _write(tmp_path / gdi.BATS_DIR / "test_two.bats", '@test "c" {\n}\n# @test "not a test"\n')
    _write(tmp_path / gdi.BATS_README, _BATS_README)
    return tmp_path


def test_bats_counts_count_column_one_declarations(bats: Path) -> None:
    assert gdi.bats_counts(bats) == {"test_one.bats": 2, "test_two.bats": 1}


def test_bats_index_rewrites_each_count_and_the_total(bats: Path) -> None:
    [rendered] = gdi.bats_index(bats)
    assert rendered.path == gdi.BATS_README
    assert rendered.text == (
        _BATS_README.replace("| 99 |", "| 2 |")
        .replace("| ? |", "| 1 |")
        .replace("**1 tests** across 9 files", "**3 tests** across 2 files")
    )


def test_bats_index_needs_suites(tmp_path: Path) -> None:
    _write(tmp_path / gdi.BATS_README, _BATS_README)
    with pytest.raises(gdi.DocIndexError, match=r"there are no \.bats suites under tests/BATS"):
        gdi.bats_index(tmp_path)


def test_bats_index_reports_rows_suites_and_totals_that_do_not_line_up(bats: Path) -> None:
    (bats / gdi.BATS_DIR / "test_two.bats").unlink()
    _write(bats / gdi.BATS_DIR / "test_three.bats", '@test "x" {\n}\n')
    readme = bats / gdi.BATS_README
    readme.write_text(readme.read_text(encoding="utf-8") + "Total: **2 tests** across 1 files.\n")
    with pytest.raises(gdi.DocIndexError) as error:
        gdi.bats_index(bats)
    assert str(error.value).splitlines() == [
        "tests/BATS/README.md has a row for test_two.bats, which does not exist",
        "tests/BATS/test_three.bats has no row in the What's Tested table of tests/BATS/README.md",
        "tests/BATS/README.md must hold one 'Total: **N tests** across M files.' line",
    ]


# ─── mcp-counts ──────────────────────────────────────────────────────────────


def _completed(returncode: int = 0, stdout: str = "", stderr: str = "") -> Any:
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def test_mcp_tool_modules_lists_tools_in_a_clean_interpreter(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[dict[str, Any]] = []

    def fake_run(argv: list[str], **kwargs: Any) -> Any:
        calls.append({"argv": argv, **kwargs})
        listed = {"tool_a": "tools.jobs", "tool_b": "gco_mcp.tools.jobs", "tool_c": "costs"}
        return _completed(stdout="warning on stdout\n" + json.dumps(listed) + "\n")

    monkeypatch.setenv("GCO_ENABLE_SWARM", "true")
    monkeypatch.setenv("GCO_OTHER", "kept")
    monkeypatch.setattr(subprocess, "run", fake_run)
    default = gdi.mcp_tool_modules(tmp_path, all_flags=False)
    every = gdi.mcp_tool_modules(tmp_path, all_flags=True)
    assert default == every == {"tool_a": "jobs.py", "tool_b": "jobs.py", "tool_c": "costs.py"}
    first, second = calls
    assert first["argv"][:2] == [sys.executable, "-c"]
    assert "from gco_mcp import run_mcp" in first["argv"][2]
    assert first["cwd"] == tmp_path and first["check"] is False
    assert not any(key.startswith("GCO_ENABLE_") for key in first["env"])
    assert first["env"]["GCO_OTHER"] == "kept"
    assert {k for k in second["env"] if k.startswith("GCO_ENABLE_")} == {"GCO_ENABLE_ALL_TOOLS"}


@pytest.mark.parametrize(
    ("result", "message"),
    [
        (_completed(1, "", "Traceback: boom"), "Traceback: boom"),
        (_completed(3, "", ""), "exit code 3"),
        (_completed(0, "  \n", ""), "exit code 0"),
        (_completed(0, "not json", ""), "Expecting value"),
        (_completed(0, "[1, 2]", ""), "expected a JSON object, got '"),
    ],
    ids=["stderr", "exit-code", "no-output", "bad-json", "not-an-object"],
)
def test_mcp_tool_modules_reports_a_failed_listing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, result: Any, message: str
) -> None:
    monkeypatch.setattr(subprocess, "run", lambda *_args, **_kwargs: result)
    with pytest.raises(gdi.DocIndexError, match=f"could not list the MCP tools: .*{message}"):
        gdi.mcp_tool_modules(tmp_path, all_flags=False)


_TOOLS_README = """\
# MCP Tools

The server exposes 1 tools; with every flag enabled the
ceiling is 2.

## Files

| File | Tools | Description |
|------|-------|-------------|
| `costs.py` | 9 | `cost_summary` |
| `jobs.py` | 9 | `list_jobs`, `delete_job` (gated) |

## Tool Reference

| `jobs.py` | 9 | not the Files table |
"""


@pytest.fixture
def mcp_docs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The four count-bearing docs, and an enumeration of two modules."""
    _write(
        tmp_path / "README.md",
        "exposing 1 tools by default (up to 2 with feature flags)\n"
        "├── gco_mcp/   # (1 tools default, up to 2 with feature flags)\n",
    )
    _write(tmp_path / "QUICKSTART.md", "with 7 tools by default (up to 8 with all flags enabled)\n")
    _write(tmp_path / "gco_mcp/README.md", "exposes 1 tools by default (up to 2 with all flags)\n")
    _write(tmp_path / gdi.MCP_TOOLS_README, _TOOLS_README)
    default = {"list_jobs": "jobs.py", "cost_summary": "costs.py"}
    every = default | {"delete_job": "jobs.py"}
    monkeypatch.setattr(
        gdi, "mcp_tool_modules", lambda _root, *, all_flags: every if all_flags else default
    )
    return tmp_path


def test_mcp_counts_rewrites_every_sentence_and_the_files_table(mcp_docs: Path) -> None:
    rendered = {item.path: item.text for item in gdi.mcp_counts(mcp_docs)}
    assert rendered["README.md"] == (
        "exposing 2 tools by default (up to 3 with feature flags)\n"
        "├── gco_mcp/   # (2 tools default, up to 3 with feature flags)\n"
    )
    assert rendered["QUICKSTART.md"] == "with 2 tools by default (up to 3 with all flags enabled)\n"
    assert rendered["gco_mcp/README.md"] == "exposes 2 tools by default (up to 3 with all flags)\n"
    assert rendered[gdi.MCP_TOOLS_README] == (
        _TOOLS_README.replace("exposes 1 tools", "exposes 2 tools")
        .replace("ceiling is 2", "ceiling is 3")
        .replace("| `costs.py` | 9 |", "| `costs.py` | 1 |")
        .replace("| `jobs.py` | 9 | `list_jobs`", "| `jobs.py` | 2 | `list_jobs`")
    )


def test_mcp_counts_reports_reworded_sentences_and_files_rows(mcp_docs: Path) -> None:
    _write(mcp_docs / "QUICKSTART.md", "a reworded count\n")
    readme = mcp_docs / gdi.MCP_TOOLS_README
    readme.write_text(
        readme.read_text(encoding="utf-8").replace("| `costs.py` | 9 |", "| `gone.py` | 9 |"),
        encoding="utf-8",
    )
    with pytest.raises(gdi.DocIndexError) as error:
        gdi.mcp_counts(mcp_docs)
    lines = str(error.value).splitlines()
    assert lines[0].startswith("QUICKSTART.md no longer has a sentence matching ")
    assert lines[0].endswith(
        "restore it or update COUNT_SENTENCES in scripts/generate_doc_indexes.py"
    )
    assert lines[1:] == [
        "gco_mcp/tools/README.md lists gone.py in its Files table, but it registers no tools",
        "gco_mcp/tools/costs.py registers tools but has no row in the Files table of "
        "gco_mcp/tools/README.md",
    ]


def test_mcp_counts_needs_the_files_section(mcp_docs: Path) -> None:
    readme = mcp_docs / gdi.MCP_TOOLS_README
    text = readme.read_text(encoding="utf-8")
    readme.write_text(text.replace("## Files", "## Modules"), encoding="utf-8")
    with pytest.raises(
        gdi.DocIndexError, match=r"gco_mcp/tools/README\.md has no '## Files' section"
    ):
        gdi.mcp_counts(mcp_docs)


def test_mcp_counts_reads_a_files_table_that_ends_the_document(mcp_docs: Path) -> None:
    readme = mcp_docs / gdi.MCP_TOOLS_README
    text = readme.read_text(encoding="utf-8")
    readme.write_text(text.partition("\n\n## Tool Reference")[0] + "\n", encoding="utf-8")
    rendered = {item.path: item.text for item in gdi.mcp_counts(mcp_docs)}
    assert rendered[gdi.MCP_TOOLS_README].endswith(
        "| `jobs.py` | 2 | `list_jobs`, `delete_job` (gated) |\n"
    )


# ─── file-index ──────────────────────────────────────────────────────────────


def test_readme_summary_is_the_first_paragraph_under_the_title(tmp_path: Path) -> None:
    path = _write(
        tmp_path / "README.md",
        "<!-- a comment above the title -->\n"
        "# Title\n"
        "\n"
        "<!-- a generated-file notice -->\n"
        "First sentence.\n"
        "  Second sentence, with [a link](x.md).\n"
        "\n"
        "A second paragraph.\n",
    )
    assert gdi.readme_summary(path, "pkg/README.md") == (
        "First sentence. Second sentence, with [a link](x.md)."
    )


@pytest.mark.parametrize(
    "tail",
    ["## Next\n\nLater.\n", "<!-- ends the paragraph -->\nLater.\n", ""],
    ids=["a-heading", "a-comment", "the-end-of-the-file"],
)
def test_readme_summary_stops_at_whatever_ends_the_paragraph(tmp_path: Path, tail: str) -> None:
    path = _write(tmp_path / "README.md", f"# Title\nOnly paragraph.\n{tail}")
    assert gdi.readme_summary(path, "pkg/README.md") == "Only paragraph."


@pytest.mark.parametrize(
    "text",
    ["# Title\n\n## Section\n\nUnder a section.\n", "No title, only prose.\n", "# Title\n"],
    ids=["a-section-first", "no-title", "nothing-under-the-title"],
)
def test_readme_summary_requires_a_paragraph_under_the_title(tmp_path: Path, text: str) -> None:
    path = _write(tmp_path / "README.md", text)
    with pytest.raises(
        gdi.DocIndexError,
        match=r"pkg/sub/README\.md has no paragraph under its title; start it with one",
    ):
        gdi.readme_summary(path, "pkg/sub/README.md")


def test_rebased_links_prefix_only_the_targets_relative_to_the_readme() -> None:
    text = (
        "[up](../app.py) [down](deeper/x.md#part) [anchor](#here) [root](/docs/a.md) "
        "[site](https://example.com/a) [mail](mailto:a@example.com)"
    )
    assert gdi._rebased_links(text, "sub") == (
        "[up](app.py) [down](sub/deeper/x.md#part) [anchor](#here) [root](/docs/a.md) "
        "[site](https://example.com/a) [mail](mailto:a@example.com)"
    )


def test_directory_entries_sorts_what_the_table_lists_and_skips_local_leftovers(
    tmp_path: Path,
) -> None:
    for name in ("zeta.py", "Alpha.py", "beta.py", "data.json", "notes.txt", "README.md"):
        _write(tmp_path / name, "")
    _write(tmp_path / "stale.pyc", "")
    _write(tmp_path / ".DS_Store", "")
    _write(tmp_path / "__pycache__" / "README.md", "")
    _write(tmp_path / "views" / "README.md", "")
    _write(tmp_path / ".config" / "README.md", "")
    _write(tmp_path / "undocumented" / "module.py", "")
    assert gdi._directory_entries(tmp_path) == (
        [".config", "views"],
        ["Alpha.py", "beta.py", "zeta.py"],
        ["data.json", "notes.txt"],
    )


def test_render_file_index_writes_one_table_with_escaped_cells() -> None:
    block = gdi.render_file_index(
        [("[`sub/`](sub/README.md)", "A | B."), ("`m.py`", "See :mod:`x`.")]
    )
    assert block == "\n".join(
        [
            gdi.FILE_INDEX_BEGIN,
            "",
            "| File | Description |",
            "|------|-------------|",
            "| [`sub/`](sub/README.md) | A \\| B. |",
            "| `m.py` | See `x`. |",
            "",
            gdi.FILE_INDEX_END,
        ]
    )


_PACKAGE_README = f"""\
# Package

What the package holds.

## Files

{gdi.FILE_INDEX_BEGIN}
stale
{gdi.FILE_INDEX_END}

`settings.toml` configures it.
"""


@pytest.fixture
def package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A checkout whose one indexed README describes two modules, a subpackage and a data file."""
    monkeypatch.setattr(gdi, "FILE_INDEX_READMES", ("pkg/README.md",))
    _write(tmp_path / "pkg/README.md", _PACKAGE_README)
    _write(tmp_path / "pkg/__init__.py", '"""The package."""\n')
    _write(tmp_path / "pkg/core.py", '"""The core,\nover two lines.\n\nDetail."""\n')
    _write(tmp_path / "pkg/settings.toml", "")
    _write(
        tmp_path / "pkg/views/README.md",
        "# Views\n\nOne module per page of [the package](../README.md#files).\n",
    )
    return tmp_path


def test_file_index_rebuilds_only_the_generated_block(package: Path) -> None:
    [rendered] = gdi.file_index(package)
    assert rendered.path == "pkg/README.md"
    head, _, rest = rendered.text.partition(gdi.FILE_INDEX_BEGIN)
    block, _, tail = rest.partition(gdi.FILE_INDEX_END)
    assert head == "# Package\n\nWhat the package holds.\n\n## Files\n\n"
    assert tail == "\n\n`settings.toml` configures it.\n"
    assert block.splitlines()[2:] == [
        "| File | Description |",
        "|------|-------------|",
        "| [`views/`](views/README.md) | One module per page of [the package](README.md#files). |",
        "| `__init__.py` | The package. |",
        "| `core.py` | The core, over two lines. |",
        "",
    ]


def test_file_index_lists_every_problem_of_a_readme(package: Path) -> None:
    _write(package / "pkg/empty.py", "VALUE = 1\n")
    _write(package / "pkg/broken.py", "def broken(:\n")
    _write(package / "pkg/assets/README.md", "# Assets\n")
    _write(package / "pkg/world.json", "{}")
    _write(package / "pkg/notes.txt", "")
    with pytest.raises(gdi.DocIndexError) as error:
        gdi.file_index(package)
    lines = str(error.value).splitlines()
    assert lines[1].startswith("pkg/broken.py does not parse: ") and lines[1].endswith("(line 1)")
    assert [*lines[:1], *lines[2:]] == [
        "pkg/assets/README.md has no paragraph under its title; start it with one that says "
        "what the directory holds",
        "pkg/empty.py has no module docstring; give it one whose first paragraph says what "
        "the module is for",
        "pkg/README.md does not describe notes.txt, world.json: its generated table lists "
        "Python modules and subdirectories that have a README, so name every other file, in "
        "backticks, in the README's own text",
        "Then run: python scripts/generate_doc_indexes.py --write file-index",
    ]


def test_file_index_does_not_count_a_name_inside_the_generated_block(package: Path) -> None:
    """Only the hand-written text describes a file; the table is rebuilt from scratch."""
    readme = package / "pkg/README.md"
    text = readme.read_text(encoding="utf-8")
    readme.write_text(
        text.replace("stale", "`settings.toml`").replace("`settings.toml` configures it.\n", ""),
        encoding="utf-8",
    )
    with pytest.raises(gdi.DocIndexError, match=r"pkg/README\.md does not describe settings\.toml"):
        gdi.file_index(package)


def test_file_index_reports_each_listed_readme_that_cannot_be_rendered(
    package: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        gdi, "FILE_INDEX_READMES", ("pkg/README.md", "gone/README.md", "bare/README.md")
    )
    _write(package / "bare/README.md", "# Bare\n\nNo markers.\n")
    with pytest.raises(gdi.DocIndexError) as error:
        gdi.file_index(package)
    lines = str(error.value).splitlines()
    assert lines[0] == (
        "gone/README.md is missing; write it, or drop it from FILE_INDEX_READMES in "
        "scripts/generate_doc_indexes.py"
    )
    assert lines[1].startswith("bare/README.md must hold exactly one generated block, from ")
    assert len(lines) == 3


def test_every_indexed_readme_is_a_readme_listed_once() -> None:
    assert len(set(gdi.FILE_INDEX_READMES)) == len(gdi.FILE_INDEX_READMES)
    assert all(name.endswith("/README.md") for name in gdi.FILE_INDEX_READMES)
    assert list(gdi.FILE_INDEX_READMES) == sorted(gdi.FILE_INDEX_READMES)


# ─── upgrade-notes ───────────────────────────────────────────────────────────


def _guide(contents: str) -> str:
    return "\n".join(
        [
            "# Guide",
            "",
            "## Table of Contents",
            "",
            upgrade_notes.CONTENTS_BEGIN,
            *contents.splitlines(),
            upgrade_notes.CONTENTS_END,
            "",
            "## Release notes for running deployments",
            "",
            "### v1.0.0",
            "",
        ]
    )


def test_upgrade_guides_renders_each_guide_with_its_contents_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gdi, "UPGRADE_GUIDES", ("docs/A.md", "docs/B.md"))
    _write(tmp_path / "docs" / "A.md", _guide("- stale"))
    _write(tmp_path / "docs" / "B.md", _guide(""))
    current = _guide(
        "\n- [Release notes for running deployments](#release-notes-for-running-deployments)"
        "\n  - [v1.0.0](#v100)\n\n"
    )

    assert gdi.upgrade_guides(tmp_path) == [
        gdi.Rendered("docs/A.md", current),
        gdi.Rendered("docs/B.md", current),
    ]


def test_upgrade_guides_names_every_guide_it_cannot_render(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gdi, "UPGRADE_GUIDES", ("docs/A.md", "docs/B.md"))
    _write(tmp_path / "docs" / "A.md", "# No markers\n")
    _write(tmp_path / "docs" / "B.md", _guide(""))

    with pytest.raises(gdi.DocIndexError) as raised:
        gdi.upgrade_guides(tmp_path)

    assert str(raised.value).startswith("docs/A.md: the guide must hold one contents block")
    assert "docs/B.md" not in str(raised.value)


def test_the_upgrade_guides_are_the_shipped_guides() -> None:
    assert all((gdi.REPO_ROOT / guide).is_file() for guide in gdi.UPGRADE_GUIDES)
    assert gdi.UPGRADE_GUIDES[0] == "docs/UPGRADING.md"


def test_the_script_run_from_the_checkout_imports_this_checkouts_notes_module(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``python scripts/generate_doc_indexes.py`` puts the checkout's root first on sys.path."""
    monkeypatch.setattr(sys, "path", list(sys.path))
    script = gdi.REPO_ROOT / "scripts" / "generate_doc_indexes.py"

    namespace = runpy.run_path(str(script), run_name="generate_doc_indexes_as_a_script")

    assert sys.path[0] == str(gdi.REPO_ROOT)
    assert namespace["upgrade_notes"] is upgrade_notes


# ─── command line ────────────────────────────────────────────────────────────


@pytest.fixture
def fake_targets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the command line at ``tmp_path`` with one current, one stale and one broken target."""
    _write(tmp_path / "current.md", "same\n")
    _write(tmp_path / "stale.md", "old\n")

    def broken(_root: Path) -> list[gdi.Rendered]:
        raise gdi.DocIndexError("cannot render")

    monkeypatch.setattr(gdi, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(
        gdi,
        "TARGETS",
        {
            "current": lambda _root: [gdi.Rendered("current.md", "same\n")],
            "stale": lambda _root: [gdi.Rendered("stale.md", "new\n")],
            "broken": broken,
        },
    )
    return tmp_path


def test_render_collects_the_errors_of_failing_targets(fake_targets: Path) -> None:
    rendered, errors = gdi.render(fake_targets, ["current", "broken"])
    assert rendered == [gdi.Rendered("current.md", "same\n")]
    assert errors == ["broken: cannot render"]


def test_stale_diff_is_a_short_unified_diff() -> None:
    item = gdi.Rendered("doc.md", "".join(f"new {n}\n" for n in range(30)))
    current = "".join(f"old {n}\n" for n in range(30))
    short = gdi.stale_diff(current, item, limit=5).splitlines()
    assert short[:3] == ["--- a/doc.md", "+++ b/doc.md", "@@ -1,30 +1,30 @@"]
    assert short[-1] == "... 58 more diff lines"
    assert len(short) == 6
    assert gdi.stale_diff("a\n", gdi.Rendered("doc.md", "b\n")).splitlines()[-2:] == ["-a", "+b"]


def test_check_reports_stale_files_and_errors(fake_targets: Path) -> None:
    problems = gdi.check(fake_targets, ["current", "stale", "broken"])
    assert problems[0] == "broken: cannot render"
    assert problems[1].startswith("stale.md is stale:\n--- a/stale.md\n+++ b/stale.md\n")
    assert len(problems) == 2
    assert gdi.check(fake_targets, ["current"]) == []


def test_main_check_passes_when_current(
    fake_targets: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert gdi.main(["--check", "current", "current"]) == 0
    assert capsys.readouterr().out == "Up to date: current\n"


def test_main_check_fails_with_the_diff_and_the_command(
    fake_targets: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert gdi.main(["--check", "stale"]) == 1
    err = capsys.readouterr().err
    assert "stale.md is stale:" in err and "-old" in err and "+new" in err
    assert err.endswith("To regenerate: python scripts/generate_doc_indexes.py --write stale\n")
    assert (fake_targets / "stale.md").read_text(encoding="utf-8") == "old\n"


def test_main_check_without_targets_runs_them_all(
    fake_targets: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert gdi.main(["--check"]) == 1
    err = capsys.readouterr().err
    assert "broken: cannot render" in err
    assert err.endswith("To regenerate: python scripts/generate_doc_indexes.py --write\n")


def test_main_write_rewrites_stale_files_and_reports_each(
    fake_targets: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert gdi.main(["--write", "current", "stale"]) == 0
    assert capsys.readouterr().out == "current.md: unchanged\nstale.md: written\n"
    assert (fake_targets / "stale.md").read_text(encoding="utf-8") == "new\n"


def test_main_write_fails_on_a_target_error(
    fake_targets: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert gdi.main(["--write", "broken", "stale"]) == 1
    captured = capsys.readouterr()
    assert captured.out == "stale.md: written\n"
    assert captured.err == "error: broken: cannot render\n"


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["--check", "nope"], "unknown targets ['nope']"),
        (["stale"], "one of the arguments --check --write is required"),
        (["--check", "--write"], "not allowed with argument"),
    ],
)
def test_main_rejects_bad_arguments(
    fake_targets: Path, capsys: pytest.CaptureFixture[str], argv: list[str], message: str
) -> None:
    with pytest.raises(SystemExit) as exit_info:
        gdi.main(argv)
    assert exit_info.value.code == 2
    assert message in capsys.readouterr().err
