#!/usr/bin/env python3
"""Install and verify the uv release ``Dockerfile.cli`` pins (``ARG UV_VERSION``).

That ARG is the repository's one uv pin: the CLI container ships it and the
monthly dependency scan compares it with astral-sh/uv's releases, so a CI job
that needs uv installs that release instead of whatever PyPI serves::

    python3 .github/scripts/use_pinned_uv.py [Dockerfile.cli]

uv is installed with the pip of the interpreter that runs this script. The
script exits 1 when the Dockerfile is missing, pins no exact release, or
``uv --version`` then reports another one.
"""

from __future__ import annotations

import re
import subprocess  # nosec B404 - fixed argv, never a shell string
import sys
from collections.abc import Sequence
from pathlib import Path

_UV_PIN = re.compile(r"ARG UV_VERSION=(\S*)\s*")
_EXACT_RELEASE = re.compile(r"\d+\.\d+\.\d+")


def pinned_uv(dockerfile: Path) -> str:
    """The release the first ``ARG UV_VERSION=`` line of ``dockerfile`` pins.

    Raises:
        ValueError: there is no such line, or it does not pin an exact release.
    """
    for line in dockerfile.read_text(encoding="utf-8").splitlines():
        match = _UV_PIN.fullmatch(line)
        if match is not None:
            if _EXACT_RELEASE.fullmatch(match.group(1)):
                return match.group(1)
            break
    raise ValueError(f"ARG UV_VERSION must pin an exact uv release: {dockerfile}")


def installed_uv() -> str:
    """The release ``uv --version`` reports, or an empty string when uv cannot run."""
    try:
        result = subprocess.run(  # nosec B603 B607 - fixed argv
            ["uv", "--version"], capture_output=True, text=True, check=False
        )
    except OSError:
        return ""
    words = result.stdout.split()
    return words[1] if result.returncode == 0 and len(words) > 1 else ""


def main(argv: Sequence[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    dockerfile = Path(arguments[0] if arguments else "Dockerfile.cli")
    if not dockerfile.is_file():
        print(f"Dockerfile not found: {dockerfile}", file=sys.stderr)
        return 1
    try:
        required = pinned_uv(dockerfile)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 1
    subprocess.run(  # nosec B603 - fixed argv
        [sys.executable, "-m", "pip", "install", f"uv=={required}"], check=True
    )
    current = installed_uv()
    if current != required:
        print(
            f"uv version mismatch: expected {required}, found {current or 'nothing'}",
            file=sys.stderr,
        )
        return 1
    print(f"Using uv {current} pinned by {dockerfile}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
