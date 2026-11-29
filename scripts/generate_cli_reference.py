#!/usr/bin/env python3
"""Generate the command reference blocks in docs/CLI.md from the gco Click tree.

docs/CLI.md keeps its hand-written descriptions, notes and examples, and marks
the parts that only restate the Click definitions in ``cli/``: each command's
usage line and options table, and each group's list of commands. This script
regenerates every marked block from ``cli.main.cli``, so adding or changing a
command or option needs no hand edit to the reference.

Usage::

    python scripts/generate_cli_reference.py --write   # rewrite the blocks
    python scripts/generate_cli_reference.py --check   # exit 1 if a block is stale

A block starts with ``<!-- BEGIN CLI REFERENCE: gco <command path> ... -->``
and ends with ``<!-- END CLI REFERENCE: gco <command path> -->``. Every command
that ``--help`` shows needs exactly one block. Both modes exit 1, naming the
command, when a block is missing, names a command that does not exist, or is
malformed; ``--write`` still regenerates the well-formed blocks. To document a
new command, add a heading and an empty pair of markers where it belongs and
run ``--write``.

What the blocks show: the usage line, every option with its short form, help
text, and what Click knows beyond the help text (required, choices, numeric
range, default, repeatable, environment variable, deprecation). Hidden options
and commands and the ``--help`` option are left out. Group blocks list their
commands with the first sentence of each command's docstring (or its
``short_help``), linked to the heading above that command's block.

The output does not depend on the terminal or the environment: nothing goes
through Click's help formatter, callable defaults are never called, and the
home directory is written as ``~``.
"""

from __future__ import annotations

import argparse
import bisect
import difflib
import inspect
import re
import sys
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import click

REPO_ROOT = Path(__file__).resolve().parent.parent
CLI_DOC = REPO_ROOT / "docs" / "CLI.md"
SCRIPT = "scripts/generate_cli_reference.py"
WRITE_COMMAND = f"python {SCRIPT} --write"

#: Marker lines. The BEGIN line is rewritten in this canonical form, so a new
#: block can start as a bare ``<!-- BEGIN CLI REFERENCE: gco x -->``.
_BEGIN = re.compile(r"^<!-- BEGIN CLI REFERENCE: (?P<path>gco(?: [^\s()]+)*)(?: \([^)]*\))? -->$")
_END = re.compile(r"^<!-- END CLI REFERENCE: (?P<path>gco(?: [^\s()]+)*) -->$")
_MARKER = re.compile(r"^<!-- (?:BEGIN|END) CLI REFERENCE\b")

#: Lines of unified diff printed per stale block by ``--check``.
_DIFF_LINES = 30

_FENCE = re.compile(r"^\s{0,3}(`{3,}|~{3,})")
_HEADING = re.compile(r"^\s{0,3}(#{1,6})\s+(?P<text>.*?)\s*(?:(?<=\s)#+\s*)?$")


# ---------------------------------------------------------------------------
# The Click tree
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Entry:
    """One visible command, with the context Click would build for it."""

    path: str
    command: click.Command
    ctx: click.Context
    depth: int

    @property
    def is_group(self) -> bool:
        return isinstance(self.command, click.Group)


def load_cli() -> click.Command:
    """Import the ``gco`` root group (``cli.main:main`` invokes it)."""
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    from cli.main import cli

    return cli


def walk(root: click.Command, name: str = "gco") -> list[Entry]:
    """Every visible command, depth first, children in ``list_commands`` order."""
    entries: list[Entry] = []

    def visit(command: click.Command, path: str, parent: click.Context | None, depth: int) -> None:
        ctx = command.context_class(
            command, info_name=path.rsplit(" ", 1)[-1], parent=parent, **command.context_settings
        )
        entries.append(Entry(path, command, ctx, depth))
        if isinstance(command, click.Group):
            for child_name in command.list_commands(ctx):
                child = command.get_command(ctx, child_name)
                if child is not None and not child.hidden:
                    visit(child, f"{path} {child_name}", ctx, depth + 1)

    visit(root, name, None, 0)
    return entries


# ---------------------------------------------------------------------------
# Markdown helpers
# ---------------------------------------------------------------------------

_CODE_SPAN = re.compile(r"(`+)(.+?)\1")
_URL = re.compile(r"https?://[^\s<>()`]*[^\s<>()`.,;:!?'\"]")
#: Characters that would otherwise turn plain help text into Markdown or HTML:
#: emphasis, tags, table pipes, strikethrough, math, and word-boundary
#: underscores (an underscore inside a word, as in GCO_ENABLE, stays literal).
_SPECIAL = re.compile(r"[\\*<>|~$]|(?<![A-Za-z0-9])_|_(?![A-Za-z0-9])")


def _escape(text: str) -> str:
    pieces: list[str] = []
    position = 0
    for match in _URL.finditer(text):
        pieces.append(_SPECIAL.sub(lambda m: "\\" + m.group(0), text[position : match.start()]))
        pieces.append(f"<{match.group(0)}>")
        position = match.end()
    pieces.append(_SPECIAL.sub(lambda m: "\\" + m.group(0), text[position:]))
    return "".join(pieces)


def inline(text: str) -> str:
    """Help text as one line of Markdown that renders as written in a table cell.

    Whitespace collapses to single spaces, existing code spans are kept (their
    pipes escaped for the table), bare URLs become autolinks, and everything
    else is escaped.
    """
    text = " ".join(text.replace("\b", " ").split())
    pieces: list[str] = []
    position = 0
    for match in _CODE_SPAN.finditer(text):
        pieces.append(_escape(text[position : match.start()]))
        pieces.append(match.group(0).replace("|", "\\|"))
        position = match.end()
    pieces.append(_escape(text[position:]))
    return "".join(pieces)


def code(value: object) -> str:
    """``value`` as a code span that is safe inside a table cell."""
    text = str(value).replace("|", "\\|")
    if "`" in text:
        return f"`` {text} ``"
    return f"`{text}`"


def sentence(text: str) -> str:
    """``text`` ending in sentence punctuation, so details can follow it."""
    text = text.strip()
    if not text or text[-1] in ".!?":
        return text
    return text + "."


def github_slug(heading: str) -> str:
    """GitHub's anchor for a heading (the rule tests/test_markdown_links.py checks)."""
    text = _CODE_SPAN.sub(lambda m: m.group(2), heading)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", lambda m: m.group(1), text)
    text = re.sub(r"<[^>]+>", "", text)
    text = text.replace("*", "")
    text = re.sub(r"(?<!\w)_([^_\s][^_]*?)_(?!\w)", lambda m: m.group(1), text)
    text = re.sub(r"[^\w\- ]", "", text.strip().lower())
    return text.replace(" ", "-")


def heading_anchors(lines: Sequence[str]) -> dict[int, str]:
    """``{line index: anchor}`` for every ATX heading outside fenced code."""
    anchors: dict[int, str] = {}
    seen: dict[str, int] = {}
    fence: str | None = None
    for index, line in enumerate(lines):
        opener = _FENCE.match(line)
        if fence is None and opener:
            fence = opener.group(1)
            continue
        if fence is not None:
            if opener and opener.group(1)[0] == fence[0] and len(opener.group(1)) >= len(fence):
                fence = None
            continue
        heading = _HEADING.fullmatch(line)
        if heading:
            slug = github_slug(heading.group("text"))
            count = seen.get(slug, 0)
            seen[slug] = count + 1
            anchors[index] = slug if count == 0 else f"{slug}-{count}"
    return anchors


# ---------------------------------------------------------------------------
# Rendering one command
# ---------------------------------------------------------------------------


def _argument_metavar(argument: click.Argument, ctx: click.Context) -> str:
    """Click's metavar, except that choices keep their declared spelling.

    Click lowercases the choices of a case-insensitive ``Choice`` in usage
    lines; the reference shows the values as the code declares them.
    """
    if argument.metavar is None and isinstance(argument.type, click.Choice):
        choices = "|".join(str(choice) for choice in argument.type.choices)
        metavar = f"{{{choices}}}" if argument.required else f"[{choices}]"
        return metavar + ("..." if argument.nargs != 1 else "")
    return argument.make_metavar(ctx)


def usage(entry: Entry) -> str:
    """The usage line ``gco ... --help`` prints, without terminal wrapping."""
    pieces = [entry.path]
    if entry.command.options_metavar:
        pieces.append(entry.command.options_metavar)
    for param in entry.command.get_params(entry.ctx):
        if isinstance(param, click.Argument):
            pieces.append(_argument_metavar(param, entry.ctx))
    if isinstance(entry.command, click.Group):
        pieces.append(entry.command.subcommand_metavar)
    return " ".join(pieces)


def visible_options(entry: Entry) -> list[click.Option]:
    """The options ``--help`` lists, in declaration order, minus ``--help`` itself."""
    help_option = entry.command.get_help_option(entry.ctx)
    return [
        param
        for param in entry.command.get_params(entry.ctx)
        if isinstance(param, click.Option) and param is not help_option and not param.hidden
    ]


def _split_names(names: Sequence[str]) -> tuple[list[str], list[str]]:
    longs = [name for name in names if name.startswith("--")]
    shorts = [name for name in names if not name.startswith("--")]
    return (longs, shorts) if longs else (shorts, [])


def option_names(option: click.Option) -> tuple[str, str]:
    """The Option and Short cells: long names (``--x`` / ``--no-x``) and short ones."""
    longs, shorts = _split_names(option.opts)
    second_longs, second_shorts = _split_names(option.secondary_opts)
    long_cell = ", ".join(code(name) for name in longs)
    if second_longs:
        long_cell += " / " + ", ".join(code(name) for name in second_longs)
    short_cell = ", ".join(code(name) for name in shorts)
    if second_shorts:
        short_cell += " / " + ", ".join(code(name) for name in second_shorts)
    return long_cell, short_cell


def _describe_range(param_type: click.ParamType[Any]) -> str | None:
    if not isinstance(param_type, click.IntRange | click.FloatRange):
        return None
    low = "<" if param_type.min_open else "<="
    high = "<" if param_type.max_open else "<="
    if param_type.min is not None and param_type.max is not None:
        text = f"{param_type.min}{low}x{high}{param_type.max}"
    elif param_type.min is not None:
        text = f"x{'>' if param_type.min_open else '>='}{param_type.min}"
    else:
        text = f"x{high}{param_type.max}"
    clamp = ", values outside it are clamped" if param_type.clamp else ""
    return f"Range: {code(text)}{clamp}."


def describe_default(option: click.Option) -> str | None:
    """The default as the reference shows it, or ``None`` when there is none to show.

    A string ``show_default`` is the author's own description and wins; an
    explicit ``show_default=False`` hides the default as ``--help`` does. A
    callable default is never called.
    """
    if isinstance(option.show_default, str):
        return inline(option.show_default)
    if option.show_default is False:
        return None
    value: Any = option.to_info_dict()["default"]
    if value is None:
        return None
    if callable(value):
        return "computed at run time"
    if option.is_bool_flag:
        if option.secondary_opts:
            return code((option.opts if value else option.secondary_opts)[0])
        return "on" if value else None
    if isinstance(value, list | tuple):
        return ", ".join(code(item) for item in value) if value else None
    if value == "":
        return code('""')
    return code(value)


def _envvars(option: click.Option, ctx: click.Context) -> list[str]:
    if option.envvar is None:
        if option.allow_from_autoenv and ctx.auto_envvar_prefix and option.name:
            return [f"{ctx.auto_envvar_prefix}_{option.name.upper()}"]
        return []
    if isinstance(option.envvar, str):
        return [option.envvar]
    return [str(name) for name in option.envvar]


#: Help text that already states the default, or that the option repeats, makes
#: the generated sentence for it redundant (``tests/test_generate_cli_reference.py``
#: checks that a stated default is Click's default).
STATES_DEFAULT = re.compile(r"\bdefaults?\b", re.IGNORECASE)
STATES_REPEATABLE = re.compile(r"\brepeat", re.IGNORECASE)
STATES_REQUIRED = re.compile(r"\brequired\b", re.IGNORECASE)


def option_details(option: click.Option, ctx: click.Context) -> list[str]:
    """What Click knows about an option beyond its help text, as short sentences.

    "Required.", the default, "Repeatable." and the environment variable are
    left out when the help text already says so.
    """
    help_text = option.help or ""
    details: list[str] = []
    if option.required and not STATES_REQUIRED.search(help_text):
        details.append("Required.")
    if option.deprecated:
        message = option.deprecated if isinstance(option.deprecated, str) else ""
        details.append(f"Deprecated: {sentence(inline(message))}" if message else "Deprecated.")
    if option.metavar:
        details.append(f"Value: {code(option.metavar)}.")
    if isinstance(option.type, click.Choice):
        details.append("One of: " + ", ".join(code(c) for c in option.type.choices) + ".")
    # Click gives a count option an implicit 0-or-more range; like --help, skip it.
    implicit = (
        option.count
        and isinstance(option.type, click.IntRange)
        and option.type.min == 0
        and option.type.max is None
    )
    value_range = None if implicit else _describe_range(option.type)
    if value_range:
        details.append(value_range)
    if option.nargs > 1:
        details.append(f"Takes {option.nargs} values.")
    default = describe_default(option)
    if default and not STATES_DEFAULT.search(help_text):
        details.append(f"Default: {sentence(default)}")
    if (option.multiple or option.count) and not STATES_REPEATABLE.search(help_text):
        details.append("Repeatable.")
    envvars = _envvars(option, ctx)
    if envvars and not all(name in help_text for name in envvars):
        label = "Environment variable" if len(envvars) == 1 else "Environment variables"
        details.append(f"{label}: " + ", ".join(code(name) for name in envvars) + ".")
    return details


def option_row(option: click.Option, ctx: click.Context) -> str:
    long_cell, short_cell = option_names(option)
    text = sentence(inline(inspect.cleandoc(option.help or "")))
    description = " ".join(part for part in (text, *option_details(option, ctx)) if part)
    return f"| {long_cell} | {short_cell} | {description} |"


_ABBREVIATION = re.compile(r"\b(?:e\.g|i\.e|vs)\.$")


def summary(command: click.Command) -> str:
    """A command's one-line description: ``short_help``, else its first sentence."""
    if command.short_help:
        return sentence(inline(command.short_help))
    text = inspect.cleandoc(command.help or "").split("\f", 1)[0]
    paragraph = " ".join(re.split(r"\n\s*\n", text.replace("\b", ""), maxsplit=1)[0].split())
    for match in re.finditer(r"[.!?](?=\s|$)", paragraph):
        head = paragraph[: match.end()]
        if not _ABBREVIATION.search(head):
            return inline(head)
    return sentence(inline(paragraph))


def _command_table(rows: Sequence[Entry], anchors: dict[str, str]) -> list[str]:
    lines = ["| Command | Description |", "| --- | --- |"]
    for row in rows:
        target = anchors.get(row.path)
        name = code(row.path)
        link = f"[{name}](#{target})" if target else name
        lines.append(f"| {link} | {summary(row.command)} |")
    return lines


def render_block(entry: Entry, entries: Sequence[Entry], anchors: dict[str, str]) -> str:
    """The Markdown between one command's markers."""
    lines: list[str] = []
    if entry.command.deprecated:
        message = entry.command.deprecated
        note = sentence(inline(message)) if isinstance(message, str) else ""
        lines += [f"**Deprecated.** {note}".rstrip(), ""]
    lines += ["```bash", usage(entry), "```"]
    options = visible_options(entry)
    if options:
        lines += ["", "**Options:**", "", "| Option | Short | Description |", "| --- | --- | --- |"]
        lines += [option_row(option, entry.ctx) for option in options]
    # A top-level group lists every command under it, collapsed; a nested group
    # lists its own subcommands. The root's commands are the table of contents.
    descendants = [other for other in entries if other.path.startswith(entry.path + " ")]
    if entry.is_group and entry.depth == 1:
        lines += [
            "",
            "<details>",
            f"<summary>All <code>{entry.path}</code> commands ({len(descendants)})"
            " — click to expand</summary>",
            "",
            *_command_table(descendants, anchors),
            "",
            "</details>",
        ]
    elif entry.is_group and entry.depth > 1:
        children = [other for other in descendants if other.depth == entry.depth + 1]
        lines += ["", "**Subcommands:**", "", *_command_table(children, anchors)]
    return _scrub_home("\n".join(lines))


def _scrub_home(text: str) -> str:
    """Write the current user's home directory as ``~`` (no local paths in the doc)."""
    home = str(Path.home())
    if home in ("", "/"):
        return text
    return re.sub(re.escape(home) + r"(?![\w.-])", "~", text)


# ---------------------------------------------------------------------------
# The document
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Block:
    """One marked block: the BEGIN and END line indexes and the command path."""

    path: str
    begin: int
    end: int


def find_blocks(lines: Sequence[str]) -> tuple[list[Block], list[str]]:
    """Every well-formed block, plus a description of each malformed marker."""
    blocks: list[Block] = []
    problems: list[str] = []
    open_block: tuple[str, int] | None = None
    for index, line in enumerate(lines):
        begin, end = _BEGIN.fullmatch(line), _END.fullmatch(line)
        where = f"docs/CLI.md:{index + 1}"
        if begin:
            if open_block is not None:
                problems.append(f"{where}: BEGIN for `{begin['path']}` inside `{open_block[0]}`")
            open_block = (begin["path"], index)
        elif end:
            if open_block is None:
                problems.append(f"{where}: END for `{end['path']}` without a BEGIN")
            elif open_block[0] != end["path"]:
                problems.append(f"{where}: END for `{end['path']}` closes `{open_block[0]}`")
                open_block = None
            else:
                blocks.append(Block(open_block[0], open_block[1], index))
                open_block = None
        elif _MARKER.match(line):
            problems.append(f"{where}: unrecognized marker {line.strip()!r}")
    if open_block is not None:
        problems.append(f"docs/CLI.md:{open_block[1] + 1}: BEGIN for `{open_block[0]}` never ends")
    return blocks, problems


def begin_marker(path: str) -> str:
    return f"<!-- BEGIN CLI REFERENCE: {path} (generated by {SCRIPT}; edit the Click help) -->"


def end_marker(path: str) -> str:
    return f"<!-- END CLI REFERENCE: {path} -->"


@dataclass(frozen=True)
class Result:
    """The regenerated document, the stale blocks, and the problems found."""

    text: str
    stale: list[tuple[str, str, str]]
    problems: list[str]


def regenerate(text: str, entries: Sequence[Entry]) -> Result:
    """Regenerate every well-formed block of ``text`` from ``entries``."""
    lines = text.split("\n")
    blocks, problems = find_blocks(lines)
    if problems:
        return Result(text, [], problems)
    known = {entry.path: entry for entry in entries}
    headings = heading_anchors(lines)
    heading_lines = sorted(headings)
    anchors: dict[str, str] = {}
    counts: dict[str, int] = {}
    for block in blocks:
        counts[block.path] = counts.get(block.path, 0) + 1
        above = bisect.bisect_left(heading_lines, block.begin)
        if above:
            anchors.setdefault(block.path, headings[heading_lines[above - 1]])
    problems += [f"more than one block for `{path}`" for path, n in counts.items() if n > 1]
    problems += [f"no command `{path}`; remove its block" for path in counts if path not in known]
    problems += [
        f"no block for `{entry.path}`; add a heading and an empty BEGIN/END pair for it"
        for entry in entries
        if entry.path not in counts
    ]
    stale: list[tuple[str, str, str]] = []
    output: list[str] = []
    position = 0
    for block in blocks:
        output += lines[position : block.begin]
        position = block.end + 1
        if block.path not in known:
            output += lines[block.begin : position]
            continue
        old = "\n".join(lines[block.begin : position])
        body = render_block(known[block.path], entries, anchors)
        new = "\n".join([begin_marker(block.path), "", body, "", end_marker(block.path)])
        if new != old:
            stale.append((block.path, old, new))
        output.append(new)
    output += lines[position:]
    return Result("\n".join(output), stale, problems)


def _short_diff(path: str, old: str, new: str) -> Iterator[str]:
    diff = list(
        difflib.unified_diff(
            old.split("\n"),
            new.split("\n"),
            f"{path} (docs/CLI.md)",
            f"{path} (Click)",
            lineterm="",
        )
    )
    yield from diff[:_DIFF_LINES]
    if len(diff) > _DIFF_LINES:
        yield f"... {len(diff) - _DIFF_LINES} more diff lines"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="exit 1 if a block is stale")
    mode.add_argument("--write", action="store_true", help="rewrite the blocks in place")
    args = parser.parse_args(argv)

    text = CLI_DOC.read_text(encoding="utf-8")
    result = regenerate(text, walk(load_cli()))
    if args.check:
        for path, old, new in result.stale:
            print(f"docs/CLI.md: the block for `{path}` is stale")
            for line in _short_diff(path, old, new):
                print(f"    {line}")
    elif result.text != text:
        CLI_DOC.write_text(result.text, encoding="utf-8")
        print(f"docs/CLI.md: rewrote {len(result.stale)} block(s)")
    for problem in result.problems:
        print(f"docs/CLI.md: {problem}", file=sys.stderr)
    if result.problems:
        print(f"\nFix the problems above, then run: {WRITE_COMMAND}", file=sys.stderr)
        return 1
    if args.check and result.stale:
        print(f"\ndocs/CLI.md is out of date. Regenerate it with: {WRITE_COMMAND}", file=sys.stderr)
        return 1
    if not result.stale:
        print("docs/CLI.md: up to date")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
