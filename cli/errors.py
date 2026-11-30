"""Expected CLI failures: raise :class:`GCOError` instead of printing and exiting.

A command that cannot do what it was asked, for a reason the user can act on
(a resource that does not exist, a value the API refused, a call that
failed), raises ``GCOError("<message>")`` from wherever the failure is found:
the command itself or any helper it calls. Click's standalone mode catches it
at the top of the call stack, which covers ``gco`` run as the console script,
``python -m cli.main`` and a ``CliRunner``. Click then prints the message the
way :meth:`cli.output.OutputFormatter.print_error` does (``✗ <message>`` on
stderr, the same in table, JSON and YAML output) and exits with status 1.

A failure that exits with another status raises a subclass named for the
reason. It prints the same line and exits with the subclass's ``exit_code``:

* :class:`GCOUsageError` exits 2: the command cannot run as it was invoked.
* A status that one command documents has its own subclass, defined beside
  the command. ``gco jobs submit --wait`` raises ``JobFailedError`` (3) and
  ``JobWaitTimeoutError`` (4) from :mod:`cli.commands.jobs_cmd`, for example.

Only expected failures belong here. An unexpected exception still ends in a
traceback, so a bug is reported as one.

A ``GCOError`` is an ``Exception``, so an ``except Exception`` between the
``raise`` and Click catches it, and that handler's own message replaces this
one. A ``try`` whose body can raise it lets it through first::

    try:
        ...
    except GCOError:
        raise
    except Exception as exc:
        raise GCOError(f"Failed to ...: {exc}") from exc
"""

from typing import IO, Any

import click

from .output import print_error_line


class GCOError(click.ClickException):
    """An expected failure: Click prints ``✗ <message>`` to stderr and exits 1.

    The exit status is the class's ``exit_code``, 1 as for every
    ``ClickException``. A failure that needs another status is a subclass
    named for the reason that sets its own ``exit_code``, as
    :class:`GCOUsageError` sets 2.
    """

    def show(self, file: IO[Any] | None = None) -> None:
        """Print the message the way ``OutputFormatter.print_error`` does."""
        print_error_line(self.format_message(), file)


class GCOUsageError(GCOError):
    """The command cannot run as it was invoked: ``✗ <message>`` and exit status 2.

    Options that conflict, a setting in the environment that the command
    cannot use, or a command group that is switched off: the user has to
    change how they run the command. 2 is the status Click gives its own
    usage errors, but unlike :class:`click.UsageError` this prints the message
    alone, with no usage line and no ``--help`` hint.
    """

    exit_code = 2
