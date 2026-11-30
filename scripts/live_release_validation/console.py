"""Where a run's console output goes once its terminal is gone.

A run started from a terminal prints its progress there, and every command it
starts inherits the same standard output and standard error. When the
terminal closes (its window is closed, an SSH session drops), every write to
it fails with ``EIO``, and once macOS revokes it ``fstat`` fails too, which
stops every Python child at startup. The runner's prints and the stack
manager's then raised inside the cleanup the hangup started, which recorded
the cleanup as failed or stopped it, and the deployment stayed up.

:class:`RunConsole` moves file descriptors 1 and 2 to
``console-after-hangup.log`` in the run's report directory once the terminal
is gone. On ``SIGHUP`` it moves the descriptors that were a terminal when the
run started. At any time it moves a descriptor that a write fails on with one
of :data:`CONSOLE_GONE_ERRNOS`, as writes to a gone terminal or to a pipe
without a reader fail, and a pipe that ``poll`` finds without a reader (a
write of no bytes cannot tell on Linux). ``dup2`` moves the descriptors themselves, so the
runner's prints, the stack manager's and every command started afterwards
write to the log, which receives what the console would have shown and
nothing else. A command already running keeps the terminal it started with.
"""

from __future__ import annotations

import errno
import io
import os
import select
import stat
import sys
import threading
from collections.abc import Buffer, Iterable, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any, TypeIs

from .artifact_io import CONSOLE_LOG_FILENAME, open_private_append
from .models import utc_now

#: What a write to a console that is gone fails with: a closed or revoked
#: terminal (``EIO``, or ``ENXIO`` for a device that went away), a descriptor
#: that no longer works (``EBADF``), and a pipe whose reader exited (``EPIPE``,
#: as when the ``tee`` a run was piped to ended with the terminal).
CONSOLE_GONE_ERRNOS = frozenset({errno.EIO, errno.ENXIO, errno.EBADF, errno.EPIPE})

#: The cause recorded for a pipe ``poll`` finds without a reader (see ``RunConsole._gone``).
NO_READER_CAUSE = "its pipe has no reader (EPIPE)"

#: A run's console: each descriptor, and the ``sys`` stream that writes to it.
CONSOLE_STREAMS: Mapping[int, str] = {1: "stdout", 2: "stderr"}

_TITLES = {"stdout": "standard output", "stderr": "standard error"}


class RunConsole:
    """A run's standard output and standard error, and where they go once its terminal is gone.

    :meth:`install` and :meth:`uninstall` bracket the run. :meth:`hangup` (the
    runner's ``SIGHUP`` handler calls it), :meth:`check` and a failed write move
    descriptors to the log, and :meth:`record` describes what moved, for the
    report. Moving only opens the log and works on descriptors, and never
    raises, so the signal handler may move whatever the code it interrupted
    was writing.
    """

    def __init__(self, report_dir: Path, *, streams: Mapping[int, str] = CONSOLE_STREAMS) -> None:
        self.log_path = Path(report_dir) / CONSOLE_LOG_FILENAME
        self._streams = dict(streams)
        # Reentrant: the SIGHUP handler runs on the main thread, maybe mid-move.
        self._lock = threading.RLock()
        #: Each descriptor that was open when the run started: was it a terminal then?
        self._watched: dict[int, bool] = {}
        #: Each descriptor moved to the log: since when, and why.
        self._moved: dict[int, tuple[str, str]] = {}
        #: What install() replaced: the ``sys`` attribute, its stream, the replacement.
        self._replaced: list[tuple[str, Any, io.TextIOWrapper]] = []

    def install(self) -> None:
        """Watch the console for the run (POSIX).

        Notes which descriptors are open and which are a terminal (a revoked
        terminal no longer says it is one), and puts ``sys.stdout`` and
        ``sys.stderr``, when they are the interpreter's own streams on their
        descriptors, on a file whose failed writes move to the log.
        """
        if os.name != "posix":
            return
        for fd, name in self._streams.items():
            if _is_open(fd):
                self._watched[fd] = os.isatty(fd)
                self._replace_stream(fd, name)

    def uninstall(self) -> None:
        """Give back the ``sys`` streams install() replaced; a moved descriptor stays moved."""
        while self._replaced:
            name, original, replacement = self._replaced.pop()
            with suppress(OSError, ValueError):
                replacement.flush()
            if getattr(sys, name) is replacement:
                setattr(sys, name, original)

    def hangup(self) -> None:
        """The terminal is gone (``SIGHUP``): move what was a terminal, and whatever else is gone."""
        with self._lock:
            self._move(
                self._gone()
                | {fd: "SIGHUP" for fd, was_terminal in self._watched.items() if was_terminal}
            )

    def check(self) -> None:
        """Move each descriptor that a write of no bytes fails on as on a gone console."""
        with self._lock:
            self._move(self._gone())

    def moved_after_failed_write(self, fd: int, error: OSError) -> bool:
        """Whether ``fd`` writes to the log now, after a write to it failed with ``error``."""
        if error.errno not in CONSOLE_GONE_ERRNOS:
            return False
        with self._lock:
            self._move(self._gone() | {fd: _cause(error)})
            return fd in self._moved

    def record(self) -> dict[str, Any] | None:
        """The report's note of what moved to the log, or ``None`` when nothing did."""
        with self._lock:
            if not self._moved:
                return None
            return {
                "path": str(self.log_path),
                "streams": [
                    {"stream": self._streams[fd], "since": since, "cause": cause}
                    for fd, (since, cause) in sorted(self._moved.items())
                ],
            }

    def _replace_stream(self, fd: int, name: str) -> None:
        current = getattr(sys, name, None)
        if not _interpreter_stream(current, getattr(sys, f"__{name}__", None), fd):
            # Not the interpreter's stream on ``fd`` (a test's capture, say): left alone.
            return
        with suppress(OSError):
            current.flush()
        replacement = io.TextIOWrapper(
            io.BufferedWriter(_ConsoleFile(fd, self, name)),
            encoding=current.encoding,
            errors=current.errors,
            newline="\n",
            line_buffering=current.line_buffering,
            write_through=current.write_through,
        )
        setattr(sys, name, replacement)
        self._replaced.append((name, current, replacement))

    def _gone(self) -> dict[int, str]:
        """Each watched descriptor not yet moved that a write of no bytes fails on as on a gone console.

        Linux takes a write of no bytes to a pipe without a reader, so a pipe
        is also asked with ``poll``, which reports that pipe as an error there.
        """
        gone: dict[int, str] = {}
        for fd in self._watched:
            if fd in self._moved:
                continue
            try:
                os.write(fd, b"")
            except OSError as exc:
                if exc.errno in CONSOLE_GONE_ERRNOS:
                    gone[fd] = _cause(exc)
                continue
            if _pipe_without_reader(fd):
                gone[fd] = NO_READER_CAUSE
        return gone

    def _move(self, causes: Mapping[int, str]) -> None:
        """Point each descriptor of ``causes`` at the log, and say so there and on what still works."""
        pending = {
            fd: cause
            for fd, cause in causes.items()
            if fd in self._watched and fd not in self._moved
        }
        if not pending:
            return
        try:
            log = open_private_append(self.log_path)
        except OSError, ValueError, RuntimeError:
            # No safe log: the descriptors stay, and their writes fail as before.
            return
        try:
            since = utc_now()
            why = "; ".join(sorted(set(pending.values())))
            streams = _continue(name for fd, name in self._streams.items() if fd in pending)
            _try_write(log, f"[console] {since}: {why}; {streams} here.\n")
            notice = f"[console] {since}: {why}; {streams} in {self.log_path}\n"
            for fd, cause in pending.items():
                # A terminal that still works (a SIGHUP sent by hand) says where its output went.
                _try_write(fd, notice)
                with suppress(OSError):
                    os.dup2(log, fd)
                    self._moved[fd] = (since, cause)
            for fd in self._watched:
                if fd not in self._moved:
                    _try_write(fd, notice)
        finally:
            os.close(log)


class _ConsoleFile(io.FileIO):
    """The descriptor under ``sys.stdout`` or ``sys.stderr`` during a run.

    A write the gone console refuses moves the descriptor to the log and is
    made again there. A failed ``write(2)`` wrote nothing and the buffered
    layers above never see the error, so nothing is lost or written twice.
    """

    def __init__(self, fd: int, console: RunConsole, name: str) -> None:
        super().__init__(fd, "w", closefd=False)
        self.name = f"<{name}>"
        self._console = console

    def write(self, data: Buffer, /) -> int:
        try:
            return super().write(data)
        except OSError as exc:
            if not self._console.moved_after_failed_write(self.fileno(), exc):
                raise
        return super().write(data)


def _interpreter_stream(stream: Any, original: Any, fd: int) -> TypeIs[io.TextIOWrapper]:
    """Whether ``stream`` is the interpreter's own text stream over a plain file on ``fd``."""
    if stream is None or stream is not original or not isinstance(stream, io.TextIOWrapper):
        return False
    if not isinstance(getattr(stream.buffer, "raw", None), io.FileIO):
        return False
    try:
        return stream.fileno() == fd
    except OSError, ValueError:
        return False


def _pipe_without_reader(fd: int) -> bool:
    """Whether ``fd`` is a pipe that ``poll`` reports an error on: on Linux, its reader exited."""
    try:
        if not stat.S_ISFIFO(os.fstat(fd).st_mode):
            return False
    except OSError:
        return False
    poller = select.poll()
    poller.register(fd, select.POLLOUT)
    events = poller.poll(0)
    return bool(events) and bool(events[0][1] & select.POLLERR)


def _is_open(fd: int) -> bool:
    try:
        os.get_inheritable(fd)
    except OSError:
        return False
    return True


def _cause(error: OSError) -> str:
    """``a write failed with EIO (Input/output error)``."""
    code = errno.errorcode.get(error.errno or 0, str(error.errno))
    return f"a write failed with {code} ({error.strerror})"


def _continue(names: Iterable[str]) -> str:
    """``standard output and standard error continue``, or one stream that ``continues``."""
    titles = [_TITLES.get(name, name) for name in names]
    if len(titles) == 1:
        return f"{titles[0]} continues"
    return f"{' and '.join(titles)} continue"


def _try_write(fd: int, text: str) -> None:
    with suppress(OSError):
        os.write(fd, text.encode("utf-8", "replace"))
