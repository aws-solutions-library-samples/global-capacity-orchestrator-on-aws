"""Tests for ``scripts/generate_cli_reference.py`` and the docs/CLI.md blocks it owns.

Against the real ``gco`` Click tree: docs/CLI.md is current (the failure names
the command that regenerates it), the output does not change with the home
directory, the AWS Region, the terminal width or ``GCO_*`` settings, every
option ``--help`` shows has help text, and help text that states a default
states the option's real default. Against small stand-in Click trees: the
Markdown escaping, slugs and anchors, usage lines, every kind of option detail
(required, deprecated, metavar, choices, ranges, defaults, repeatable,
environment variables), command summaries, group command lists, marker
parsing and its error reports, and both ``--check`` and ``--write``.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import click
import pytest

from scripts import generate_cli_reference as gen

REPO_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# The real reference
# ---------------------------------------------------------------------------


def test_cli_reference_is_current(capsys: pytest.CaptureFixture[str]) -> None:
    code = gen.main(["--check"])
    captured = capsys.readouterr()
    assert code == 0, (
        f"docs/CLI.md is out of date with the Click definitions in cli/. Run:\n"
        f"    {gen.WRITE_COMMAND}\n\n{captured.out}{captured.err}"
    )


def test_generation_ignores_the_environment(tmp_path: Path) -> None:
    """A different home, Region, terminal width and GCO_* config produce the same blocks."""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("AWS_", "GCO_")) and key not in ("COLUMNS", "LINES")
    }
    env.update(
        HOME=str(tmp_path),
        AWS_REGION="ap-southeast-7",
        AWS_DEFAULT_REGION="ap-southeast-7",
        COLUMNS="37",
        GCO_DEFAULT_REGION="eu-north-1",
        GCO_REGIONAL_API="true",
        GCO_PROJECT_NAME="elsewhere",
        GCO_OUTPUT_FORMAT="yaml",
    )
    result = subprocess.run(
        [sys.executable, "scripts/generate_cli_reference.py", "--check"],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.fixture(scope="module")
def real_entries() -> list[gen.Entry]:
    return gen.walk(gen.load_cli())


def test_every_visible_option_has_help_text(real_entries: list[gen.Entry]) -> None:
    missing = [
        f"{entry.path} {option.opts[0]}"
        for entry in real_entries
        for option in gen.visible_options(entry)
        if not (option.help or "").strip()
    ]
    assert len(real_entries) > 250, f"sanity floor: only walked {len(real_entries)} commands"
    assert not missing, "Options without help= text (gco --help and docs/CLI.md show none):\n " + (
        "\n ".join(missing)
    )


def test_help_text_that_states_a_default_states_clicks_default(
    real_entries: list[gen.Entry],
) -> None:
    """The generator drops its "Default:" sentence when help text says "default"; check it is right."""
    wrong = []
    checked = 0
    for entry in real_entries:
        for option in gen.visible_options(entry):
            value = option.to_info_dict()["default"]
            stated = gen.STATES_DEFAULT.search(option.help or "")
            if not stated or value is None or option.is_bool_flag or callable(value):
                continue
            if isinstance(option.show_default, str):
                continue
            checked += 1
            pattern = r"(?<![\w.-])" + re.escape(str(value)) + r"(?![\w-])"
            if not re.search(pattern, option.help or ""):
                wrong.append(
                    f"{entry.path} {option.opts[0]}: default {value!r}, help {option.help!r}"
                )
    assert checked > 20, f"sanity floor: only {checked} options state a default"
    assert not wrong, "Help text states a default other than Click's:\n " + "\n ".join(wrong)


def test_the_real_reference_has_one_block_per_command(real_entries: list[gen.Entry]) -> None:
    lines = gen.CLI_DOC.read_text(encoding="utf-8").split("\n")
    blocks, problems = gen.find_blocks(lines)
    assert not problems
    assert sorted(block.path for block in blocks) == sorted(entry.path for entry in real_entries)


# ---------------------------------------------------------------------------
# Stand-in Click trees
# ---------------------------------------------------------------------------


class _SparseGroup(click.Group):
    """A group that lists a command it cannot load (Click's lazy-loading case)."""

    def list_commands(self, ctx: click.Context) -> list[str]:
        return [*super().list_commands(ctx), "missing"]


def _tree() -> click.Group:
    @click.group(cls=_SparseGroup)
    @click.option("--config", "-c", help="Path to config file")
    @click.version_option("1.0", prog_name="gco")
    def root() -> None:
        """Root group."""

    @root.group()
    def alpha() -> None:
        """Alpha commands. More words."""

    @alpha.command("run")
    @click.argument("name")
    @click.argument("mode", type=click.Choice(["FAST", "SLOW"], case_sensitive=False))
    @click.argument("extra", nargs=-1, type=click.Choice(["a", "b"]), required=False)
    @click.option("--count", "-n", type=click.IntRange(1, 5), default=2, help="How many")
    @click.option("--secret", hidden=True, help="internal")
    def run(name: str, mode: str, extra: tuple[str, ...], count: int, secret: str) -> None:
        """Run NAME (e.g. a job). Second sentence."""

    @alpha.group("sub")
    def sub() -> None:
        """Nested group"""

    @sub.command("leaf", short_help="Leaf | short")
    def leaf() -> None:
        """Ignored because short_help wins."""

    @root.command("solo", deprecated="use alpha run")
    def solo() -> None:
        """Old command."""

    @root.command("shadow", hidden=True)
    def shadow() -> None:
        """Hidden command."""

    return root


@pytest.fixture
def tree() -> click.Group:
    return _tree()


@pytest.fixture
def entries(tree: click.Group) -> list[gen.Entry]:
    return gen.walk(tree)


def _entry(entries: list[gen.Entry], path: str) -> gen.Entry:
    return next(entry for entry in entries if entry.path == path)


def _option(params: list[click.Parameter], name: str) -> click.Option:
    return next(p for p in params if isinstance(p, click.Option) and name in p.opts)


def _ctx(*params: click.Parameter, **settings: Any) -> click.Context:
    return click.Context(click.Command("x", params=list(params)), **settings)


def test_walk_is_depth_first_and_skips_hidden_and_unloadable_commands(
    entries: list[gen.Entry],
) -> None:
    assert [(entry.path, entry.depth, entry.is_group) for entry in entries] == [
        ("gco", 0, True),
        ("gco alpha", 1, True),
        ("gco alpha run", 2, False),
        ("gco alpha sub", 2, True),
        ("gco alpha sub leaf", 3, False),
        ("gco solo", 1, False),
    ]
    run = _entry(entries, "gco alpha run")
    assert run.ctx.command_path == "gco alpha run"


def test_load_cli_puts_the_repository_on_sys_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "path", [p for p in sys.path if p != str(gen.REPO_ROOT)])
    first = gen.load_cli()
    assert sys.path[0] == str(gen.REPO_ROOT)
    assert gen.load_cli() is first
    assert sys.path.count(str(gen.REPO_ROOT)) == 1


# ---------------------------------------------------------------------------
# Markdown helpers
# ---------------------------------------------------------------------------


def test_inline_escapes_markdown_but_keeps_code_spans_and_links_urls() -> None:
    text = "Use `a|b` or ``c`` for\n  <run-id>*  $X_ _y a|b ~/x \\ \b see https://example.com/a_b."
    assert gen.inline(text) == (
        r"Use `a\|b` or ``c`` for \<run-id\>\* \$X\_ \_y a\|b \~/x \\ see <https://example.com/a_b>."
    )
    assert gen.inline("GCO_ENABLE_X stays") == "GCO_ENABLE_X stays"


def test_code_escapes_pipes_and_backticks() -> None:
    assert gen.code("a|b") == r"`a\|b`"
    assert gen.code("a`b") == "`` a`b ``"
    assert gen.code(3) == "`3`"


@pytest.mark.parametrize(
    ("text", "expected"),
    [("", ""), ("  Done.  ", "Done."), ("Why?", "Why?"), ("Stop", "Stop.")],
)
def test_sentence_ends_text_with_punctuation(text: str, expected: str) -> None:
    assert gen.sentence(text) == expected


def test_github_slug_matches_the_markdown_link_checker() -> None:
    sys.path.insert(0, str(REPO_ROOT / "tests"))
    try:
        import test_markdown_links as links
    finally:
        sys.path.remove(str(REPO_ROOT / "tests"))
    for heading in (
        "`gco tasks show TASK_ID`",
        "Keeping the control plane (`--keep-control-plane`)",
        "A [link](x.md) <b>tag</b> **bold** _em_ snake_case",
        "Config-Cmd Commands",
    ):
        assert gen.github_slug(heading) == links.github_slug(heading)


def test_heading_anchors_skip_fences_and_number_duplicates() -> None:
    lines = [
        "# Title",
        "```bash",
        "# not a heading",
        "~~~",
        "```",
        "~~~~",
        "## inside tilde fence",
        "~~~~~",
        "## Title",
        "### `gco x` ###",
        "# Title",
    ]
    assert gen.heading_anchors(lines) == {0: "title", 8: "title-1", 9: "gco-x", 10: "title-2"}


# ---------------------------------------------------------------------------
# Usage lines and options
# ---------------------------------------------------------------------------


def test_usage_keeps_declared_choice_spelling(entries: list[gen.Entry]) -> None:
    assert gen.usage(_entry(entries, "gco alpha run")) == (
        "gco alpha run [OPTIONS] NAME {FAST|SLOW} [a|b]..."
    )
    assert gen.usage(_entry(entries, "gco alpha")) == "gco alpha [OPTIONS] COMMAND [ARGS]..."
    bare = click.Command("bare", options_metavar="")
    assert gen.usage(gen.walk(bare, "gco bare")[0]) == "gco bare"


def test_argument_with_its_own_metavar_uses_it() -> None:
    argument = click.Argument(["mode"], type=click.Choice(["A"]), metavar="MODE")
    assert gen._argument_metavar(argument, _ctx(argument)) == "MODE"


def test_visible_options_drop_help_and_hidden_options(entries: list[gen.Entry]) -> None:
    assert [o.opts for o in gen.visible_options(_entry(entries, "gco alpha run"))] == [
        ["--count", "-n"]
    ]
    assert [o.name for o in gen.visible_options(_entry(entries, "gco"))] == ["config", "version"]


def test_option_names_put_long_and_short_forms_in_their_columns() -> None:
    flag = click.Option(["--wait/--no-wait", "-w/-W"], default=True)
    assert gen.option_names(flag) == ("`--wait` / `--no-wait`", "`-w` / `-W`")
    short_only = click.Option(["-n"])
    assert gen.option_names(short_only) == ("`-n`", "")


@pytest.mark.parametrize(
    ("param_type", "expected"),
    [
        (click.STRING, None),
        (click.IntRange(1, 5), "Range: `1<=x<=5`."),
        (click.FloatRange(0, 1, min_open=True, max_open=True), "Range: `0<x<1`."),
        (click.IntRange(min=1), "Range: `x>=1`."),
        (click.IntRange(min=0, min_open=True), "Range: `x>0`."),
        (click.IntRange(max=9), "Range: `x<=9`."),
        (click.IntRange(0, 9, clamp=True), "Range: `0<=x<=9`, values outside it are clamped."),
    ],
)
def test_describe_range(param_type: click.ParamType[Any], expected: str | None) -> None:
    assert gen._describe_range(param_type) == expected


def _default(**attrs: Any) -> str | None:
    names = attrs.pop("names", ["--opt"])
    return gen.describe_default(click.Option(names, **attrs))


def test_describe_default_covers_every_kind_of_default() -> None:
    assert _default(show_default="the configured value") == "the configured value"
    assert _default(default=3, show_default=False) is None
    assert _default() is None
    assert _default(default=lambda: "x") == "computed at run time"
    assert _default(names=["--on/--off"], default=True) == "`--on`"
    assert _default(names=["--on/--off"], default=False) == "`--off`"
    assert _default(is_flag=True, default=True) == "on"
    assert _default(is_flag=True) is None
    assert _default(multiple=True, default=("a", "b")) == "`a`, `b`"
    assert _default(multiple=True, default=()) is None
    assert _default(default="") == '`""`'
    assert _default(default="gco-jobs") == "`gco-jobs`"


def test_envvars_come_from_the_option_or_the_auto_prefix() -> None:
    plain = click.Option(["--name"])
    assert gen._envvars(plain, _ctx(plain)) == []
    assert gen._envvars(plain, _ctx(plain, auto_envvar_prefix="GCO")) == ["GCO_NAME"]
    assert gen._envvars(click.Option(["--a"], envvar="A"), _ctx()) == ["A"]
    assert gen._envvars(click.Option(["--a"], envvar=["A", "B"]), _ctx()) == ["A", "B"]


def test_option_details_in_order() -> None:
    option = click.Option(
        ["--mode"],
        deprecated="use --style",
        metavar="M",
        type=click.Choice(["x", "y"]),
        default="x",
        multiple=True,
        envvar=["MODE", "STYLE"],
        help="Mode",
    )
    assert gen.option_details(option, _ctx(option)) == [
        "Deprecated: use --style.",
        "Value: `M`.",
        "One of: `x`, `y`.",
        "Default: `x`.",
        "Repeatable.",
        "Environment variables: `MODE`, `STYLE`.",
    ]
    required = click.Option(["--name"], required=True, type=click.IntRange(1, 2), help="Name")
    assert gen.option_details(required, _ctx(required)) == ["Required.", "Range: `1<=x<=2`."]


def test_option_details_skip_what_the_help_text_already_says() -> None:
    option = click.Option(
        ["--tag"],
        multiple=True,
        default=("a",),
        envvar="GCO_TAG",
        deprecated=True,
        type=click.IntRange(min=1),
        help="Tag (repeatable; default: a; also read from GCO_TAG)",
    )
    assert gen.option_details(option, _ctx(option)) == ["Deprecated.", "Range: `x>=1`."]
    pair = click.Option(["--pair"], nargs=2, help="A pair")
    assert gen.option_details(pair, _ctx(pair)) == ["Takes 2 values."]
    counter = click.Option(["--verbose", "-v"], count=True, help="More")
    assert gen.option_details(counter, _ctx(counter)) == ["Default: `0`.", "Repeatable."]
    capped = click.Option(["--level"], count=True, type=click.IntRange(0, 3), help="Level")
    assert gen.option_details(capped, _ctx(capped)) == [
        "Range: `0<=x<=3`.",
        "Default: `0`.",
        "Repeatable.",
    ]
    one = click.Option(["--key"], envvar="KEY", help="Key")
    assert gen.option_details(one, _ctx(one)) == ["Environment variable: `KEY`."]
    stated = click.Option(["--region"], required=True, help="Job region (required)")
    assert gen.option_details(stated, _ctx(stated)) == []


def test_option_row_with_and_without_help() -> None:
    documented = click.Option(["--region", "-r"], required=True, help="AWS region")
    assert gen.option_row(documented, _ctx(documented)) == (
        "| `--region` | `-r` | AWS region. Required. |"
    )
    bare = click.Option(["--flag"], is_flag=True)
    assert gen.option_row(bare, _ctx(bare)) == "| `--flag` |  |  |"


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        (click.Command("a", short_help="Short one"), "Short one."),
        (click.Command("b", help="First one. Second."), "First one."),
        (click.Command("c", help="Use e.g. this one. Then more."), "Use e.g. this one."),
        (
            click.Command("d", help="No end\nto this line\n\nNext paragraph."),
            "No end to this line.",
        ),
        (click.Command("e", help="Kept.\fHidden from help."), "Kept."),
        (click.Command("f", help="\bLiteral block."), "Literal block."),
        (click.Command("g"), ""),
    ],
)
def test_summary(command: click.Command, expected: str) -> None:
    assert gen.summary(command) == expected


# ---------------------------------------------------------------------------
# Whole blocks
# ---------------------------------------------------------------------------


def test_render_block_for_each_kind_of_command(entries: list[gen.Entry]) -> None:
    anchors = {"gco alpha run": "run-it", "gco alpha sub": "sub"}
    root = gen.render_block(_entry(entries, "gco"), entries, anchors)
    assert root.startswith("```bash\ngco [OPTIONS] COMMAND [ARGS]...\n```\n\n**Options:**")
    assert "| `--config` | `-c` | Path to config file. |" in root
    assert "<details>" not in root and "Subcommands" not in root

    alpha = gen.render_block(_entry(entries, "gco alpha"), entries, anchors)
    assert "<summary>All <code>gco alpha</code> commands (3) — click to expand</summary>" in alpha
    assert "| [`gco alpha run`](#run-it) | Run NAME (e.g. a job). |" in alpha
    assert "| [`gco alpha sub`](#sub) | Nested group. |" in alpha
    assert r"| `gco alpha sub leaf` | Leaf \| short. |" in alpha
    assert "**Options:**" not in alpha

    sub = gen.render_block(_entry(entries, "gco alpha sub"), entries, anchors)
    assert sub.endswith(
        "**Subcommands:**\n\n| Command | Description |\n| --- | --- |\n"
        r"| `gco alpha sub leaf` | Leaf \| short. |"
    )

    run = gen.render_block(_entry(entries, "gco alpha run"), entries, anchors)
    assert run.endswith("| `--count` | `-n` | How many. Range: `1<=x<=5`. Default: `2`. |"), run

    solo = gen.render_block(_entry(entries, "gco solo"), entries, anchors)
    assert solo.startswith("**Deprecated.** use alpha run.\n\n```bash\ngco solo [OPTIONS]\n```")


def test_render_block_marks_a_deprecated_command_without_a_message() -> None:
    command = click.Command("old", deprecated=True)
    (entry,) = gen.walk(command, "gco old")
    assert gen.render_block(entry, [entry], {}).startswith("**Deprecated.**\n\n```bash")


def test_home_directory_is_written_as_a_tilde(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: Path("/home/someone")))
    assert gen._scrub_home("/home/someone/.gco and /home/someone2 and /home/someone") == (
        "~/.gco and /home/someone2 and ~"
    )
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: Path("/")))
    assert gen._scrub_home("/etc") == "/etc"


# ---------------------------------------------------------------------------
# Markers and regeneration
# ---------------------------------------------------------------------------


def test_find_blocks_reports_every_malformed_marker() -> None:
    lines = [
        "<!-- END CLI REFERENCE: gco a -->",
        "<!-- BEGIN CLI REFERENCE: gco a -->",
        "<!-- BEGIN CLI REFERENCE: gco b (generated by anything) -->",
        "<!-- END CLI REFERENCE: gco c -->",
        "<!-- BEGIN CLI REFERENCE gco d -->",
        "<!-- BEGIN CLI REFERENCE: gco e -->",
        "<!-- END CLI REFERENCE: gco e -->",
        "<!-- BEGIN CLI REFERENCE: gco f -->",
    ]
    blocks, problems = gen.find_blocks(lines)
    assert blocks == [gen.Block("gco e", 5, 6)]
    assert problems == [
        "docs/CLI.md:1: END for `gco a` without a BEGIN",
        "docs/CLI.md:3: BEGIN for `gco b` inside `gco a`",
        "docs/CLI.md:4: END for `gco c` closes `gco b`",
        "docs/CLI.md:5: unrecognized marker '<!-- BEGIN CLI REFERENCE gco d -->'",
        "docs/CLI.md:8: BEGIN for `gco f` never ends",
    ]


def _doc(*paths: str) -> str:
    parts = ["# Reference", ""]
    for path in paths:
        parts += [
            f"## `{path}`",
            "",
            "Prose.",
            "",
            gen.begin_marker(path),
            gen.end_marker(path),
            "",
        ]
    return "\n".join(parts)


def test_regenerate_stops_on_malformed_markers(entries: list[gen.Entry]) -> None:
    text = "<!-- BEGIN CLI REFERENCE: gco -->\n"
    result = gen.regenerate(text, entries)
    assert result == gen.Result(text, [], ["docs/CLI.md:1: BEGIN for `gco` never ends"])


def test_regenerate_fills_blocks_and_links_their_headings(entries: list[gen.Entry]) -> None:
    paths = [entry.path for entry in entries]
    result = gen.regenerate(_doc(*paths), entries)
    assert result.problems == []
    assert [path for path, _old, _new in result.stale] == paths
    assert "| [`gco alpha run`](#gco-alpha-run) | Run NAME (e.g. a job). |" in result.text
    assert result.text.count("Prose.") == len(paths)
    again = gen.regenerate(result.text, entries)
    assert again == gen.Result(result.text, [], [])


def test_regenerate_reports_missing_unknown_and_duplicate_blocks(
    entries: list[gen.Entry],
) -> None:
    text = "\n".join(
        [
            gen.begin_marker("gco gone"),
            "kept as it is",
            gen.end_marker("gco gone"),
            _doc("gco", "gco alpha", "gco alpha"),
        ]
    )
    result = gen.regenerate(text, entries)
    assert result.problems == [
        "more than one block for `gco alpha`",
        "no command `gco gone`; remove its block",
        "no block for `gco alpha run`; add a heading and an empty BEGIN/END pair for it",
        "no block for `gco alpha sub`; add a heading and an empty BEGIN/END pair for it",
        "no block for `gco alpha sub leaf`; add a heading and an empty BEGIN/END pair for it",
        "no block for `gco solo`; add a heading and an empty BEGIN/END pair for it",
    ]
    assert "kept as it is" in result.text
    assert "gco [OPTIONS] COMMAND [ARGS]..." in result.text


def test_short_diff_is_truncated() -> None:
    old = "\n".join(f"old {n}" for n in range(40))
    new = "\n".join(f"new {n}" for n in range(40))
    lines = list(gen._short_diff("gco x", old, new))
    assert lines[0] == "--- gco x (docs/CLI.md)"
    assert len(lines) == gen._DIFF_LINES + 1
    assert lines[-1] == f"... {83 - gen._DIFF_LINES} more diff lines"
    assert list(gen._short_diff("gco x", "a", "a")) == []


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------


@pytest.fixture
def workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tree: click.Group
) -> tuple[Path, list[gen.Entry]]:
    doc = tmp_path / "CLI.md"
    monkeypatch.setattr(gen, "CLI_DOC", doc)
    monkeypatch.setattr(gen, "load_cli", lambda: tree)
    entries = gen.walk(tree)
    doc.write_text(_doc(*(entry.path for entry in entries)), encoding="utf-8")
    return doc, entries


def test_main_check_reports_stale_blocks_and_the_fix(
    workspace: tuple[Path, list[gen.Entry]], capsys: pytest.CaptureFixture[str]
) -> None:
    doc, _entries = workspace
    before = doc.read_text(encoding="utf-8")
    assert gen.main(["--check"]) == 1
    captured = capsys.readouterr()
    assert "docs/CLI.md: the block for `gco alpha run` is stale" in captured.out
    assert "    +gco alpha run [OPTIONS] NAME {FAST|SLOW} [a|b]..." in captured.out
    assert captured.err.strip().endswith(f"Regenerate it with: {gen.WRITE_COMMAND}")
    assert doc.read_text(encoding="utf-8") == before


def test_main_write_then_check(
    workspace: tuple[Path, list[gen.Entry]], capsys: pytest.CaptureFixture[str]
) -> None:
    doc, entries = workspace
    assert gen.main(["--write"]) == 0
    assert capsys.readouterr().out == f"docs/CLI.md: rewrote {len(entries)} block(s)\n"
    written = doc.read_text(encoding="utf-8")
    assert gen.main(["--write"]) == 0
    assert capsys.readouterr().out == "docs/CLI.md: up to date\n"
    assert gen.main(["--check"]) == 0
    assert capsys.readouterr().out == "docs/CLI.md: up to date\n"
    assert doc.read_text(encoding="utf-8") == written


def test_main_fails_on_problems_in_both_modes(
    workspace: tuple[Path, list[gen.Entry]], capsys: pytest.CaptureFixture[str]
) -> None:
    doc, _entries = workspace
    doc.write_text(_doc("gco", "gco alpha"), encoding="utf-8")
    assert gen.main(["--write"]) == 1
    captured = capsys.readouterr()
    assert captured.out == "docs/CLI.md: rewrote 2 block(s)\n"
    assert "docs/CLI.md: no block for `gco solo`" in captured.err
    assert captured.err.strip().endswith(f"then run: {gen.WRITE_COMMAND}")
    assert gen.main(["--check"]) == 1
    assert "no block for `gco solo`" in capsys.readouterr().err


def test_main_requires_a_mode(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        gen.main([])
    assert excinfo.value.code == 2
    assert "one of the arguments --check --write is required" in capsys.readouterr().err
