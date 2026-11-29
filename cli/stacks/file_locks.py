"""Interprocess file locks with an announced, bounded wait.

POSIX takes ``flock`` locks, shared or exclusive; Windows takes ``msvcrt``
byte-range locks, which are always exclusive. A contended lock logs a warning
that names the lock file, then retries until the deadline that
``GCO_ASSET_LOCK_TIMEOUT_SECONDS`` or ``GCO_CONFIG_LOCK_TIMEOUT_SECONDS`` sets
and fails with an error that says what to do. The generated-asset locks
(:mod:`cli.stacks.assets`) and the cdk.json transaction lock
(:mod:`cli.stacks.cdk_json`) are built on these.
"""

from __future__ import annotations

import errno
import math
import os
import time
from collections.abc import Callable
from typing import Any, BinaryIO, Literal

from .base import logger

_FILE_LOCK_RETRY_SECONDS = 0.05

# 15 minutes: comfortably above the longest legitimate hold (a cold publisher
# rebuild, minutes) while bounding the pathological one (an abandoned pytest
# session's session-long shared locks, indefinite).
_ASSET_LOCK_TIMEOUT_SECONDS_DEFAULT = 900.0
_CONFIG_LOCK_TIMEOUT_SECONDS_DEFAULT = 900.0

_FileLockPurpose = Literal["asset", "configuration"]


def _ensure_windows_lock_byte(lock_file: BinaryIO) -> None:
    """Ensure msvcrt has a real byte range to lock."""
    lock_file.seek(0, os.SEEK_END)
    if lock_file.tell() == 0:
        lock_file.write(b"\0")
        lock_file.flush()
    lock_file.seek(0)


def _windows_lock_is_contended(exc: OSError) -> bool:
    return exc.errno in {errno.EACCES, errno.EAGAIN, errno.EDEADLK} or getattr(
        exc,
        "winerror",
        None,
    ) in {32, 33, 36}


def _file_lock_timeout_seconds(purpose: _FileLockPurpose) -> float:
    """Return the bounded wait for one class of interprocess lock."""
    if purpose == "asset":
        env_name = "GCO_ASSET_LOCK_TIMEOUT_SECONDS"
        default = _ASSET_LOCK_TIMEOUT_SECONDS_DEFAULT
    else:
        env_name = "GCO_CONFIG_LOCK_TIMEOUT_SECONDS"
        default = _CONFIG_LOCK_TIMEOUT_SECONDS_DEFAULT
    return _env_timeout_seconds(env_name, default)


def _env_timeout_seconds(env_name: str, default: float) -> float:
    """Return the positive, finite seconds ``env_name`` sets, else ``default``."""
    raw = os.environ.get(env_name, "")
    try:
        value = float(raw)
    except ValueError:
        return default
    if not math.isfinite(value) or value <= 0:
        return default
    return value


def _warn_file_lock_contended(
    lock_name: object,
    *,
    exclusive: bool,
    timeout: float,
    purpose: _FileLockPurpose,
) -> None:
    if purpose == "configuration":
        logger.warning(
            "Waiting up to %.0fs for the configuration lock on %s — another CLI "
            "or MCP process is updating cdk.json. Wait for it to finish; tune via "
            "GCO_CONFIG_LOCK_TIMEOUT_SECONDS.",
            timeout,
            lock_name,
        )
        return

    mode = "exclusive" if exclusive else "shared"
    logger.warning(
        "Waiting up to %.0fs for the %s asset lock on %s — another process holds "
        "it (a pytest session holds shared locks for its whole run; a "
        "deploy/synth/destroy holds the exclusive lock while rebuilding). "
        "Find the holder with `lsof %s`; tune via GCO_ASSET_LOCK_TIMEOUT_SECONDS.",
        timeout,
        mode,
        lock_name,
        lock_name,
    )


def _raise_file_lock_timeout(
    lock_name: object,
    *,
    timeout: float,
    purpose: _FileLockPurpose,
) -> None:
    if purpose == "configuration":
        raise TimeoutError(
            f"Timed out after {timeout:.0f}s waiting for the configuration lock on "
            f"{lock_name}. Another CLI or MCP process is updating cdk.json. Wait "
            "for it to finish and retry; raise GCO_CONFIG_LOCK_TIMEOUT_SECONDS "
            "to wait longer."
        )

    raise TimeoutError(
        f"Timed out after {timeout:.0f}s waiting for the asset lock on {lock_name}. "
        "Another process still holds it — often an abandoned pytest session, which "
        f"keeps shared locks until it exits. Find it with `lsof {lock_name}`, stop "
        "it, and retry; raise GCO_ASSET_LOCK_TIMEOUT_SECONDS to wait longer."
    )


def _posix_lock_is_contended(exc: OSError) -> bool:
    return isinstance(exc, BlockingIOError) or exc.errno in {errno.EACCES, errno.EAGAIN}


def _acquire_posix_flock(
    lock_fd: int,
    *,
    lock_name: object,
    exclusive: bool,
    purpose: _FileLockPurpose,
    stop_waiting: Callable[[], bool] | None = None,
) -> bool:
    """Acquire one POSIX flock with the shared warning and timeout contract.

    Returns True once the lock is held. ``stop_waiting`` is asked after each
    contended retry; when it returns True the wait ends and False is returned
    with nothing locked.
    """
    import fcntl

    operation = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
    try:
        fcntl.flock(lock_fd, operation | fcntl.LOCK_NB)
        return True
    except OSError as exc:
        if not _posix_lock_is_contended(exc):
            raise

    timeout = _file_lock_timeout_seconds(purpose)
    deadline = time.monotonic() + timeout
    _warn_file_lock_contended(
        lock_name,
        exclusive=exclusive,
        timeout=timeout,
        purpose=purpose,
    )
    while True:
        try:
            fcntl.flock(lock_fd, operation | fcntl.LOCK_NB)
            return True
        except OSError as exc:
            if not _posix_lock_is_contended(exc):
                raise
            if stop_waiting is not None and stop_waiting():
                return False
            if time.monotonic() >= deadline:
                _raise_file_lock_timeout(
                    lock_name,
                    timeout=timeout,
                    purpose=purpose,
                )
            time.sleep(_FILE_LOCK_RETRY_SECONDS)


def _acquire_file_lock(
    lock_file: BinaryIO,
    *,
    exclusive: bool,
    purpose: _FileLockPurpose,
    stop_waiting: Callable[[], bool] | None = None,
) -> bool:
    """Acquire a platform-native interprocess lock, loudly and boundedly.

    The first attempt is non-blocking. On contention a purpose-specific warning
    names the lock file, then acquisition polls until the env-tunable deadline
    so a stuck holder produces an actionable error instead of an indefinite
    silent hang. Returns True once the lock is held, or False, with nothing
    locked, when ``stop_waiting`` (asked after each contended retry) returns
    True.
    """
    if os.name == "nt":
        import msvcrt

        msvcrt_api: Any = msvcrt
        _ensure_windows_lock_byte(lock_file)
        lock_name = getattr(lock_file, "name", "<unknown>")
        warned = False
        deadline: float | None = None
        timeout: float | None = None
        while True:
            lock_file.seek(0)
            try:
                # msvcrt exposes only exclusive byte-range locks. Serializing
                # Windows readers and writers preserves correctness while POSIX
                # keeps true shared-reader concurrency through flock below.
                msvcrt_api.locking(lock_file.fileno(), msvcrt_api.LK_NBLCK, 1)
                return True
            except OSError as exc:
                if not _windows_lock_is_contended(exc):
                    raise
                if not warned:
                    timeout = _file_lock_timeout_seconds(purpose)
                    deadline = time.monotonic() + timeout
                    _warn_file_lock_contended(
                        lock_name,
                        exclusive=exclusive,
                        timeout=timeout,
                        purpose=purpose,
                    )
                    warned = True
                if stop_waiting is not None and stop_waiting():
                    return False
                assert deadline is not None and timeout is not None
                if time.monotonic() >= deadline:
                    _raise_file_lock_timeout(
                        lock_name,
                        timeout=timeout,
                        purpose=purpose,
                    )
                time.sleep(_FILE_LOCK_RETRY_SECONDS)

    return _acquire_posix_flock(
        lock_file.fileno(),
        lock_name=getattr(lock_file, "name", "<unknown>"),
        exclusive=exclusive,
        purpose=purpose,
        stop_waiting=stop_waiting,
    )


def _try_shared_file_lock(lock_file: BinaryIO) -> bool:
    """Take a shared lock without waiting; False while a holder excludes it.

    Windows has only exclusive byte-range locks (see ``_acquire_file_lock``),
    so there the attempt is exclusive as well.
    """
    if os.name == "nt":
        import msvcrt

        msvcrt_api: Any = msvcrt
        _ensure_windows_lock_byte(lock_file)
        lock_file.seek(0)
        try:
            msvcrt_api.locking(lock_file.fileno(), msvcrt_api.LK_NBLCK, 1)
        except OSError as exc:
            if not _windows_lock_is_contended(exc):
                raise
            return False
        return True

    import fcntl

    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
    except OSError as exc:
        if not _posix_lock_is_contended(exc):
            raise
        return False
    return True


def _release_file_lock(lock_file: BinaryIO) -> None:
    """Release the matching platform-native interprocess lock."""
    if os.name == "nt":
        import msvcrt

        msvcrt_api: Any = msvcrt
        lock_file.seek(0)
        msvcrt_api.locking(lock_file.fileno(), msvcrt_api.LK_UNLCK, 1)
        return

    import fcntl

    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
