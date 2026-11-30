"""Argument and startup helpers shared by the validation harness CLIs.

Used by ``scripts.live_release_validation.__main__``,
``scripts.upgrade_validation.__main__`` and
``scripts.example_job_validation.__main__``. Lives outside ``__main__`` so
the sibling harnesses never import another package's entrypoint module.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path

from gco.cdk_json_paths import enclosing_checkout_root, is_checkout_root, run_from_checkout_root


def redirect_stdin_to_devnull() -> None:
    """Point file descriptor 0 at ``/dev/null`` for the rest of the process.

    A harness reads nothing from standard input, but every child it starts
    inherits it: the AWS CLI, ``gco``, ``pip``, the previous release's
    ``gco``. Started from a terminal, that is the terminal. When the
    terminal's session ends, macOS revokes it, and ``fstat`` on a descriptor
    still open on it fails with ``EBADF``, so every Python child started
    after that dies before it runs a line ("Fatal Python error:
    init_sys_streams: can't initialize sys standard streams"). That is how
    an interrupted run's cleanup lost the AWS CLI calls that remove the
    bastion's IAM role and instance profile. Each entry point calls this
    first, before it starts anything.

    When standard input is closed, ``os.open`` returns descriptor 0 itself.
    It is kept, and made inheritable: ``os.open`` creates close-on-exec
    descriptors, which children would not get.
    """
    devnull = os.open(os.devnull, os.O_RDONLY)
    if devnull == 0:
        os.set_inheritable(0, True)
        return
    try:
        os.dup2(devnull, 0)
    finally:
        os.close(devnull)


def repository_root(value: str | None) -> Path:
    """Resolve and sanity-check the GCO checkout root: ``--repo-root``, else the working directory.

    The root holds ``.git`` beside the files that mark a GCO checkout's root
    (:func:`gco.cdk_json_paths.is_checkout_root`). As ``gco`` does, the
    default refuses a working directory below a checkout's root and names
    the root to run from; an explicit ``--repo-root`` is used as given.
    """
    if value:
        root = Path(value).expanduser().resolve()
    else:
        root = Path.cwd().resolve()
        enclosing = enclosing_checkout_root(root)
        if enclosing is not None:
            raise ValueError(
                f"{run_from_checkout_root(root, enclosing, 'the harness')} Or pass --repo-root."
            )
    if not (root / ".git").exists() or not is_checkout_root(root):
        hint = "" if value else "; run from a GCO checkout's root or pass --repo-root"
        raise ValueError(f"Not a GCO repository root: {root}{hint}")
    return root


def split_csv_names(value: str) -> tuple[str, ...]:
    """Parse a comma-separated name list, deduplicated, order-preserving."""
    names = tuple(dict.fromkeys(item.strip() for item in value.split(",") if item.strip()))
    if not names:
        raise argparse.ArgumentTypeError("expected at least one name")
    return names


def path_from_root(root: Path, value: str | None, default: Path) -> Path:
    """Resolve an optional path argument against the repository root."""
    path = Path(value).expanduser() if value else default
    candidate = path if path.is_absolute() else root / path
    return Path(os.path.abspath(os.fspath(candidate)))
