"""Every command's ``--help`` prints the examples, lists and tables of its docstring line for line.
Walking the whole ``gco`` Click tree, the checks fail on a docstring block that
Click would rewrap into running text because no line holding only ``\\b``
precedes it, and on a ``\\b`` that is not at the docstring's left margin.

Click rewraps each paragraph of a help text (the lines between blank lines)
unless the paragraph starts with a line that holds only ``\\b``. Without that
marker ``gco jobs logs --help`` printed its examples as::

    Examples:     gco jobs logs my-job --region us-east-1     gco jobs logs
    training-job -r us-west-2 -n ml-jobs --tail 500 ...

The tree is walked the way docs/CLI.md's generator walks it, and each help
text and epilog is printed the way ``--help`` prints it at 80 columns. Sample
docstrings show which blocks the checks report and which prose they leave
alone.
"""

from __future__ import annotations

import inspect
import re

import click
import pytest

from scripts import generate_cli_reference as gen

#: The width the checks print help at (``COLUMNS=80``).
WIDTH = 80
#: Click prints a paragraph that starts with a line holding only this as written.
NO_REWRAP = "\b"
_EXAMPLES_HEADING = re.compile(r"Examples?:")
#: How a line starts when it is a list item, a comment or a shell prompt.
_LIST_LINE = re.compile(r"(?:[-*•] |\d+[.)] |# |\$ )")
_HINT = (
    "Click rewraps every paragraph of a docstring that does not start with a line "
    "holding only \\b, so these blocks print as running text. Put \\b on a line of "
    "its own at the docstring's left margin, right before each block (a block split "
    "by blank lines needs one before each part); Click then prints the block's lines "
    "as written."
)


def help_texts(command: click.Command) -> list[str]:
    """The texts ``--help`` rewraps: the help text up to a form feed, and the epilog."""
    texts: list[str] = []
    if command.help:
        texts.append(inspect.cleandoc(command.help).partition("\f")[0])
    if command.epilog:
        texts.append(inspect.cleandoc(command.epilog))
    return texts


def paragraphs(text: str) -> list[list[str]]:
    """``text`` cut where Click's help formatter cuts it: at empty lines."""
    result: list[list[str]] = [[]]
    for line in text.expandtabs().splitlines():
        if line:
            result[-1].append(line)
        elif result[-1]:
            result.append([])
    return [paragraph for paragraph in result if paragraph]


def printed(paragraph: list[str]) -> str:
    """``paragraph`` as ``--help`` prints it at :data:`WIDTH` columns."""
    return click.formatting.wrap_text(
        "\n".join(paragraph),
        WIDTH,
        initial_indent="  ",
        subsequent_indent="  ",
        preserve_paragraphs=True,
    )


def run_on(paragraph: list[str]) -> str | None:
    """How Click garbles ``paragraph`` if it is a preformatted block Click rewraps, else None."""
    first, rest = paragraph[0], paragraph[1:]
    if first.strip() == NO_REWRAP:
        return None
    if rest and _EXAMPLES_HEADING.fullmatch(first.strip()):
        return "its examples run on after the heading"
    if any(line[:1].isspace() for line in rest):
        return "an indented line runs on after the line before it"
    if any(_LIST_LINE.match(line) for line in rest):
        return "a list item, comment or prompt runs on after the line before it"
    if first.startswith("gco ") and any(line.startswith("gco ") for line in rest):
        return "a command runs on after the one before it"
    if not rest and first[:1].isspace() and "\n" in printed(paragraph):
        return "an indented line is wrapped onto the next"
    return None


def garbled_blocks(path: str, command: click.Command) -> list[str]:
    """Each preformatted block of ``command``'s help that ``--help`` garbles, as printed."""
    return [
        f"{path}: {reason}. --help prints:\n{printed(paragraph)}"
        for text in help_texts(command)
        for paragraph in paragraphs(text)
        if (reason := run_on(paragraph))
    ]


@pytest.fixture(scope="module")
def entries() -> list[gen.Entry]:
    return gen.walk(gen.load_cli())


def test_every_preformatted_block_prints_as_written(entries: list[gen.Entry]) -> None:
    garbled = [
        problem for entry in entries for problem in garbled_blocks(entry.path, entry.command)
    ]
    marked = [
        paragraph
        for entry in entries
        for text in help_texts(entry.command)
        for paragraph in paragraphs(text)
        if paragraph[0].strip() == NO_REWRAP
    ]
    assert len(entries) > 250, f"sanity floor: only walked {len(entries)} commands"
    assert not garbled, _HINT + "\n\n" + "\n\n".join(garbled)
    assert len(marked) > 150, f"sanity floor: only {len(marked)} blocks start with \\b"


def test_every_no_rewrap_marker_is_at_the_left_margin(entries: list[gen.Entry]) -> None:
    """Click indents a block by its marker line's indentation on top of each line's own."""
    indented = [
        f"{entry.path}: a \\b indented by {len(line) - len(line.lstrip(' '))}"
        for entry in entries
        for text in help_texts(entry.command)
        for line in text.splitlines()
        if line.strip() == NO_REWRAP and line != NO_REWRAP
    ]
    assert not indented, (
        "Click indents a \\b block by the indentation of its \\b line as well as each "
        "line's own. Move these \\b lines to the docstring's left margin:\n " + "\n ".join(indented)
    )


# ---------------------------------------------------------------------------
# Sample docstrings
# ---------------------------------------------------------------------------

_JOINED_EXAMPLES = """Get logs from a job.

    Examples:
        gco jobs logs my-job --region us-east-1
        gco jobs logs training-job -r us-west-2 -n ml-jobs --tail 500
    """

REPORTED = {
    "examples under a heading": _JOINED_EXAMPLES,
    "examples at the margin": """Run it.

    Example:
    kubectl get pods
    """,
    "a list under a heading": """Run it.

    REQUIREMENTS:
    - kubectl installed and in PATH
    - AWS credentials with eks:DescribeCluster permission
    """,
    "a numbered list": """Deploy.

    Deploys in two phases:
    1. Global stacks
    2. Regional stacks
    """,
    "an indented example after a blank line": """Deploy.

    Examples:
        gco inference deploy a -i image

        gco inference deploy b \\
            -i image
    """,
    "commands without a heading": """List.

    gco jobs list
    gco jobs list --all-regions
    """,
    "an indented table": """Exit.

    Exit status:
      0  submitted
      1  not submitted
    """,
    "a long example alone": """Recommend.

    Examples:

        gco capacity ai-recommend -i g5.xlarge -i g5.2xlarge -r us-east-1 -r us-west-2
    """,
}

LEFT_ALONE = {
    "prose that names two commands": """List.

    Track the job with gco queue list or gco queue get, and
    cancel it with `gco queue cancel`.
    """,
    "a warning sign and two spaces": """Reserve.

    ⚠  WARNING: This command purchases capacity and incurs charges.
    It asks for confirmation first.
    """,
    "a sentence ending in a colon": """Submit.

    With --max-spot-price the job is cost-gated:
    it stays queued until spot pricing drops to the cap.
    """,
    "blocks after the marker": """Deploy.

    \b
    Examples:
        gco inference deploy a -i image

    \b
        gco inference deploy b \\
            -i image

    \b
    Exit status:
      0  submitted
    """,
    "a short indented line": """List.

    Examples:

        gco jobs list
    """,
    "a block after a form feed, which --help leaves out": """List.
    \f
    Examples:
        gco jobs list
        gco jobs list --all-regions
    """,
}


@pytest.mark.parametrize("doc", REPORTED.values(), ids=REPORTED.keys())
def test_a_preformatted_block_without_the_marker_is_reported(doc: str) -> None:
    assert garbled_blocks("gco sample", click.Command("sample", help=doc))


@pytest.mark.parametrize("doc", LEFT_ALONE.values(), ids=LEFT_ALONE.keys())
def test_prose_and_marked_blocks_are_left_alone(doc: str) -> None:
    assert garbled_blocks("gco sample", click.Command("sample", help=doc)) == []


def test_the_epilog_is_checked_too() -> None:
    command = click.Command("sample", help="Summary.", epilog=_JOINED_EXAMPLES)
    assert garbled_blocks("gco sample", command)


def test_the_report_shows_the_block_as_help_prints_it() -> None:
    command = click.Command("sample", help=_JOINED_EXAMPLES)
    [problem] = garbled_blocks("gco sample", command)
    run_on_line = "  Examples:     gco jobs logs my-job --region us-east-1     gco jobs logs"
    assert run_on_line in problem
    assert run_on_line in command.get_help(click.Context(command, terminal_width=WIDTH))


def test_help_prints_a_marked_block_as_written() -> None:
    marked = _JOINED_EXAMPLES.replace("\n    Examples:", "\n    \b\n    Examples:")
    command = click.Command("sample", help=marked)
    assert (
        "  Examples:\n"
        "      gco jobs logs my-job --region us-east-1\n"
        "      gco jobs logs training-job -r us-west-2 -n ml-jobs --tail 500\n"
    ) in command.get_help(click.Context(command, terminal_width=WIDTH))
