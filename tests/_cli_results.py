"""The error messages a `gco` command printed in a `CliRunner` run.

A command reports an expected failure by raising `GCOError` (`cli/errors.py`),
which Click prints as `✗ <message>` on stderr after the command has stopped,
or by printing through its `OutputFormatter`. A test that mocks the formatter
sees only the second kind on the mock; `error_messages` returns both.
"""

from __future__ import annotations

from typing import Any

from click.testing import Result

from cli.errors import GCOError


def error_messages(result: Result, formatter: Any = None) -> list[str]:
    """Every error message the run printed, in the order it printed them.

    Messages printed through ``formatter`` (a mocked ``OutputFormatter``: its
    ``print_error`` calls) come first. A ``GCOError`` the command raised comes
    last, as Click prints it once the command has stopped; this also checks
    that Click printed it, as the last line of stderr.
    """
    messages: list[str] = []
    if formatter is not None:
        messages = [call.args[0] for call in formatter.print_error.call_args_list]
    raised = getattr(result.exception, "__context__", None)
    if isinstance(raised, GCOError):
        assert result.stderr.endswith(f"✗ {raised.message}\n"), result.stderr
        messages.append(raised.message)
    return messages
