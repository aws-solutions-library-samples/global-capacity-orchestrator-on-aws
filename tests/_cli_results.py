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
    that Click printed it, as the last line of stderr. A ``✗`` line the
    command printed itself before exiting is not a raised error and is left
    out, as before.

    A ``SystemExit`` that carries a ``GCOError`` as its ``__context__`` came
    from a handler in the command that caught the error and exited itself;
    that handler must have printed it, as the last line of stderr.
    """
    messages: list[str] = []
    if formatter is not None:
        messages = [call.args[0] for call in formatter.print_error.call_args_list]
    raised = getattr(result.exception, "__context__", None)
    if not isinstance(raised, GCOError):
        raised = _error_click_showed(result)
    if raised is not None:
        assert result.stderr.endswith(f"✗ {raised.message}\n"), result.stderr
        messages.append(raised.message)
    return messages


def _error_click_showed(result: Result) -> GCOError | None:
    """The ``GCOError`` that Click's ``main`` showed as the run stopped, if any.

    Click 8.5.1 shows a ``ClickException`` after leaving its ``except`` block,
    so the run's ``SystemExit`` no longer carries it: ``main`` keeps the
    exception's bound ``show`` in a local named ``report``, calls it, then
    calls ``sys.exit``. The traceback ``CliRunner`` records keeps that frame,
    and ``report.__self__`` is the exception. A Click release that renames the
    local makes every raised error read as missing, and the tests that expect
    one fail.
    """
    traceback = result.exc_info[2] if result.exc_info else None
    while traceback is not None:
        frame = traceback.tb_frame
        if frame.f_code.co_name == "main" and frame.f_globals.get("__name__") == "click.core":
            shown = getattr(frame.f_locals.get("report"), "__self__", None)
            return shown if isinstance(shown, GCOError) else None
        traceback = traceback.tb_next
    return None
