"""The CLI error boundary in `cli/errors.py`: a command that raises `GCOError`
prints exactly what `OutputFormatter.print_error` followed by `sys.exit(1)`
printed. `GCOError.show()` and `print_error` write the same `✗ <message>` line
to stderr (non-ASCII and escape sequences kept as they are, as `print` keeps
them and `click.echo` would not); a command that raises it and one that prints
and exits produce the same stdout, stderr, interleaved output and exit status
through `CliRunner` in table, JSON and YAML mode, including the stdout a JSON
run replays on failure; the exit status is 1 and a subclass can set another.
`GCOUsageError` prints the same line and exits 2, as printing the error and
exiting 2 did, with none of the usage text `click.UsageError` adds.
A real `gco` command that raises it (`gco queue submit` refusing a spot price
cap without an instance type) shows it the same way under `CliRunner`, run as
the console script and as `python -m cli.main`. A "not found" raised inside a
`try` that ends in `except Exception` (the inference endpoint commands,
`capacity instance-info`, `stacks status`, `webhooks get`) keeps its own
message, as the `except GCOError: raise` ahead of that handler lets it
through. `gco tasks show`, `gco tasks tail` and the switched-off `gco mission`
and `gco swarm` groups, which printed their errors without the `✗` prefix,
print that line now, with the same exit statuses. Unexpected exceptions are
left alone: they reach `CliRunner` as the exception, with nothing printed for
them.
Also pins `tests/_cli_results.error_messages`, which tests that mock the
formatter use to read both kinds of error.
"""

from __future__ import annotations

import io
import os
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import click
import pytest
from click.testing import CliRunner

from cli.config import GCOConfig
from cli.errors import GCOError, GCOUsageError
from cli.output import OutputFormatter, StructuredOutputGroup, print_error_line
from tests._cli_results import error_messages

ROOT = Path(__file__).resolve().parent.parent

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


def test_the_usage_error_is_a_gco_error_that_exits_2() -> None:
    error = GCOUsageError("Pass either --a or --b, not both.")
    assert isinstance(error, GCOError)
    assert not isinstance(error, click.UsageError)
    assert (error.exit_code, error.message) == (2, "Pass either --a or --b, not both.")


@pytest.mark.parametrize("message", MESSAGES)
@pytest.mark.parametrize("mode", OUTPUT_MODES, ids=["table", "json", "yaml"])
def test_a_usage_error_matches_printing_and_exiting_2(message: str, mode: list[str]) -> None:
    """The message alone, exit status 2: no usage line, no ``--help`` hint."""
    root = _root(message)

    @root.command("printed-2")
    @click.pass_obj
    def printed_2(config: GCOConfig) -> None:
        click.echo("partial result")
        OutputFormatter(config).print_error(message)
        sys.exit(2)

    @root.command("raised-2")
    def raised_2() -> None:
        click.echo("partial result")
        raise GCOUsageError(message)

    before = CliRunner().invoke(root, [*mode, "printed-2"])
    after = CliRunner().invoke(root, [*mode, "raised-2"])
    assert _observed(after) == _observed(before)
    assert (after.exit_code, after.stdout, after.stderr) == (
        2,
        "partial result\n",
        f"✗ {message}\n",
    )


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


#: What ``gco queue submit`` says when ``--max-spot-price`` comes without
#: ``--spot-instance-type``: a GCOError raised before any AWS call.
GATE_MESSAGE = "max_spot_price and spot_instance_type must be provided together"

#: The code the ``gco`` console script runs (pip writes ``sys.exit(main())``
#: for ``gco = "cli.main:main"``), and ``python -m cli.main``.
ENTRY_POINTS = {
    "console-script": [
        sys.executable,
        "-c",
        "import sys; from cli.main import main; sys.exit(main())",
    ],
    "python-m": [sys.executable, "-m", "cli.main"],
}


def _gate_argv(manifest: Path) -> list[str]:
    return ["queue", "submit", str(manifest), "-r", "us-east-1", "--max-spot-price", "0.5"]


@pytest.fixture
def manifest(tmp_path: Path) -> Path:
    path = tmp_path / "job.yaml"
    path.write_text("apiVersion: batch/v1\nkind: Job\n", encoding="utf-8")
    return path


def test_the_console_script_is_cli_main_main() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["scripts"]["gco"] == "cli.main:main"


@pytest.mark.parametrize("mode", OUTPUT_MODES, ids=["table", "json", "yaml"])
def test_a_real_command_raises_it_under_cli_runner(manifest: Path, mode: list[str]) -> None:
    from cli.main import cli

    shown: list[GCOError] = []
    real_show = GCOError.show

    def spy(self: GCOError, file: Any = None) -> None:
        shown.append(self)
        real_show(self, file)

    # Click shows the error after leaving its ``except`` block (from 8.5.1),
    # so the SystemExit no longer names it; the spy sees Click show it.
    with patch.object(GCOError, "show", spy):
        result = CliRunner().invoke(cli, [*mode, *_gate_argv(manifest)])
    assert (result.exit_code, result.stdout, result.stderr) == (1, "", f"✗ {GATE_MESSAGE}\n")
    assert isinstance(result.exception, SystemExit)
    assert [error.message for error in shown] == [GATE_MESSAGE]


@pytest.mark.parametrize("mode", OUTPUT_MODES[:2], ids=["table", "json"])
@pytest.mark.parametrize("entry_point", sorted(ENTRY_POINTS))
def test_the_entry_points_show_it_and_exit_1(
    manifest: Path, tmp_path: Path, entry_point: str, mode: list[str]
) -> None:
    completed = subprocess.run(
        [*ENTRY_POINTS[entry_point], *mode, *_gate_argv(manifest)],
        capture_output=True,
        text=True,
        cwd=ROOT,
        env={**os.environ, "HOME": str(tmp_path)},
        timeout=120,
        check=False,
    )
    assert (completed.returncode, completed.stdout, completed.stderr) == (
        1,
        "",
        f"✗ {GATE_MESSAGE}\n",
    )


class TestErrorMessages:
    """``error_messages`` reads the mock's errors first, then a raised one."""

    @staticmethod
    def _run(raise_after: bool) -> tuple[Any, MagicMock]:
        formatter = MagicMock()

        @click.command()
        def command() -> None:
            formatter.print_error("printed first")
            if raise_after:
                raise GCOError("raised last")
            sys.exit(1)

        return CliRunner().invoke(command, []), formatter

    def test_printed_then_raised(self) -> None:
        result, formatter = self._run(raise_after=True)
        assert error_messages(result, formatter) == ["printed first", "raised last"]
        assert error_messages(result) == ["raised last"]

    def test_printed_only(self) -> None:
        result, formatter = self._run(raise_after=False)
        assert error_messages(result, formatter) == ["printed first"]
        assert error_messages(result) == []

    def test_a_raised_message_with_line_breaks_is_read_whole(self) -> None:
        @click.command()
        def command() -> None:
            raise GCOError("first line\nsecond line")

        result = CliRunner().invoke(command, [])
        assert result.stderr == "✗ first line\nsecond line\n"
        assert error_messages(result) == ["first line\nsecond line"]

    def test_a_handler_that_shows_the_error_and_exits_is_read(self) -> None:
        @click.command()
        def command() -> None:
            try:
                raise GCOError("shown by the handler")
            except GCOError as error:
                error.show()
                sys.exit(1)

        result = CliRunner().invoke(command, [])
        assert isinstance(result.exception, SystemExit)
        assert isinstance(result.exception.__context__, GCOError)
        assert error_messages(result) == ["shown by the handler"]

    def test_an_error_line_printed_before_exiting_is_not_a_raised_error(self) -> None:
        """Only an error Click showed counts: the same bytes printed by hand do not."""

        @click.command()
        def command() -> None:
            print_error_line("printed, not raised")
            sys.exit(1)

        result = CliRunner().invoke(command, [])
        assert result.stderr == "✗ printed, not raised\n"
        assert error_messages(result) == []

    def test_a_run_that_succeeds_reports_no_raised_error(self) -> None:
        @click.command()
        def command() -> None:
            print_error_line("printed, then the command succeeded")

        result = CliRunner().invoke(command, [])
        assert result.exit_code == 0
        assert error_messages(result) == []

    def test_a_raised_error_a_handler_swallowed_fails_the_check(self) -> None:
        """A GCOError that an ``except Exception`` caught and replaced was never shown."""

        @click.command()
        def command() -> None:
            try:
                raise GCOError("never shown")
            except Exception:
                sys.exit(1)

        result = CliRunner().invoke(command, [])
        with pytest.raises(AssertionError):
            error_messages(result)


class _NothingFound:
    """A manager that finds nothing: every method returns None."""

    def __getattr__(self, name: str) -> Any:
        return lambda *args, **kwargs: None


#: Commands whose "not found" check raises GCOError inside a ``try`` that
#: ends in ``except Exception``. The ``except GCOError: raise`` ahead of that
#: handler keeps it from printing the message again under its own prefix.
_NOT_FOUND = "Endpoint 'ep' not found"
NOT_FOUND_INSIDE_A_BROAD_TRY = [
    (["inference", "status", "ep"], _NOT_FOUND),
    (["inference", "scale", "ep", "--replicas", "2"], _NOT_FOUND),
    (["inference", "stop", "ep", "-y"], _NOT_FOUND),
    (["inference", "add-region", "ep", "us-west-2"], _NOT_FOUND),
    (["inference", "remove-region", "ep", "us-west-2", "-y"], _NOT_FOUND),
    (["inference", "update-image", "ep", "--image", "img:1"], _NOT_FOUND),
    (["inference", "invoke", "ep", "--prompt", "hi"], _NOT_FOUND),
    (["inference", "canary", "ep", "--image", "img:1"], _NOT_FOUND),
    (["inference", "promote", "ep", "-y"], _NOT_FOUND),
    (["inference", "rollback", "ep", "-y"], _NOT_FOUND),
    (["inference", "health", "ep"], _NOT_FOUND),
    (["inference", "models", "ep"], _NOT_FOUND),
    (["inference", "set-topology", "ep", "--prefill", "1", "--decode", "1"], _NOT_FOUND),
    (["inference", "configure-store", "ep", "--enable-store"], _NOT_FOUND),
    (["inference", "delete", "ep", "-y"], _NOT_FOUND),
    (
        ["inference", "start", "ep"],
        "Endpoint 'ep' is not a stopped endpoint. If it was deleted or purged, "
        "redeploy it with 'gco inference deploy'.",
    ),
    (
        ["stacks", "status", "gco-us-east-1", "-r", "us-east-1"],
        "Stack gco-us-east-1 not found in us-east-1",
    ),
    (["webhooks", "get", "abc12345"], "Webhook 'abc12345' not found"),
    (
        ["capacity", "instance-info", "p5.48xlarge", "-r", "us-east-1"],
        "Could not describe instance type 'p5.48xlarge' in us-east-1. It may not exist, "
        "or may not be offered in that region — try --region, or "
        "'gco capacity recommend-region'.",
    ),
]


@pytest.mark.parametrize(
    ("argv", "message"),
    NOT_FOUND_INSIDE_A_BROAD_TRY,
    ids=[" ".join(argv[:2]) for argv, _ in NOT_FOUND_INSIDE_A_BROAD_TRY],
)
def test_a_not_found_inside_a_broad_try_keeps_its_own_message(
    argv: list[str], message: str
) -> None:
    from cli.main import cli

    aws = MagicMock()
    aws.call_api.return_value = {"webhooks": [{"id": "another"}]}
    with (
        patch("cli.inference.get_inference_manager", return_value=_NothingFound()),
        patch("cli.stacks.get_stack_manager", return_value=_NothingFound()),
        patch("cli.aws_client.get_aws_client", return_value=aws),
        patch("cli.commands.capacity_cmd.get_capacity_checker", return_value=_NothingFound()),
    ):
        result = CliRunner().invoke(cli, argv)
    assert (result.exit_code, result.stdout, result.stderr) == (1, "", f"✗ {message}\n")


#: Errors these commands printed with ``click.echo(..., err=True)``, without the
#: ``✗`` prefix, until they raised GCOError; the exit statuses are unchanged.
FORMERLY_UNPREFIXED = [
    (["tasks", "show", "ghost"], 1, "Task not found: ghost"),
    (["tasks", "tail", "ghost"], 1, "No log for task: ghost"),
    (
        ["mission", "list"],
        2,
        "Mission tools are gated. Set GCO_ENABLE_MISSION=true (or GCO_ENABLE_ALL_TOOLS=true) "
        "to enable.",
    ),
    (
        ["swarm", "list"],
        2,
        "Swarm tools are gated. Set GCO_ENABLE_SWARM=true (or GCO_ENABLE_ALL_TOOLS=true) "
        "to enable.",
    ),
]


@pytest.fixture
def no_tasks_and_no_feature_flags(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty task status directory, and Mission and Swarm switched off."""
    monkeypatch.setenv("GCO_TASK_STATUS_DIR", str(tmp_path))
    for flag in ("GCO_ENABLE_MISSION", "GCO_ENABLE_SWARM", "GCO_ENABLE_ALL_TOOLS"):
        monkeypatch.delenv(flag, raising=False)
    return tmp_path


@pytest.mark.usefixtures("no_tasks_and_no_feature_flags")
@pytest.mark.parametrize("mode", OUTPUT_MODES, ids=["table", "json", "yaml"])
@pytest.mark.parametrize(
    ("argv", "status", "message"),
    FORMERLY_UNPREFIXED,
    ids=[" ".join(argv[:2]) for argv, _, _ in FORMERLY_UNPREFIXED],
)
def test_errors_printed_without_the_prefix_are_error_lines_now(
    argv: list[str], status: int, message: str, mode: list[str]
) -> None:
    from cli.main import cli

    result = CliRunner().invoke(cli, [*mode, *argv])
    assert (result.exit_code, result.stdout, result.stderr) == (status, "", f"✗ {message}\n")


@pytest.mark.parametrize("mode", OUTPUT_MODES, ids=["table", "json", "yaml"])
def test_an_unreadable_task_log_is_an_error_line(
    no_tasks_and_no_feature_flags: Path, mode: list[str]
) -> None:
    from cli.main import cli

    log = no_tasks_and_no_feature_flags / "t-dir.log"
    log.mkdir()
    with pytest.raises(IsADirectoryError) as unreadable:
        log.open(encoding="utf-8")

    result = CliRunner().invoke(cli, [*mode, "tasks", "tail", "t-dir"])
    assert (result.exit_code, result.stdout, result.stderr) == (
        1,
        "",
        f"✗ Failed to read log: {unreadable.value}\n",
    )
