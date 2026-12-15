#!/usr/bin/env python3
"""Install and verify the exact npm release a manifest's ``packageManager`` declares.

Every job that runs npm calls this first, with the package.json of the npm
graph it is about to install::

    python3 .github/scripts/use_pinned_npm.py [package.json]

When ``npm --version`` already reports the declared release nothing is
installed. Otherwise the script installs it globally (no lifecycle scripts, no
audit, no funding message) and checks again. It exits 1 when the manifest is
missing, does not declare an exact ``npm@X.Y.Z``, or the installed npm still
reports another version.
"""

from __future__ import annotations

import json
import re
import subprocess  # nosec B404 - fixed argv, never a shell string
import sys
from collections.abc import Sequence
from pathlib import Path

_EXACT_NPM = re.compile(r"npm@(\d+\.\d+\.\d+)")


def declared_npm(manifest: Path) -> str:
    """The npm release ``manifest`` declares in ``packageManager``.

    Raises:
        ValueError: the manifest declares no exact ``npm@X.Y.Z``.
    """
    document = json.loads(manifest.read_text(encoding="utf-8"))
    declared = str(document.get("packageManager") or "") if isinstance(document, dict) else ""
    match = _EXACT_NPM.fullmatch(declared)
    if match is None:
        raise ValueError(f"packageManager must declare an exact npm version: {manifest}")
    return match.group(1)


def installed_npm() -> str:
    """What ``npm --version`` reports, or an empty string when npm cannot run."""
    try:
        result = subprocess.run(  # nosec B603 B607 - fixed argv
            ["npm", "--version"], capture_output=True, text=True, check=False
        )
    except OSError:
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def main(argv: Sequence[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    manifest = Path(arguments[0] if arguments else "package.json")
    if not manifest.is_file():
        print(f"npm manifest not found: {manifest}", file=sys.stderr)
        return 1
    try:
        required = declared_npm(manifest)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 1
    if installed_npm() != required:
        subprocess.run(  # nosec B603 B607 - fixed argv
            [
                "npm",
                "install",
                "--global",
                f"npm@{required}",
                "--ignore-scripts",
                "--no-audit",
                "--no-fund",
            ],
            check=True,
        )
    current = installed_npm()
    if current != required:
        print(
            f"npm version mismatch: expected {required}, found {current or 'nothing'}",
            file=sys.stderr,
        )
        return 1
    print(f"Using npm {current} declared by {manifest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
