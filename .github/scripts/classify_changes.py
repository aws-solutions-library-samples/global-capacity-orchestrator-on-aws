#!/usr/bin/env python3
"""Classify a pull request's changed paths for the CI path filters.

Each gated workflow that skips work on some pull requests starts with a
``changes`` job that runs this script once and publishes its verdicts as job
outputs. A filtered job runs only while ``needs.changes.outputs.<category>``
is ``true``, and the workflow's gate accepts that job's skip only through
``--allow-skipped JOB=changes.<category>=false``, so a skip is the filter's
decision or a failure, never an accident.

Categories, each written as ``<name>=true|false``:

``code``
    ``false`` only when every changed path is documentation: Markdown outside
    ``lambda/`` (a Lambda directory's README ships in its bundle) and the
    pictures under ``images/``. Jobs whose result no documentation can change
    (image builds and container tests, kind clusters, CDK synthesis, the
    emulator suites) run only while it is ``true``. Jobs that read
    documentation are never filtered: pytest, BATS (``docs/RUNBOOKS.md``), the
    MCP server, the cross-module and Helm chart checks (``README.md``,
    ``docs/API.md``), the upgrade-compatibility job's release-notes check
    (``docs/UPGRADING.md``), the linters and the secret scanners.
``deps``
    ``true`` when ``pyproject.toml``, ``requirements-lock.txt`` or
    ``.github/workflows/unit-tests.yml`` changed, the only inputs of the
    lockfile-freshness and fresh-install jobs.
``images``
    ``true`` when a path that goes into a container image changed (a
    Dockerfile or ``.dockerignore``, a dependency manifest or lock file, or a
    file a Dockerfile copies), or a path that decides what the image scans
    see. A pull request's Trivy scans fail on findings only while it is
    ``true``; otherwise they report them.

A run that is not for a pull request (a push to ``main``, a dispatched run)
gets every category ``true`` without a diff, so it runs everything. So does a
pull request whose diff names no path at all: an empty diff is likelier a
misread than a change that touches nothing. Renames are diffed as a deletion
and an addition (``--no-renames``), so moving code into a Markdown file still
counts as a code change.

Exit codes: ``0`` the outputs were written, ``2`` the inputs were unusable (a
pull request without both SHAs, or a ``git diff`` that failed). Standard
library only.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path, PurePosixPath

#: Every category the script decides, in output order.
CATEGORIES = ("code", "deps", "images")

#: How many changed paths the step summary lists before it abbreviates.
SUMMARY_PATH_LIMIT = 50

#: The paths that, when changed, re-run the dependency-path jobs.
DEPENDENCY_INPUTS = frozenset(
    {"pyproject.toml", "requirements-lock.txt", ".github/workflows/unit-tests.yml"}
)

#: Dependency manifests and lock files, by file name, wherever they sit:
#: what pip, npm and bundler install into an image, and what Trivy's
#: filesystem scan reads.
MANIFEST_NAMES = frozenset(
    {
        "Gemfile",
        "Gemfile.lock",
        "Pipfile",
        "Pipfile.lock",
        "go.mod",
        "go.sum",
        "package-lock.json",
        "package.json",
        "poetry.lock",
        "pyproject.toml",
        "requirements-lock.txt",
        "uv.lock",
    }
)

#: Trees copied into an image: the service and CLI images copy gco/ (and the
#: CLI and dashboard images cli/, the CLI image gco_mcp/ for its editable
#: install), and the two container Lambdas copy their own directories.
#: tests/test_classify_changes.py holds this list to every COPY source and
#: .dockerignore entry the image builds use.
IMAGE_TREES = (
    "cli/",
    "service_images/",
    "gco/",
    "gco_mcp/",
    "lambda/helm-installer/",
    "lambda/tls-certificate-manager/",
)

#: What decides what the PR's image scans see, besides the images themselves.
IMAGE_SCAN_INPUTS = frozenset(
    {
        ".github/config/.trivyignore",
        ".github/workflows/security.yml",
    }
)
IMAGE_SCAN_TREES = (
    ".github/actions/build-image-with-retry/",
    ".github/actions/install-trivy/",
    ".github/actions/setup-buildx-with-retry/",
)


def is_documentation(path: str) -> bool:
    """Markdown outside ``lambda/``, and the pictures under ``images/``."""
    if path.startswith("lambda/"):
        return False
    return path.endswith(".md") or path.startswith("images/")


def is_dependency_input(path: str) -> bool:
    """One of the inputs of the lockfile-freshness and fresh-install jobs."""
    return path in DEPENDENCY_INPUTS


def is_image_input(path: str) -> bool:
    """A Dockerfile, a manifest or lock file, an image tree, or scan configuration."""
    name = PurePosixPath(path).name
    if name.startswith("Dockerfile") or name.endswith((".dockerfile", ".dockerignore")):
        return True
    if name in MANIFEST_NAMES or (name.startswith("requirements") and name.endswith(".txt")):
        return True
    if path.startswith(IMAGE_TREES + IMAGE_SCAN_TREES):
        return True
    return path in IMAGE_SCAN_INPUTS


def classify(paths: Iterable[str]) -> dict[str, bool]:
    """Every category's verdict for a change set; an empty set runs everything."""
    changed = list(paths)
    if not changed:
        return dict.fromkeys(CATEGORIES, True)
    return {
        "code": not all(is_documentation(path) for path in changed),
        "deps": any(is_dependency_input(path) for path in changed),
        "images": any(is_image_input(path) for path in changed),
    }


def changed_paths(base: str, head: str) -> list[str]:
    """Paths that differ between two commits, renames split into delete + add."""
    result = subprocess.run(
        ["git", "diff", "--name-only", "--no-renames", "-z", base, head, "--"],
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.decode(errors="replace").strip() or "git diff failed")
    return [raw.decode() for raw in result.stdout.split(b"\0") if raw]


def render_summary(verdicts: dict[str, bool], paths: list[str] | None) -> str:
    """Markdown for the step summary: the verdicts, then what they were drawn from."""
    lines = ["### Path filter", "", "| Category | Runs |", "|----------|------|"]
    lines += [f"| `{name}` | `{str(value).lower()}` |" for name, value in verdicts.items()]
    lines.append("")
    if paths is None:
        lines.append("Not a pull request: every category runs.")
    elif not paths:
        lines.append("The diff named no path, so every category runs.")
    else:
        lines.append(f"{len(paths)} changed path(s):")
        lines.append("")
        lines += [f"- `{path}`" for path in paths[:SUMMARY_PATH_LIMIT]]
        if len(paths) > SUMMARY_PATH_LIMIT:
            lines.append(f"- … and {len(paths) - SUMMARY_PATH_LIMIT} more")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--event", required=True, help="github.event_name")
    parser.add_argument("--base", default="", help="the pull request's base SHA")
    parser.add_argument("--head", default="", help="the pull request's head SHA")
    parser.add_argument(
        "--github-output",
        type=Path,
        default=os.environ.get("GITHUB_OUTPUT"),
        help="file the name=value outputs are appended to (default: $GITHUB_OUTPUT)",
    )
    args = parser.parse_args(argv)

    paths: list[str] | None = None
    if args.event == "pull_request":
        if not (args.base and args.head):
            print(
                "::error::classify_changes: a pull request needs --base and --head", file=sys.stderr
            )
            return 2
        try:
            paths = changed_paths(args.base, args.head)
        except RuntimeError as exc:
            print(f"::error::classify_changes: {exc}", file=sys.stderr)
            return 2
        verdicts = classify(paths)
    else:
        verdicts = dict.fromkeys(CATEGORIES, True)

    outputs = "".join(f"{name}={str(value).lower()}\n" for name, value in verdicts.items())
    print(outputs, end="")
    if args.github_output:
        with Path(args.github_output).open("a", encoding="utf-8") as handle:
            handle.write(outputs)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with Path(summary).open("a", encoding="utf-8") as handle:
            handle.write(render_summary(verdicts, paths) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
