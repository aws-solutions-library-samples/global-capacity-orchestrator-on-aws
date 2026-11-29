"""The CLI error boundary in `cli/errors.py`: a command that raises `GCOError`
prints exactly what `OutputFormatter.print_error` followed by `sys.exit(1)`
printed. `GCOError.show()` and `print_error` write the same `✗ <message>` line
to stderr (non-ASCII and escape sequences kept as they are, as `print` keeps
them and `click.echo` would not); a command that raises it and one that prints
and exits produce the same stdout, stderr, interleaved output and exit status
through `CliRunner` in table, JSON and YAML mode, including the stdout a JSON
run replays on failure; the exit status is 1 and a subclass can set another.
Unexpected exceptions are left alone: they reach `CliRunner` as the exception,
with nothing printed for them.
"""

from __future__ import annotations

import io
import sys
from typing import Any

import click
import pytest
from click.testing import CliRunner

from cli.config import GCOConfig
from cli.errors import GCOError
from cli.output import OutputFormatter, StructuredOutputGroup, print_error_line

#: Messages a command builds: plain, non-ASCII, and carrying an ANSI escape
#: (which ``click.echo`` strips off a non-terminal and ``print`` does not).
MESSAGES = [
    "Endpoint 'my-llm' not found",
    "Région eu-west-3: café ✓ — 3 × g5.xlarge",
    "\x1b[31mred\x1b[0m text from an upstream error",
]

#: The root ``-o`` values: the configured default (table), JSON and YAML.
OUTPUT_MODES: list[list[str]] = [[], ["--output", "json"], ["--output", "yaml"]]


def _root(message: str) -> click.Group:
    """A root group like ``cli.main.cli``, with the old error shape and the new one.

    Each failing command writes a line to stdout first, so the JSON and YAML
    runs show the captured stdout being replayed around the error.
    """

    @click.group(cls=StructuredOutputGroup)
    @click.option("--output", "-o", "output_format", type=click.Choice(["table", "json", "yaml"]))
    @click.pass_context
    def root(ctx: click.Context, output_format: str | None) -> None:
        ctx.obj = GCOConfig(output_format=output_format or "table")

    @root.command()
    @click.pass_obj
    def printed(config: GCOConfig) -> None:
        """The shape the migration replaced: print the error, then exit 1."""
        click.echo("partial result")
        OutputFormatter(config).print_error(message)
        sys.exit(1)

    @root.command()
    def raised() -> None:
        click.echo("partial result")
        raise GCOError(message)

    @root.command()
    def helper() -> None:
        """Raised further down the call stack than the command itself."""
        click.echo("partial result")
        _fail_deep_in_a_helper(message)

    @root.command()
    def unexpected() -> None:
        raise RuntimeError("a bug")

    return root


def _fail_deep_in_a_helper(message: str) -> None:
    def inner() -> None:
        raise GCOError(message)

    inner()


def _observed(result: Any) -> tuple[int, str, str, str]:
    return result.exit_code, result.stdout, result.stderr, result.output


@pytest.mark.parametrize("message", MESSAGES)
@pytest.mark.parametrize("output_format", ["table", "json", "yaml"])
def test_show_writes_what_print_error_writes(
    capsys: pytest.CaptureFixture[str], message: str, output_format: str
) -> None:
    OutputFormatter(GCOConfig(output_format=output_format)).print_error(message)
    printed = capsys.readouterr()
    GCOError(message).show()
    shown = capsys.readouterr()
    assert shown == printed
    assert shown.out == ""
    assert shown.err == f"✗ {message}\n"


def test_show_writes_to_the_file_it_is_given(capsys: pytest.CaptureFixture[str]) -> None:
    stream = io.StringIO()
    GCOError("to a file").show(stream)
    assert stream.getvalue() == "✗ to a file\n"
    assert capsys.readouterr() == ("", "")


def test_print_error_line_defaults_to_the_current_stderr(
    capsys: pytest.CaptureFixture[str],
) -> None:
    print_error_line("current stderr")
    assert capsys.readouterr() == ("", "✗ current stderr\n")


def test_the_exit_status_is_one_and_a_subclass_can_set_another() -> None:
    class Refused(GCOError):
        exit_code = 3

    error = GCOError("failed")
    assert isinstance(error, click.ClickException)
    assert (error.exit_code, error.message, str(error)) == (1, "failed", "failed")
    assert Refused("refused").exit_code == 3


@pytest.mark.parametrize("message", MESSAGES)
@pytest.mark.parametrize("mode", OUTPUT_MODES, ids=["table", "json", "yaml"])
@pytest.mark.parametrize("command", ["raised", "helper"])
def test_raising_matches_printing_and_exiting(message: str, mode: list[str], command: str) -> None:
    """Same stdout, stderr, interleaved output and exit status as the old shape."""
    root = _root(message)
    before = CliRunner().invoke(root, [*mode, "printed"])
    after = CliRunner().invoke(root, [*mode, command])
    assert _observed(after) == _observed(before)
    assert after.exit_code == 1
    assert after.stdout == "partial result\n"
    assert after.stderr == f"✗ {message}\n"
    assert isinstance(after.exception, SystemExit)


@pytest.mark.parametrize("mode", OUTPUT_MODES, ids=["table", "json", "yaml"])
def test_a_subclass_exit_status_reaches_the_shell(mode: list[str]) -> None:
    class Refused(GCOError):
        exit_code = 3

    root = _root("unused")

    @root.command()
    def refuse() -> None:
        raise Refused("refused")

    result = CliRunner().invoke(root, [*mode, "refuse"])
    assert (result.exit_code, result.stdout, result.stderr) == (3, "", "✗ refused\n")


def test_unexpected_exceptions_are_not_turned_into_error_lines() -> None:
    result = CliRunner().invoke(_root("unused"), ["unexpected"])
    assert isinstance(result.exception, RuntimeError)
    assert str(result.exception) == "a bug"
    assert result.exit_code == 1
    assert "✗" not in result.output


def test_outside_standalone_mode_the_error_reaches_the_caller() -> None:
    """``standalone_mode=False`` hands the exception to whoever embeds the CLI."""
    with pytest.raises(GCOError, match=r"^not shown$"):
        _root("not shown").main(["raised"], standalone_mode=False)
