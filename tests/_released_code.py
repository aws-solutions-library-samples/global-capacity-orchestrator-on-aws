"""Loading a released version of a repository module, for tests that run two releases' code.

``gco upgrade`` runs the previous release's code against a deployment and then
this commit's code against the same AWS state, so a test of that hand-over
needs both. The released version comes from the release's git tag: a checkout
with full history has every tag, and CI's shallow checkout fetches the tags a
workflow names: ``floci:integration`` fetches :data:`PINNED_RELEASES` and the
newest release, and exports the newest as :data:`PREVIOUS_RELEASE_ENV`. A tag
that is missing fails the test with the command that fetches it, rather than
skipping it.
"""

from __future__ import annotations

import importlib.util
import os
import re
import subprocess  # nosec B404 - fixed git argv, no shell
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

#: Names the release the upgrade under test starts from. CI sets it to the
#: newest release tag; without it, the newest ``vX.Y.Z`` tag in the checkout.
PREVIOUS_RELEASE_ENV = "GCO_PREVIOUS_RELEASE"

#: The last release whose backend TLS manager issued P-256 keys; every
#: deployment first created before v9.10.0 still has its P-256 leaf until a
#: ``gco upgrade`` replaces it.
LAST_P256_RELEASE = "v9.9.0"

#: The release whose manager failed that replacement when ACM's listing still
#: named the leaf it had just deleted (fixed in the release after it).
TLS_LISTING_LAG_RELEASE = "v9.10.1"
#: Every release a test names, which ``floci:integration`` fetches by reading
#: this tuple.
PINNED_RELEASES = (LAST_P256_RELEASE, TLS_LISTING_LAG_RELEASE)

_RELEASE_TAG = re.compile(r"v(\d+)\.(\d+)\.(\d+)")


def previous_release() -> str:
    """The release an upgrade from "the previous release" starts from."""
    named = os.environ.get(PREVIOUS_RELEASE_ENV, "").strip()
    if named:
        return named
    result = subprocess.run(  # nosec B603 B607 - fixed git argv
        ["git", "tag", "--list", "v*"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    tags = [tag for tag in result.stdout.split() if _RELEASE_TAG.fullmatch(tag)]
    if not tags:
        pytest.fail(
            f"No vX.Y.Z tag in this checkout and {PREVIOUS_RELEASE_ENV} is unset: fetch the "
            "newest release with `git fetch --depth 1 origin tag <tag>` and set "
            f"{PREVIOUS_RELEASE_ENV}=<tag>",
            pytrace=False,
        )
    return max(tags, key=lambda tag: tuple(int(part) for part in tag[1:].split(".")))


def release_file(tag: str, path: str) -> str:
    """The text of ``path`` at release ``tag``."""
    result = subprocess.run(  # nosec B603 B607 - fixed git argv
        ["git", "show", f"{tag}:{path}"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        pytest.fail(
            f"{path} at {tag} is not readable in this checkout ({result.stderr.strip()}): "
            f"fetch the release with `git fetch --depth 1 origin tag {tag}`",
            pytrace=False,
        )
    return result.stdout


def load_released_module(tag: str, path: str, directory: Path) -> ModuleType:
    """Import ``path`` as it was at ``tag``, under a name of its own.

    The module is written to ``directory`` and registered in ``sys.modules``
    (dataclasses resolve their annotations through it) as
    ``released_<tag>_<file stem>``, so it never replaces the tree's version.
    """
    name = f"released_{tag.replace('.', '_')}_{Path(path).stem}".replace("-", "_")
    if name in sys.modules:
        return sys.modules[name]
    target = directory / f"{name}.py"
    target.write_text(release_file(tag, path), encoding="utf-8")
    spec = importlib.util.spec_from_file_location(name, target)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module
