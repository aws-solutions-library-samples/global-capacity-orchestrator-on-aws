"""
The validation harnesses' console once its terminal is gone.
`scripts/live_release_validation/console.py` + `runner.py`: standard output and
standard error, file descriptors 1 and 2, move to `console-after-hangup.log` in
the run's report directory (append, mode 0600) on `SIGHUP` for the descriptors
that were a terminal when the run started, for any descriptor a write fails
on with `EIO`, `ENXIO`, `EBADF` or `EPIPE`, and for a pipe `poll` reports an
error on (Linux takes a write of no bytes to a pipe without a reader); the
failed write is made again there, once. `install` puts `sys.stdout`/`sys.stderr` on that write only when they are
the interpreter's own streams (a test's capture is left alone), a stream that
still works hears where the output went, nothing moves without a safe log, and
the report's cleanup record names the log. End to end, in child processes: a
stand-in harness (the real runner, stub actions, a stub cleanup that prints and
starts a Python child) whose terminal is hung up (and revoked, where `revoke(2)`
exists) and then sent `SIGHUP` twice still tears down, reports `interrupted`
and writes the log, while the same run without the move fails its cleanup with
`EIO`; a failed write moves the console without any signal; a harness started
under `nohup` keeps `SIGHUP` ignored and still handles `SIGTERM`.
"""

from __future__ import annotations

import contextlib
import errno
import io
import json
import os
import select
import shutil
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from scripts.live_release_validation import console
from scripts.live_release_validation.artifact_io import CONSOLE_LOG_FILENAME
from tests.test_live_validation_runner_actions import _revoke, _WindowsLikeOs

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX descriptors and signals")

_REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def no_sys_streams(monkeypatch: pytest.MonkeyPatch) -> None:
    """``sys`` as console.py sees it has no streams unless a test gives it some.

    So no test replaces this process's own ``sys.stdout`` or ``sys.stderr``.
    """
    monkeypatch.setattr(console, "sys", SimpleNamespace())


@pytest.fixture
def report_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "report"
    directory.mkdir(mode=0o700)
    return directory


@pytest.fixture
def descriptors() -> Iterator[list[int]]:
    """Descriptors a test opens; every one is closed afterwards."""
    opened: list[int] = []
    yield opened
    for fd in opened:
        with contextlib.suppress(OSError):
            os.close(fd)


def _pipe(descriptors: list[int]) -> tuple[int, int]:
    read_end, write_end = os.pipe()
    descriptors.extend((read_end, write_end))
    return read_end, write_end


def _terminal(descriptors: list[int]) -> tuple[int, int]:
    master, terminal = os.openpty()
    descriptors.extend((master, terminal))
    return master, terminal


def _read_available(fd: int) -> bytes:
    data = b""
    while select.select([fd], [], [], 0.2)[0]:
        chunk = os.read(fd, 65536)
        if not chunk:
            break
        data += chunk
    return data


def _log(report_dir: Path) -> str:
    return (report_dir / CONSOLE_LOG_FILENAME).read_text(encoding="utf-8")


def _flush_into_devnull(stream: io.TextIOWrapper, fd: int) -> None:
    """Empty what ``stream`` still holds, so it never reaches a later test's descriptor."""
    devnull = os.open(os.devnull, os.O_WRONLY)
    try:
        os.dup2(devnull, fd)
    finally:
        os.close(devnull)
    stream.flush()


class _OsWithFailingWrites:
    """``os`` as console.py sees it, with every write to some descriptors failing."""

    def __init__(
        self,
        failures: dict[int, int],
        *,
        dup2_error: int | None = None,
        fstat_error: int | None = None,
    ) -> None:
        self.failures = failures
        self.dup2_error = dup2_error
        self.fstat_error = fstat_error

    def write(self, fd: int, data: bytes) -> int:
        if fd in self.failures:
            code = self.failures[fd]
            raise OSError(code, os.strerror(code))
        return os.write(fd, data)

    def dup2(self, fd: int, fd2: int) -> int:
        if self.dup2_error is not None:
            raise OSError(self.dup2_error, os.strerror(self.dup2_error))
        return os.dup2(fd, fd2)

    def fstat(self, fd: int) -> os.stat_result:
        if self.fstat_error is not None:
            raise OSError(self.fstat_error, os.strerror(self.fstat_error))
        return os.fstat(fd)

    def __getattr__(self, attribute: str) -> Any:
        return getattr(os, attribute)


class _Poller:
    """A ``select.poll`` object that reports ``events`` for each descriptor (``None``: none ready)."""

    def __init__(self, events: int | None) -> None:
        self._events = events
        self._fds: list[int] = []

    def register(self, fd: int, _mask: int) -> None:
        self._fds.append(fd)

    def poll(self, _timeout: float) -> list[tuple[int, int]]:
        if self._events is None:
            return []
        return [(fd, self._events) for fd in self._fds]


def _select_reporting(events: int | None) -> SimpleNamespace:
    """``select`` as console.py sees it, with ``poll`` reporting ``events``, as Linux's does."""
    return SimpleNamespace(
        POLLOUT=select.POLLOUT, POLLERR=select.POLLERR, poll=lambda: _Poller(events)
    )


def _interpreter_like_stream(fd: int, **options: Any) -> io.TextIOWrapper:
    """A text stream built the way the interpreter builds ``sys.stdout``."""
    raw = io.FileIO(fd, "w", closefd=False)
    return io.TextIOWrapper(
        io.BufferedWriter(raw), encoding="utf-8", errors="strict", newline="\n", **options
    )


def _fake_sys(stream: Any, original: Any = None) -> SimpleNamespace:
    """``sys`` as console.py sees it: ``stdout`` and ``__stdout__`` only."""
    return SimpleNamespace(stdout=stream, __stdout__=stream if original is None else original)


class TestInstall:
    def test_it_watches_the_open_descriptors_and_notes_the_terminals(
        self, report_dir: Path, descriptors: list[int]
    ) -> None:
        _master, terminal = _terminal(descriptors)
        _read_end, write_end = _pipe(descriptors)
        closed = os.dup(write_end)
        os.close(closed)
        run_console = console.RunConsole(
            report_dir, streams={terminal: "stdout", write_end: "stderr", closed: "other"}
        )

        run_console.install()

        assert run_console._watched == {terminal: True, write_end: False}
        assert run_console._replaced == []

    def test_off_posix_it_watches_nothing(
        self, report_dir: Path, descriptors: list[int], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _read_end, write_end = _pipe(descriptors)
        monkeypatch.setattr(console, "os", _WindowsLikeOs())
        run_console = console.RunConsole(report_dir, streams={write_end: "stdout"})

        run_console.install()
        run_console.hangup()

        assert run_console._watched == {}
        assert run_console.record() is None
        assert not (report_dir / CONSOLE_LOG_FILENAME).exists()

    def test_the_interpreters_own_stream_is_replaced_and_given_back(
        self, report_dir: Path, descriptors: list[int], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        read_end, write_end = _pipe(descriptors)
        original = _interpreter_like_stream(write_end, line_buffering=True, write_through=False)
        original.write("pending")
        fake_sys = _fake_sys(original)
        monkeypatch.setattr(console, "sys", fake_sys)
        run_console = console.RunConsole(report_dir, streams={write_end: "stdout"})

        run_console.install()

        replacement = fake_sys.stdout
        assert replacement is not original
        assert fake_sys.__stdout__ is original
        # What the original held reached the pipe before the swap.
        assert _read_available(read_end) == b"pending"
        assert isinstance(replacement.buffer.raw, console._ConsoleFile)
        assert replacement.buffer.raw.name == "<stdout>"
        assert replacement.buffer.raw.fileno() == write_end
        assert (replacement.encoding, replacement.errors) == ("utf-8", "strict")
        assert (replacement.line_buffering, replacement.write_through) == (True, False)
        replacement.write("through the replacement\n")
        assert _read_available(read_end) == b"through the replacement\n"

        replacement.write("unflushed")
        run_console.uninstall()

        assert fake_sys.stdout is original
        assert _read_available(read_end) == b"unflushed"
        assert run_console._replaced == []

    def test_uninstall_leaves_a_stream_installed_after_the_run_began(
        self, report_dir: Path, descriptors: list[int], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _read_end, write_end = _pipe(descriptors)
        original = _interpreter_like_stream(write_end)
        fake_sys = _fake_sys(original)
        monkeypatch.setattr(console, "sys", fake_sys)
        run_console = console.RunConsole(report_dir, streams={write_end: "stdout"})
        run_console.install()
        someone_elses = io.StringIO()
        fake_sys.stdout = someone_elses

        run_console.uninstall()

        assert fake_sys.stdout is someone_elses

    def test_a_flush_that_fails_at_install_still_replaces_the_stream(
        self, report_dir: Path, descriptors: list[int], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        read_end, write_end = _pipe(descriptors)
        original = _interpreter_like_stream(write_end)
        original.write("held")
        os.close(read_end)
        descriptors.remove(read_end)
        fake_sys = _fake_sys(original)
        monkeypatch.setattr(console, "sys", fake_sys)
        run_console = console.RunConsole(report_dir, streams={write_end: "stdout"})

        run_console.install()

        assert isinstance(fake_sys.stdout.buffer.raw, console._ConsoleFile)
        _flush_into_devnull(original, write_end)

    @pytest.mark.parametrize(
        "kind",
        ["none", "captured", "not-text", "not-a-file", "another-descriptor", "closed"],
    )
    def test_any_other_stream_is_left_alone(
        self,
        kind: str,
        report_dir: Path,
        descriptors: list[int],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _read_end, write_end = _pipe(descriptors)
        _other_read, other_write = _pipe(descriptors)
        own = _interpreter_like_stream(write_end)
        stream: Any = {
            "none": None,
            # pytest's capture: sys.stdout is not sys.__stdout__.
            "captured": io.StringIO(),
            "not-text": io.StringIO(),
            "not-a-file": io.TextIOWrapper(io.BytesIO(), encoding="utf-8"),
            "another-descriptor": _interpreter_like_stream(other_write),
            "closed": _interpreter_like_stream(write_end),
        }[kind]
        if kind == "closed":
            stream.close()
        fake_sys = _fake_sys(stream, own if kind == "captured" else stream)
        monkeypatch.setattr(console, "sys", fake_sys)
        run_console = console.RunConsole(report_dir, streams={write_end: "stdout"})

        run_console.install()

        assert fake_sys.stdout is stream
        assert run_console._replaced == []
        assert run_console._watched == {write_end: False}


class TestMoving:
    def test_a_hangup_moves_what_was_a_terminal_even_while_it_still_works(
        self, report_dir: Path, descriptors: list[int]
    ) -> None:
        """A SIGHUP says the terminal is gone; one sent by hand still finds it working."""
        master, terminal = _terminal(descriptors)
        # The shell keeps the terminal open; closing its last descriptor would
        # discard what the master has not read yet.
        descriptors.append(os.dup(terminal))
        read_end, write_end = _pipe(descriptors)
        run_console = console.RunConsole(
            report_dir, streams={terminal: "stdout", write_end: "stderr"}
        )
        run_console.install()

        run_console.hangup()

        log_path = report_dir / CONSOLE_LOG_FILENAME
        notice = f"SIGHUP; standard output continues in {log_path}"
        assert notice in _read_available(master).decode()
        # Output that still works, the pipe here, hears where the rest went.
        assert notice in _read_available(read_end).decode()
        os.write(terminal, b"after the hangup\n")
        assert _log(report_dir).splitlines()[1:] == ["after the hangup"]
        assert "SIGHUP; standard output continues here." in _log(report_dir).splitlines()[0]
        assert stat.S_IMODE(log_path.stat().st_mode) == 0o600
        record = run_console.record()
        assert record is not None
        assert record["path"] == str(log_path)
        assert [(item["stream"], item["cause"]) for item in record["streams"]] == [
            ("stdout", "SIGHUP")
        ]

    def test_a_hangup_also_moves_whatever_else_is_gone(
        self, report_dir: Path, descriptors: list[int], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _master, terminal = _terminal(descriptors)
        _read_end, write_end = _pipe(descriptors)
        run_console = console.RunConsole(
            report_dir, streams={terminal: "stdout", write_end: "stderr"}
        )
        run_console.install()
        # The tee the run was piped to ended with the terminal.
        monkeypatch.setattr(console, "os", _OsWithFailingWrites({write_end: errno.EPIPE}))

        run_console.hangup()

        record = run_console.record()
        assert record is not None
        # The record lists the streams in descriptor order.
        expected = sorted(
            [
                (terminal, "stdout", "SIGHUP"),
                (write_end, "stderr", "a write failed with EPIPE (Broken pipe)"),
            ]
        )
        assert [(item["stream"], item["cause"]) for item in record["streams"]] == [
            (stream, cause) for _fd, stream, cause in expected
        ]
        header = _log(report_dir).splitlines()[0]
        assert header.endswith(
            ": SIGHUP; a write failed with EPIPE (Broken pipe); "
            "standard output and standard error continue here."
        )

    def test_check_moves_a_descriptor_that_no_longer_takes_writes(
        self, report_dir: Path, descriptors: list[int]
    ) -> None:
        master, terminal = _terminal(descriptors)
        read_end, write_end = _pipe(descriptors)
        run_console = console.RunConsole(
            report_dir, streams={terminal: "stdout", write_end: "stderr"}
        )
        run_console.install()
        run_console.check()
        assert run_console.record() is None

        # The terminal hangs up: a write to it now fails with EIO.
        os.close(master)
        descriptors.remove(master)
        run_console.check()

        record = run_console.record()
        assert record is not None
        assert [(item["stream"], item["cause"]) for item in record["streams"]] == [
            ("stdout", "a write failed with EIO (Input/output error)")
        ]
        assert f"standard output continues in {report_dir / CONSOLE_LOG_FILENAME}" in (
            _read_available(read_end).decode()
        )

    @pytest.mark.parametrize(
        ("events", "moved"),
        [(select.POLLERR, True), (select.POLLOUT, False), (None, False)],
        ids=["error", "writable", "not-ready"],
    )
    def test_check_asks_poll_about_a_pipe_a_write_of_no_bytes_passes(
        self,
        events: int | None,
        moved: bool,
        report_dir: Path,
        descriptors: list[int],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Linux takes a write of no bytes to a pipe without a reader, and its poll reports an error."""
        _read_end, write_end = _pipe(descriptors)
        run_console = console.RunConsole(report_dir, streams={write_end: "stdout"})
        run_console.install()
        monkeypatch.setattr(console, "select", _select_reporting(events))

        run_console.check()

        record = run_console.record()
        if not moved:
            assert record is None
            return
        assert record is not None
        assert [(item["stream"], item["cause"]) for item in record["streams"]] == [
            ("stdout", console.NO_READER_CAUSE)
        ]

    def test_a_descriptor_fstat_fails_on_is_not_taken_for_a_pipe(
        self, report_dir: Path, descriptors: list[int], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _read_end, write_end = _pipe(descriptors)
        run_console = console.RunConsole(report_dir, streams={write_end: "stdout"})
        run_console.install()
        monkeypatch.setattr(console, "os", _OsWithFailingWrites({}, fstat_error=errno.EBADF))
        monkeypatch.setattr(console, "select", _select_reporting(select.POLLERR))

        run_console.check()

        assert run_console.record() is None

    def test_a_write_failing_for_another_reason_moves_nothing(
        self, report_dir: Path, descriptors: list[int], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _read_end, write_end = _pipe(descriptors)
        run_console = console.RunConsole(report_dir, streams={write_end: "stdout"})
        run_console.install()
        monkeypatch.setattr(console, "os", _OsWithFailingWrites({write_end: errno.ENOSPC}))

        run_console.check()
        moved = run_console.moved_after_failed_write(write_end, OSError(errno.ENOSPC, "full"))

        assert moved is False
        assert run_console.record() is None
        assert not (report_dir / CONSOLE_LOG_FILENAME).exists()

    def test_a_descriptor_moves_once(self, report_dir: Path, descriptors: list[int]) -> None:
        _master, terminal = _terminal(descriptors)
        run_console = console.RunConsole(report_dir, streams={terminal: "stdout"})
        run_console.install()

        run_console.hangup()
        first = run_console.record()
        run_console.hangup()
        run_console.check()

        assert run_console.moved_after_failed_write(terminal, OSError(errno.EIO, "gone"))
        assert run_console.record() == first
        assert len(_log(report_dir).splitlines()) == 1

    def test_an_unwatched_descriptor_never_moves(
        self, report_dir: Path, descriptors: list[int]
    ) -> None:
        _master, terminal = _terminal(descriptors)
        run_console = console.RunConsole(report_dir, streams={terminal: "stdout"})

        # Never installed: nothing is watched.
        assert run_console.moved_after_failed_write(terminal, OSError(errno.EIO, "gone")) is False
        run_console.hangup()

        assert run_console.record() is None

    def test_nothing_moves_without_a_safe_log(self, tmp_path: Path, descriptors: list[int]) -> None:
        loose = tmp_path / "loose"
        # Deliberately loose: the log must not be opened there.
        # nosemgrep: python.lang.security.audit.insecure-file-permissions.insecure-file-permissions
        loose.mkdir(mode=0o755)
        _master, terminal = _terminal(descriptors)
        run_console = console.RunConsole(loose, streams={terminal: "stdout"})
        run_console.install()

        run_console.hangup()

        assert run_console.record() is None
        assert run_console.moved_after_failed_write(terminal, OSError(errno.EIO, "gone")) is False
        assert list(loose.iterdir()) == []

    def test_a_descriptor_dup2_cannot_move_stays_unmoved(
        self, report_dir: Path, descriptors: list[int], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _master, terminal = _terminal(descriptors)
        run_console = console.RunConsole(report_dir, streams={terminal: "stdout"})
        run_console.install()
        monkeypatch.setattr(console, "os", _OsWithFailingWrites({}, dup2_error=errno.EBADF))

        run_console.hangup()

        assert run_console.record() is None


class TestFailedWrites:
    """A write through ``sys.stdout`` that the gone console refuses lands in the log, once."""

    def _installed(
        self,
        report_dir: Path,
        write_end: int,
        monkeypatch: pytest.MonkeyPatch,
        **options: Any,
    ) -> tuple[console.RunConsole, SimpleNamespace]:
        fake_sys = _fake_sys(_interpreter_like_stream(write_end, **options))
        monkeypatch.setattr(console, "sys", fake_sys)
        run_console = console.RunConsole(report_dir, streams={write_end: "stdout"})
        run_console.install()
        return run_console, fake_sys

    @pytest.mark.parametrize(
        "line_buffering", [True, False], ids=["line-buffered", "block-buffered"]
    )
    def test_the_write_is_made_again_in_the_log(
        self,
        line_buffering: bool,
        report_dir: Path,
        descriptors: list[int],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        read_end, write_end = _pipe(descriptors)
        run_console, fake_sys = self._installed(
            report_dir, write_end, monkeypatch, line_buffering=line_buffering
        )
        fake_sys.stdout.write("before\n")
        fake_sys.stdout.flush()
        assert _read_available(read_end) == b"before\n"
        os.close(read_end)
        descriptors.remove(read_end)

        # More than the buffer holds, so the buffered layer writes part of it
        # itself, then the rest, the way a long report path or a traceback does.
        big = "x" * 20000 + "\n"
        print("[pass] deploy (1.000s)", file=fake_sys.stdout)
        fake_sys.stdout.write(big)
        fake_sys.stdout.flush()

        lines = _log(report_dir).splitlines(keepends=True)
        assert lines[0].endswith(
            ": a write failed with EPIPE (Broken pipe); standard output continues here.\n"
        )
        assert "".join(lines[1:]) == "[pass] deploy (1.000s)\n" + big
        record = run_console.record()
        assert record is not None
        assert record["streams"][0]["cause"] == "a write failed with EPIPE (Broken pipe)"

    def test_a_write_failing_for_another_reason_still_raises(
        self, report_dir: Path, descriptors: list[int], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        read_end, write_end = _pipe(descriptors)
        _run_console, fake_sys = self._installed(report_dir, write_end, monkeypatch)
        os.close(read_end)
        descriptors.remove(read_end)
        monkeypatch.setattr(console, "CONSOLE_GONE_ERRNOS", frozenset())

        fake_sys.stdout.write("lost\n")
        with pytest.raises(BrokenPipeError):
            fake_sys.stdout.flush()

        assert not (report_dir / CONSOLE_LOG_FILENAME).exists()
        _flush_into_devnull(fake_sys.stdout, write_end)

    def test_without_a_safe_log_the_write_fails_as_before(
        self, tmp_path: Path, descriptors: list[int], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        loose = tmp_path / "loose"
        # Deliberately loose: the log must not be opened there.
        # nosemgrep: python.lang.security.audit.insecure-file-permissions.insecure-file-permissions
        loose.mkdir(mode=0o755)
        read_end, write_end = _pipe(descriptors)
        _run_console, fake_sys = self._installed(loose, write_end, monkeypatch)
        os.close(read_end)
        descriptors.remove(read_end)

        fake_sys.stdout.write("lost\n")
        with pytest.raises(BrokenPipeError):
            fake_sys.stdout.flush()

        assert list(loose.iterdir()) == []
        _flush_into_devnull(fake_sys.stdout, write_end)


# ---------------------------------------------------------------------------
# End to end: the real runner in a child process whose console goes away.
# ---------------------------------------------------------------------------

#: A stand-in harness: the real runner and report, the real registry's names
#: with stub actions, and a stub cleanup that prints to both streams and starts
#: a Python child the way ``cli.ephemeral_bastion._run_aws`` starts the AWS CLI
#: (inheriting both). Every AWS-facing client is a mock. ``deploy`` marks the
#: run deployed, says so with a file and waits for ``go`` (a SIGHUP interrupts
#: the wait); in ``hangup`` mode the cleanup waits for ``second-hangup-sent``.
#: ``unguarded`` is ``hangup`` with the console never moved, as before the fix.
_STAND_IN = r"""
import dataclasses, json, subprocess, sys, time
from pathlib import Path
from unittest import mock

from scripts.live_release_validation import runner
from scripts.live_release_validation.models import RunSettings
from scripts.live_release_validation.registry import build_action_registry

work = Path(sys.argv[1])
mode = sys.argv[2]
root = work / "repo"
root.mkdir()
regions = {
    "global": "us-west-2",
    "api_gateway": "us-east-1",
    "monitoring": "us-east-1",
    "regional": ["us-east-1"],
}
(root / "cdk.json").write_text(
    json.dumps({"context": {"project_name": "gco-hangup", "deployment_regions": regions}})
)


def mark(name):
    (work / name).write_text("", encoding="utf-8")


def wait_for(name):
    deadline = time.monotonic() + 60
    while not (work / name).exists():
        if time.monotonic() > deadline:
            raise SystemExit(f"{name} never appeared")
        time.sleep(0.01)


def deploy(ctx):
    ctx.checkpoint.deployment_attempted = True
    ctx.persist()
    mark("deploying")
    wait_for("go")
    return {"deployed": True}


def cleanup(ctx):
    mark("cleaning-up")
    if mode in ("hangup", "unguarded"):
        wait_for("second-hangup-sent")
    print("cleanup: deleting the stacks")
    print("cleanup: a warning", file=sys.stderr)
    child = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; print('child: removed the bastion role');"
            " print('child: a warning', file=sys.stderr)",
        ],
        check=False,
    )
    return {"needed": True, "child_returncode": child.returncode}


class NeverMoves:
    def __init__(self, report_dir):
        pass

    def install(self):
        pass

    uninstall = hangup = check = install

    def record(self):
        return None


registry = {
    name: dataclasses.replace(
        definition, handler=deploy if name == "deploy" else (lambda ctx: {})
    )
    for name, definition in build_action_registry().items()
}
report_dir = work / "report"
settings = RunSettings(
    run_id="hangup",
    repo_root=root,
    report_dir=report_dir,
    checkpoint_path=report_dir / "checkpoint.json",
    expected_account="123456789012",
    expected_sha="a" * 40,
    expected_branch="test",
    profile="configured",
    requested_actions=("deploy",),
)
for name in ("ThrottleResilientSession", "WafPatientApiClient", "JobManager", "StackManager"):
    mock.patch.object(runner, name).start()
mock.patch.object(runner, "destroy_deployment", cleanup).start()
if mode == "unguarded":
    mock.patch.object(runner, "RunConsole", NeverMoves).start()
sys.exit(runner.LiveValidationRunner(settings, registry=registry).run())
"""


def _start_stand_in(
    work: Path, mode: str, *, stdout: Any, stderr: Any, prefix: tuple[str, ...] = ()
) -> subprocess.Popen[bytes]:
    environment = {key: value for key, value in os.environ.items() if key != "GITHUB_ACTIONS"}
    return subprocess.Popen(
        [*prefix, sys.executable, "-c", _STAND_IN, str(work), mode],
        cwd=_REPO_ROOT,
        env=environment,
        stdin=subprocess.DEVNULL,
        stdout=stdout,
        stderr=stderr,
        start_new_session=True,
    )


def _wait_for_file(path: Path, process: subprocess.Popen[bytes], drain: int | None = None) -> None:
    """Wait for the stand-in to create ``path``, reading ``drain`` so its writes never block."""
    deadline = time.monotonic() + 120
    while not path.exists():
        if (
            process.poll() is not None or time.monotonic() > deadline
        ):  # pragma: no cover - diagnostic
            pytest.fail(f"{path.name} never appeared; the stand-in exited {process.returncode}")
        if drain is not None and select.select([drain], [], [], 0.02)[0]:
            os.read(drain, 65536)
        else:
            time.sleep(0.02)


def _report(work: Path) -> dict[str, Any]:
    return json.loads((work / "report" / "live-release-validation.json").read_text("utf-8"))


def _hang_up(master: int, terminal_name: str) -> None:
    """End the terminal as a closed window does: the other side closes, then the system revokes it."""
    os.close(master)
    # revoke(2) exists on macOS, where the session's end revokes the terminal
    # and fstat on it then fails; on Linux the closed side alone hangs it up.
    _revoke(terminal_name)


class TestATerminalThatGoesAway:
    @pytest.mark.parametrize("guarded", [True, False], ids=["moved", "unguarded"])
    def test_a_hangup_still_tears_down_and_reports(self, tmp_path: Path, guarded: bool) -> None:
        """The live failure: the terminal closes, SIGHUP arrives twice, the cleanup prints."""
        master, terminal = os.openpty()
        terminal_name = os.ttyname(terminal)
        process = _start_stand_in(
            tmp_path, "hangup" if guarded else "unguarded", stdout=terminal, stderr=terminal
        )
        os.close(terminal)
        try:
            _wait_for_file(tmp_path / "deploying", process, drain=master)
            _hang_up(master, terminal_name)
            process.send_signal(signal.SIGHUP)
            _wait_for_file(tmp_path / "cleaning-up", process)
            # The second SIGHUP of a closing terminal, during the teardown.
            process.send_signal(signal.SIGHUP)
            time.sleep(0.2)
            (tmp_path / "second-hangup-sent").write_text("", encoding="utf-8")
            returncode = process.wait(timeout=120)
        finally:
            if process.poll() is None:  # pragma: no cover - diagnostic
                process.kill()

        report = _report(tmp_path)
        log_path = tmp_path / "report" / CONSOLE_LOG_FILENAME
        if not guarded:
            # Before the fix: the [fail] line raised over the interruption, and
            # the cleanup stopped at its first print, leaving the deployment up.
            assert returncode != 128 + signal.SIGHUP
            assert report["status"] == "failed"
            assert report["cleanup"]["completed"] is False
            assert "Input/output error" in report["cleanup"]["error"]
            assert not log_path.exists()
            return
        assert returncode == 128 + signal.SIGHUP
        assert report["status"] == "interrupted"
        assert report["fatal_error"] == "SIGHUP: validation interrupted; controlled cleanup started"
        cleanup = report["cleanup"]
        assert cleanup["completed"] is True
        # The Python child started and wrote, after the terminal was gone.
        assert cleanup["child_returncode"] == 0
        assert cleanup["console_log"]["path"] == str(log_path)
        assert [(item["stream"], item["cause"]) for item in cleanup["console_log"]["streams"]] == [
            ("stdout", "SIGHUP"),
            ("stderr", "SIGHUP"),
        ]
        assert stat.S_IMODE(log_path.stat().st_mode) == 0o600
        lines = log_path.read_text(encoding="utf-8").splitlines()
        assert lines[0].endswith(": SIGHUP; standard output and standard error continue here.")
        for line in (
            "[fail] deploy: _LiveValidationSignal: Received SIGHUP",
            "cleanup: deleting the stacks",
            "cleanup: a warning",
            "child: removed the bastion role",
            "child: a warning",
            f"JSON report: {tmp_path / 'report' / 'live-release-validation.json'}",
            f"Markdown report: {tmp_path / 'report' / 'live-release-validation.md'}",
        ):
            assert line in lines
        markdown = (tmp_path / "report" / "live-release-validation.md").read_text("utf-8")
        assert CONSOLE_LOG_FILENAME in markdown

    @pytest.mark.parametrize("output", ["terminal", "pipe"])
    def test_a_failed_write_moves_the_console_without_a_signal(
        self, tmp_path: Path, output: str
    ) -> None:
        """No SIGHUP reaches a run in its own session, or one piped to a tee that died."""
        if output == "terminal":
            reader, writer = os.openpty()
            terminal_name = os.ttyname(writer)
        else:
            reader, writer = os.pipe()
        process = _start_stand_in(tmp_path, "quiet", stdout=writer, stderr=writer)
        os.close(writer)
        try:
            _wait_for_file(tmp_path / "deploying", process, drain=reader)
            if output == "terminal":
                _hang_up(reader, terminal_name)
            else:
                os.close(reader)
            (tmp_path / "go").write_text("", encoding="utf-8")
            returncode = process.wait(timeout=120)
        finally:
            if process.poll() is None:  # pragma: no cover - diagnostic
                process.kill()

        # A subset run that passed.
        assert returncode == 0
        report = _report(tmp_path)
        assert report["status"] == "partial"
        assert report["cleanup"]["completed"] is True
        assert report["cleanup"]["child_returncode"] == 0
        streams = report["cleanup"]["console_log"]["streams"]
        assert sorted(item["stream"] for item in streams) == ["stderr", "stdout"]
        # On Linux, poll finds the pipe without a reader before any write fails.
        code = "EIO" if output == "terminal" else "EPIPE"
        assert all(code in item["cause"] for item in streams)
        lines = _log(tmp_path / "report").splitlines()
        for line in (
            "[pass] deploy",
            "cleanup: deleting the stacks",
            "child: removed the bastion role",
            "child: a warning",
        ):
            assert any(entry.startswith(line) for entry in lines), line

    @pytest.mark.skipif(shutil.which("nohup") is None, reason="needs nohup")
    def test_under_nohup_a_hangup_is_ignored_and_sigterm_still_tears_down(
        self, tmp_path: Path
    ) -> None:
        process = _start_stand_in(
            tmp_path,
            "quiet",
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            prefix=("nohup",),
        )
        try:
            assert process.stdout is not None
            _wait_for_file(tmp_path / "deploying", process, drain=process.stdout.fileno())
            process.send_signal(signal.SIGHUP)
            time.sleep(1.0)
            # Still deploying: nohup's ignored SIGHUP stayed ignored.
            assert process.poll() is None
            assert not (tmp_path / "cleaning-up").exists()
            process.send_signal(signal.SIGTERM)
            output, _ = process.communicate(timeout=120)
        finally:
            if process.poll() is None:  # pragma: no cover - diagnostic
                process.kill()
                process.communicate()

        assert process.returncode == 128 + signal.SIGTERM, output.decode(errors="replace")
        report = _report(tmp_path)
        assert report["status"] == "interrupted"
        assert (
            report["fatal_error"] == "SIGTERM: validation interrupted; controlled cleanup started"
        )
        assert report["cleanup"]["completed"] is True
        assert "console_log" not in report["cleanup"]
        assert not (tmp_path / "report" / CONSOLE_LOG_FILENAME).exists()
