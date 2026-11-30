"""Rewriting cdk.json without losing a concurrent edit.

Every writer that replaces cdk.json holds :func:`_config_mutation_lock`, which
is reentrant within a thread and exclusive across processes (a lock on the
file's directory on POSIX, a persistent sidecar file on Windows), and writes
the bytes :func:`serialize_cdk_json` returns through :func:`_atomic_write_bytes`.
The feature toggles (:mod:`cli.stacks.feature_toggles`), the analytics destroy
and the managed-configuration engine (``cli/managed_config.py``) all write this
way.
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from threading import Lock, RLock, local
from typing import Any, BinaryIO

from gco.cdk_json_paths import working_directory_cdk_json

from .file_locks import _acquire_file_lock, _acquire_posix_flock, _release_file_lock

# Every writer that replaces cdk.json must participate in the same transaction
# lock. The process-local RLock handles threads and nested feature updates; the
# advisory process lock uses a stable directory descriptor on POSIX and a
# persistent sidecar file on Windows, so it survives ``os.replace`` of the
# configuration inode.
_CONFIG_LOCK_FILENAME = ".gco-config.lock"
_CONFIG_THREAD_LOCKS: dict[Path, Any] = {}
_CONFIG_THREAD_LOCKS_GUARD = Lock()
_CONFIG_LOCK_STATE = local()


def _atomic_write_bytes(target: Path, content: bytes, *, mode: int | None = None) -> None:
    """Atomically restore exact bytes without exposing a partial configuration.

    A symlinked ``target`` is resolved first, so the temporary file is created
    next to the real file and replaces it. Replacing the link itself would turn
    it into a regular file and leave the file it points at unchanged.
    """
    target = target.resolve()
    temporary = target.with_name(f".{target.name}.tmp-{uuid.uuid4().hex}")
    try:
        temporary.write_bytes(content)
        if mode is not None:
            os.chmod(temporary, mode)
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def serialize_cdk_json(document: Mapping[str, Any]) -> bytes:
    """Return the exact bytes the CLI stores for a cdk.json document.

    Two-space indentation in insertion order keeps the ``_comment_*`` keys
    and their placement; ``ensure_ascii=False`` keeps non-ASCII text, such as
    the comments' em dashes and arrows, as UTF-8 rather than ``\\uXXXX``
    escapes; the file ends with one newline. The feature toggles in
    ``cli/stacks/feature_toggles.py`` and the managed-configuration engine in
    ``cli/managed_config.py`` both write through it, so an edit changes only
    the keys it touches. Other
    code that rewrites cdk.json imports it as
    ``from cli.stacks import serialize_cdk_json``.
    """
    return (json.dumps(document, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


class ConfigMutationLockError(RuntimeError):
    """The shared cdk.json transaction lock could not be acquired."""


@contextmanager
def _config_process_lock(lock_key: Path) -> Iterator[None]:
    """Hold the platform-native process lock for one config directory."""
    if os.name == "nt":
        # Windows cannot open a directory for ``msvcrt.locking``. A persistent
        # sidecar in that directory gives every CLI/MCP process the same stable
        # inode even while cdk.json itself is atomically replaced.
        lock_path = lock_key / _CONFIG_LOCK_FILENAME
        lock_file: BinaryIO | None = None
        try:
            lock_file = lock_path.open("a+b")
            _acquire_file_lock(lock_file, exclusive=True, purpose="configuration")
        except OSError as exc:
            if lock_file is not None:
                lock_file.close()
            raise ConfigMutationLockError(
                f"could not lock configuration directory {lock_key}: {exc}"
            ) from exc

        try:
            yield
        finally:
            assert lock_file is not None
            try:
                _release_file_lock(lock_file)
            finally:
                lock_file.close()
        return

    # Keep the POSIX directory lock: unlike a lock on cdk.json, the descriptor
    # continues to identify the same object when an atomic writer replaces the
    # configuration file.
    import fcntl

    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_DIRECTORY", 0)
    lock_fd: int | None = None
    try:
        lock_fd = os.open(lock_key, flags)
        _acquire_posix_flock(
            lock_fd,
            lock_name=str(lock_key),
            exclusive=True,
            purpose="configuration",
        )
    except OSError as exc:
        if lock_fd is not None:
            os.close(lock_fd)
        raise ConfigMutationLockError(
            f"could not lock configuration directory {lock_key}: {exc}"
        ) from exc

    try:
        yield
    finally:
        assert lock_fd is not None
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)


@contextmanager
def _config_mutation_lock(path: Path) -> Iterator[None]:
    """Serialize a complete read/modify/replace transaction for ``path``.

    POSIX locks the stable directory descriptor; Windows locks a persistent
    sidecar in that directory. The directory is the real file's, with symlinks
    resolved, so a writer that reaches cdk.json through a link and one that
    names its target take the same lock. A thread-local held-set makes this
    context reentrant, which is required by analytics teardown: it holds the
    transaction across its temporary mutation and nested feature-toggle writes.
    """
    lock_key = path.resolve().parent
    with _CONFIG_THREAD_LOCKS_GUARD:
        thread_lock = _CONFIG_THREAD_LOCKS.setdefault(lock_key, RLock())

    with thread_lock:
        held_directories = getattr(_CONFIG_LOCK_STATE, "held_directories", None)
        if held_directories is None:
            held_directories = set()
            _CONFIG_LOCK_STATE.held_directories = held_directories
        if lock_key in held_directories:
            yield
            return

        with _config_process_lock(lock_key):
            held_directories.add(lock_key)
            try:
                yield
            finally:
                held_directories.discard(lock_key)


def _find_cdk_json() -> Path | None:
    """The working directory's cdk.json, the one the CDK app reads; ``None`` when it has none.

    ``gco`` refuses to run below a checkout's root
    (:func:`cli.config.refuse_below_checkout_root`), so a command finds none
    only outside any checkout.
    """
    path = working_directory_cdk_json()
    return path if path.exists() else None
