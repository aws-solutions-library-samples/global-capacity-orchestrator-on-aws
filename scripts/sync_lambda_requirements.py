#!/usr/bin/env python3
"""Keep every pin in ``lambda/*/requirements.txt`` at the version requirements-lock.txt records.

A Lambda is packaged on its own, so each one lists its direct dependencies
in its own ``requirements.txt``. The versions are not chosen there:
``requirements-lock.txt``, compiled from ``pyproject.toml``, records the one
version of each package the repository uses. The builds that install a
``requirements.txt`` (``kubectl-applier-simple``, ``capacity-supportability``,
``helm-installer`` and ``tls-certificate-manager``) install it with the lock as
a constraints file, so a pin the lock disagrees with stops the build. The other
files document what the handler expects from the Lambda runtime.

This script copies each version from the lock, leaving the package list,
the spelling of each name, comments and line order as they are::

    python scripts/sync_lambda_requirements.py --check   # list stale pins; exit 1 if any
    python scripts/sync_lambda_requirements.py --write   # rewrite them in place

Run ``--write`` after regenerating the lock. Every line that names a package
must be one exact ``name==version`` pin (a marker is allowed) of a package
the lock lists; anything else is an error (exit 2), because there would be no
single locked version to copy. The generated ``lambda/*-build`` directories
copy their ``requirements.txt`` from the source directory and are skipped.
``tests/test_dependency_pin_consistency.py`` runs the check on every pull
request. Standard library only.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
LOCK_FILE = "requirements-lock.txt"

#: A lock record: an unindented ``name==version`` line. The ``# via``
#: annotations are indented and option lines start with ``-``.
_LOCK_PIN = re.compile(r"(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)==(?P<version>[^\s;#\\]+)")

#: An exact pin in a requirements file: name, ``==``, version, then at most a
#: marker. The comment has been cut off before matching.
_REQUIREMENT_PIN = re.compile(
    r"\s*(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)\s*==\s*(?P<version>[^\s;,#]+)\s*(?:;.*)?"
)


def canonical_name(name: str) -> str:
    """Normalize a distribution name the way PEP 503 does."""
    return re.sub(r"[-_.]+", "-", name).lower()


class SyncError(Exception):
    """A requirements file or the lock cannot be synchronized."""


@dataclass(frozen=True)
class StalePin:
    """One pin whose version differs from the lock's."""

    path: str
    line_number: int
    name: str
    version: str
    locked: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line_number}: {self.name}=={self.version} -> {self.locked}"


def locked_versions(lock_text: str) -> dict[str, str]:
    """Map each package the lock records to its version."""
    versions: dict[str, str] = {}
    for line in lock_text.splitlines():
        match = _LOCK_PIN.match(line)
        if match is None:
            continue
        name, version = canonical_name(match["name"]), match["version"]
        if versions.setdefault(name, version) != version:
            raise SyncError(
                f"{LOCK_FILE} locks {name} at both {versions[name]} and {version}; "
                "there is no one version to copy"
            )
    if not versions:
        raise SyncError(f"{LOCK_FILE} records no name==version pins")
    return versions


def requirements_files(root: Path) -> list[Path]:
    """Every Lambda source directory's requirements.txt, in path order."""
    return sorted(
        path
        for path in (root / "lambda").glob("*/requirements.txt")
        if not path.parent.name.endswith("-build")
    )


def synchronized(
    relative_path: str, text: str, locked: dict[str, str]
) -> tuple[str, list[StalePin]]:
    """Return ``text`` with each pin at its locked version, and the pins that moved."""
    stale: list[StalePin] = []
    lines = text.splitlines(keepends=True)
    for index, line in enumerate(lines):
        requirement = line.split("#", 1)[0]
        if not requirement.strip():
            continue
        match = _REQUIREMENT_PIN.fullmatch(requirement.rstrip("\r\n"))
        if match is None:
            raise SyncError(
                f"{relative_path}:{index + 1}: {requirement.strip()!r} is not one exact "
                "name==version pin"
            )
        name, version = match["name"], match["version"]
        lock_version = locked.get(canonical_name(name))
        if lock_version is None:
            raise SyncError(
                f"{relative_path}:{index + 1}: {LOCK_FILE} does not list {name}; add it to "
                "pyproject.toml and regenerate the lock (CONTRIBUTING.md, "
                "Regenerating the Lockfile)"
            )
        if version != lock_version:
            stale.append(StalePin(relative_path, index + 1, name, version, lock_version))
            start, end = match.span("version")
            lines[index] = line[:start] + lock_version + line[end:]
    return "".join(lines), stale


def sync(root: Path, *, write: bool) -> list[StalePin]:
    """Find, and with ``write`` rewrite, every stale pin under ``root``."""
    try:
        lock_text = (root / LOCK_FILE).read_text(encoding="utf-8")
    except OSError as exc:
        raise SyncError(f"cannot read {LOCK_FILE}: {exc}") from exc
    locked = locked_versions(lock_text)
    stale: list[StalePin] = []
    for path in requirements_files(root):
        relative_path = path.relative_to(root).as_posix()
        try:
            text = path.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise SyncError(f"cannot read {relative_path}: {exc}") from exc
        updated, moved = synchronized(relative_path, text, locked)
        stale.extend(moved)
        if write and moved:
            path.write_bytes(updated.encode("utf-8"))
    return stale


def main(argv: Sequence[str] | None = None) -> int:
    """Check or rewrite the Lambda pins; see the module docstring for exit codes."""
    parser = argparse.ArgumentParser(
        description="Keep every lambda/*/requirements.txt pin at its locked version."
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="list stale pins and exit 1 if any")
    mode.add_argument("--write", action="store_true", help="rewrite stale pins in place")
    parser.add_argument(
        "--root",
        type=Path,
        default=REPO_ROOT,
        help="repository root (default: the checkout this script belongs to)",
    )
    args = parser.parse_args(argv)
    try:
        stale = sync(args.root, write=args.write)
    except SyncError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    for pin in stale:
        print(f"{'updated' if args.write else 'stale'} {pin}")
    if stale and not args.write:
        print(
            f"{len(stale)} Lambda pin(s) differ from {LOCK_FILE}; run "
            "python scripts/sync_lambda_requirements.py --write and commit the result.",
            file=sys.stderr,
        )
        return 1
    if not stale:
        print(f"Every Lambda requirements.txt pin matches {LOCK_FILE}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
