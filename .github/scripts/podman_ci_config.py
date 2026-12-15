#!/usr/bin/env python3
"""Write ``~/.config/containers/containers.conf`` for rootless podman in CI.

Rootless podman on a GitHub runner has no systemd user session, so the OCI
runtime must be configured to avoid sd-bus calls. Two configurations work, and
each fails in a way the other survives, so ``integration:cli-container:podman``
tries one, then the other, instead of depending on whichever runtime pairing
the runner image happened to ship.

``crun``
    ``cgroup_manager=cgroupfs`` and ``cgroups=disabled``, the long-standing
    configuration. It breaks when the runner's apt podman is newer than its
    crun: podman emits an OCI spec version crun does not recognize, and every
    container fails to start at the first RUN with "unknown version
    specified". That is deterministic on a given runner, so retrying the build
    cannot clear it.

``runc``
    ``cgroup_manager=cgroupfs`` with cgroups left at the default. runc ships on
    GitHub's Ubuntu images (Docker depends on it) and is unaffected by the crun
    version skew. It cannot be combined with ``cgroups=disabled``: podman
    rejects that pairing with "requested OCI runtime runc is not compatible
    with NoCgroups", which is why this is a whole alternative configuration
    rather than a one-line override.

Usage::

    python3 .github/scripts/podman_ci_config.py <crun|runc>
"""

from __future__ import annotations

import shutil
import subprocess  # nosec B404 - fixed argv, never a shell string
import sys
from collections.abc import Sequence
from pathlib import Path

CONFIGURATIONS = {
    "crun": (
        "[engine]\n"
        'cgroup_manager = "cgroupfs"\n'
        'events_logger = "file"\n'
        "\n"
        "[containers]\n"
        'cgroups = "disabled"\n'
    ),
    # cgroups is left at the default on purpose: runc refuses to run when it
    # is "disabled".
    "runc": (
        "[engine]\n"
        'cgroup_manager = "cgroupfs"\n'
        'events_logger = "file"\n'
        'runtime = "runc"\n'
        "\n"
        "[containers]\n"
    ),
}


def main(argv: Sequence[str] | None = None, *, home: Path | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if not arguments:
        print("usage: podman_ci_config.py <crun|runc>", file=sys.stderr)
        return 2
    runtime = arguments[0]
    if runtime not in CONFIGURATIONS:
        print(
            f"podman_ci_config: unknown runtime '{runtime}' (expected crun or runc)",
            file=sys.stderr,
        )
        return 2
    executable = shutil.which(runtime)
    if runtime == "runc" and executable is None:
        print(
            "podman_ci_config: runc is not installed; cannot use this configuration",
            file=sys.stderr,
        )
        return 1
    config = (home or Path.home()) / ".config" / "containers" / "containers.conf"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(CONFIGURATIONS[runtime], encoding="utf-8")
    print(f"--- containers.conf ({runtime}) ---")
    print(CONFIGURATIONS[runtime], end="", flush=True)
    if executable is not None:
        version = subprocess.run(  # nosec B603 - an executable found on PATH, fixed arguments
            [executable, "--version"], capture_output=True, text=True, check=False
        )
        print(next(iter(version.stdout.splitlines()), ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
