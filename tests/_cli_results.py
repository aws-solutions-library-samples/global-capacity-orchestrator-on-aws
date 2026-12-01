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
    ``print_error`` calls) come first. The ``✗`` line that ends stderr when
    the run exited with a failure comes last: the one Click prints for a
    raised ``GCOError`` once the command has stopped. Click prints it after
    leaving its ``except`` block (from 8.5.1), so the run's ``SystemExit``
    does not carry the ``GCOError``, and the message is read from stderr.

    A ``SystemExit`` that does carry a ``GCOError`` as its ``__context__``
    came from a handler in the command that caught the error and exited
    itself; this checks that the handler printed it, as the last line of
    stderr.
    """
    messages: list[str] = []
    if formatter is not None:
        messages = [call.args[0] for call in formatter.print_error.call_args_list]
    caught = getattr(result.exception, "__context__", None)
    if isinstance(caught, GCOError):
        assert result.stderr.endswith(f"✗ {caught.message}\n"), result.stderr
        messages.append(caught.message)
    elif isinstance(result.exception, SystemExit) and result.exit_code != 0:
        shown = _last_error(result.stderr)
        if shown is not None:
            messages.append(shown)
    return messages


def _last_error(stderr: str) -> str | None:
    """The message of the last ``✗`` line of ``stderr``, with the lines after it.

    A message with line breaks prints as one ``✗`` line and its continuation
    lines, so everything from the last ``✗`` to the end is the message.
    """
    _, marker, message = f"\n{stderr}".rpartition("\n✗ ")
    return message.removesuffix("\n") if marker else None
