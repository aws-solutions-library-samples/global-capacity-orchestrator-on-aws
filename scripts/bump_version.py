#!/usr/bin/env python3
"""
Version bump script for GCO.

The authoritative version lives in the top-level ``VERSION`` file so that
shell scripts, Dockerfiles, and CI workflows can read it without importing
Python. This script keeps the release version and maintained exact-ref examples
in sync, and dates the upgrade notes written for the release:

- ``VERSION``                  (source of truth, plain text: ``MAJOR.MINOR.PATCH``)
- ``gco/_version.py``          (mirrors VERSION as ``__version__``)
- ``cli/__init__.py``          (fallback ``__version__`` when ``gco`` is not importable)
- ``gco_mcp/README.md``        (exact release refs in copy-paste MCP launch examples)
- ``docs/ANALYTICS.md``        (the ``GCO_REF`` the in-Studio ``uv tool install`` pins)
- ``README.md``                (one-click MCP install buttons whose deep links embed
                                the release ref URL-encoded and base64-encoded; the
                                whole marked block is regenerated, not regex-patched)
- ``docs/UPGRADING.md``        (a note under "Release notes for running deployments"
                                written before its release opens with
                                ``Since the release after vX.Y.Z.``; that first line
                                becomes ``Since v<new version>.``, or the first
                                tagged release after vX.Y.Z when one exists, and
                                the phrase anywhere else stays as written; every
                                note then moves into the ``###`` group of the
                                release it names, the emptied ``### Unreleased``
                                group goes, and the contents list is regenerated,
                                with ``scripts/upgrade_notes.py``)
- ``docs/UPGRADING_ARCHIVE.md`` (on a major release, ``X.0.0``, the release groups
                                of every earlier major move from
                                ``docs/UPGRADING.md`` to the top of this archive)

``gco._version.__version__`` reads its value at import time and should always
match ``VERSION`` on a clean checkout.

Other components that follow the same version automatically (no script
changes needed):

- ``gco_mcp/run_mcp.py``            imports ``gco._version.__version__`` for its
                                ``_MCP_SERVER_VERSION`` and reports it in the
                                startup audit log.
- ``pyproject.toml``            uses ``dynamic = ["version"]`` with
                                ``setuptools.dynamic.version`` set to
                                ``{attr = "gco._version.__version__"}``, so the
                                built wheel tracks the same value.

Usage:
    python scripts/bump_version.py major            # 0.0.9 -> 1.0.0
    python scripts/bump_version.py minor            # 0.0.9 -> 0.1.0
    python scripts/bump_version.py patch            # 0.0.9 -> 0.0.10
    python scripts/bump_version.py patch --dry-run  # Show what would change
    python scripts/bump_version.py                  # Show current version
"""

import base64
import json
import re
import subprocess
import sys
import urllib.parse
from collections.abc import Sequence
from pathlib import Path

if not __package__:
    # Run as ``python scripts/bump_version.py`` (the release workflow does), or
    # imported with scripts/ on sys.path: Python put scripts/ first on sys.path,
    # not the checkout's root, so put the root first to import the notes module
    # of this checkout through its package.
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts import upgrade_notes

# File paths relative to project root
PROJECT_ROOT = Path(__file__).parent.parent
VERSION_FILE = PROJECT_ROOT / "VERSION"
VERSION_PY = PROJECT_ROOT / "gco" / "_version.py"
CLI_INIT_FILE = PROJECT_ROOT / "cli" / "__init__.py"
MCP_README_FILE = PROJECT_ROOT / "gco_mcp" / "README.md"
ANALYTICS_DOC_FILE = PROJECT_ROOT / "docs" / "ANALYTICS.md"
ROOT_README_FILE = PROJECT_ROOT / "README.md"
UPGRADING_FILE = PROJECT_ROOT / "docs" / "UPGRADING.md"
UPGRADING_ARCHIVE_FILE = PROJECT_ROOT / "docs" / "UPGRADING_ARCHIVE.md"

# The section of docs/UPGRADING.md whose notes each open with the release they
# first ship in, on the first line under their ``####`` heading, grouped under
# a ``###`` heading per release (tests/test_upgrade_notes_versioned.py holds
# every note to it; scripts/upgrade_notes.py reads and regroups them).
RELEASE_NOTES_SECTION = upgrade_notes.SECTION
# That first line: ``Since vX.Y.Z.``, or ``Since the release after vX.Y.Z.``
# (the latest tag) until the release that ships the note is cut.
SINCE_LINE = upgrade_notes.SINCE_LINE
UNRELEASED_SINCE_LINE = upgrade_notes.UNRELEASED_SINCE_LINE
#: A release tag: ``v`` and ``MAJOR.MINOR.PATCH``.
_RELEASE_TAG = re.compile(r"v(\d+\.\d+\.\d+)")

# Markers delimiting the auto-generated one-click MCP install table in the
# top-level README. Everything between them is owned by this script.
MCP_INSTALL_TABLE_BEGIN = (
    "<!-- BEGIN MCP INSTALL TABLE (generated by scripts/bump_version.py; edit there) -->"
)
MCP_INSTALL_TABLE_END = "<!-- END MCP INSTALL TABLE -->"

REPO_GIT_URL = (
    "https://github.com/aws-solutions-library-samples/global-capacity-orchestrator-on-aws.git"
)


def _mcp_server_config(version: str) -> dict[str, str | list[str]]:
    """Canonical one-click install config for the GCO MCP server.

    Mirrors the recommended clone-free ``uvx`` form documented in
    gco_mcp/README.md, pinned to the exact release ref.
    """
    return {
        "command": "uvx",
        "args": [
            "--python",
            "3.14",
            "--from",
            f"git+{REPO_GIT_URL}@v{version}",
            "gco-mcp",
        ],
    }


def render_mcp_install_table(version: str) -> str:
    """Render the one-click MCP install table for the top-level README.

    Deep-link formats follow https://github.com/awslabs/mcp: Kiro and
    VS Code take the URL-encoded server-config JSON, Grok Build (Cursor's
    name since its rename) takes it base64-encoded. Grok Build kept
    cursor.com, the ``cursor://`` scheme and ``~/.cursor/mcp.json`` through
    the rename (its docs say so), so only the label and the docs link moved;
    the install page is ``/install-mcp``, which ``/en/install-mcp`` now
    redirects to. Its button is a shields.io badge like VS Code's: the badge
    cursor.com publishes still reads "Add to Cursor".
    """
    config = _mcp_server_config(version)
    compact = json.dumps(config, separators=(",", ":"))
    url_encoded = urllib.parse.quote(compact, safe="")
    b64_encoded = base64.b64encode(compact.encode("utf-8")).decode("ascii")

    kiro_href = f"https://kiro.dev/launch/mcp/add?name=gco&config={url_encoded}"
    grok_build_href = (
        f"https://cursor.com/install-mcp?name=gco&config={urllib.parse.quote(b64_encoded, safe='')}"
    )
    vscode_href = f"https://insiders.vscode.dev/redirect/mcp/install?name=gco&config={url_encoded}"

    return "\n".join(
        [
            MCP_INSTALL_TABLE_BEGIN,
            "<table>",
            "  <tr>",
            '    <th><a href="https://kiro.dev/docs/mcp/">Kiro</a></th>',
            '    <th><a href="https://docs.grok.com/build/agents-window/mcp">Grok Build</a></th>',
            '    <th><a href="https://code.visualstudio.com/docs/copilot/chat/mcp-servers">VS Code</a></th>',
            "  </tr>",
            "  <tr>",
            f'    <td><a href="{kiro_href}"><img src="https://kiro.dev/images/add-to-kiro.svg" alt="Add to Kiro"></a></td>',
            f'    <td><a href="{grok_build_href}"><img src="https://img.shields.io/badge/Add_to-Grok_Build-FF9900?style=flat-square" alt="Add to Grok Build" height="28"></a></td>',
            f'    <td><a href="{vscode_href}"><img src="https://img.shields.io/badge/Install_on-VS_Code-FF9900?style=flat-square" alt="Install on VS Code" height="28"></a></td>',
            "  </tr>",
            "</table>",
            MCP_INSTALL_TABLE_END,
        ]
    )


def get_version() -> str:
    """Read current version from the top-level VERSION file."""
    if not VERSION_FILE.exists():
        raise FileNotFoundError(
            f"VERSION file not found at {VERSION_FILE.relative_to(PROJECT_ROOT)}. "
            "Create it with a single line of the form MAJOR.MINOR.PATCH."
        )
    version = VERSION_FILE.read_text().strip()
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ValueError(
            f"Invalid version in {VERSION_FILE.relative_to(PROJECT_ROOT)}: {version!r}. "
            "Expected MAJOR.MINOR.PATCH."
        )
    return version


def update_version_file(version: str, dry_run: bool = False) -> None:
    """Update the top-level VERSION file."""
    if dry_run:
        print(f"  [dry-run] Would update {VERSION_FILE.relative_to(PROJECT_ROOT)}")
        return
    VERSION_FILE.write_text(f"{version}\n")
    print(f"  ✓ Updated {VERSION_FILE.relative_to(PROJECT_ROOT)}")


def update_version_py(version: str, dry_run: bool = False) -> None:
    """Update ``__version__`` in gco/_version.py."""
    if dry_run:
        print(f"  [dry-run] Would update {VERSION_PY.relative_to(PROJECT_ROOT)}")
        return
    content = VERSION_PY.read_text()
    new_content = re.sub(
        r'__version__\s*=\s*["\'][^"\']+["\']',
        f'__version__ = "{version}"',
        content,
    )
    VERSION_PY.write_text(new_content)
    print(f"  ✓ Updated {VERSION_PY.relative_to(PROJECT_ROOT)}")


def update_cli_init(version: str, dry_run: bool = False) -> None:
    """Update fallback ``__version__`` in cli/__init__.py."""
    if dry_run:
        print(f"  [dry-run] Would update {CLI_INIT_FILE.relative_to(PROJECT_ROOT)}")
        return
    content = CLI_INIT_FILE.read_text()
    new_content = re.sub(
        r'__version__\s*=\s*["\'][^"\']+["\']',
        f'__version__ = "{version}"',
        content,
        flags=re.MULTILINE,
    )
    CLI_INIT_FILE.write_text(new_content)
    print(f"  ✓ Updated {CLI_INIT_FILE.relative_to(PROJECT_ROOT)}")


def update_mcp_readme_release_refs(version: str, dry_run: bool = False) -> None:
    """Update exact release refs in copy-paste MCP launch examples."""
    if dry_run:
        print(f"  [dry-run] Would update {MCP_README_FILE.relative_to(PROJECT_ROOT)}")
        return
    content = MCP_README_FILE.read_text(encoding="utf-8")
    new_content = re.sub(r"@v\d+\.\d+\.\d+", f"@v{version}", content)
    new_content = re.sub(
        r"(?m)^GCO_REF=v\d+\.\d+\.\d+",
        f"GCO_REF=v{version}",
        new_content,
    )
    MCP_README_FILE.write_text(new_content, encoding="utf-8")
    print(f"  ✓ Updated {MCP_README_FILE.relative_to(PROJECT_ROOT)}")


def update_analytics_doc_release_ref(version: str, dry_run: bool = False) -> None:
    """Update the ``GCO_REF=`` pin of the SageMaker Studio CLI install."""
    if dry_run:
        print(f"  [dry-run] Would update {ANALYTICS_DOC_FILE.relative_to(PROJECT_ROOT)}")
        return
    content = ANALYTICS_DOC_FILE.read_text(encoding="utf-8")
    new_content = re.sub(
        r"(?m)^GCO_REF=v\d+\.\d+\.\d+",
        f"GCO_REF=v{version}",
        content,
    )
    ANALYTICS_DOC_FILE.write_text(new_content, encoding="utf-8")
    print(f"  ✓ Updated {ANALYTICS_DOC_FILE.relative_to(PROJECT_ROOT)}")


def update_root_readme_install_table(version: str, dry_run: bool = False) -> None:
    """Regenerate the one-click MCP install table in the top-level README.

    The Kiro/VS Code deep links embed the release ref URL-encoded and the
    Grok Build deep link embeds it base64-encoded, so a plain ``@vX.Y.Z`` regex
    can't reach them. Instead this script owns the whole marked block and
    rewrites it wholesale from :func:`render_mcp_install_table`.
    """
    if dry_run:
        print(f"  [dry-run] Would update {ROOT_README_FILE.relative_to(PROJECT_ROOT)}")
        return
    content = ROOT_README_FILE.read_text(encoding="utf-8")
    begin = content.find(MCP_INSTALL_TABLE_BEGIN)
    end = content.find(MCP_INSTALL_TABLE_END)
    if begin == -1 or end == -1 or end < begin:
        raise ValueError(
            f"MCP install table markers not found in "
            f"{ROOT_README_FILE.relative_to(PROJECT_ROOT)}; expected "
            f"{MCP_INSTALL_TABLE_BEGIN!r} … {MCP_INSTALL_TABLE_END!r}."
        )
    new_content = (
        content[:begin]
        + render_mcp_install_table(version)
        + content[end + len(MCP_INSTALL_TABLE_END) :]
    )
    ROOT_README_FILE.write_text(new_content, encoding="utf-8")
    print(f"  ✓ Updated {ROOT_README_FILE.relative_to(PROJECT_ROOT)}")


def release_note_first_lines(lines: Sequence[str]) -> list[tuple[str, int | None]]:
    """``(heading, index of the first non-blank line under it)`` for every upgrade note.

    The notes are the ``####`` headings of :data:`RELEASE_NOTES_SECTION`, up to
    the next ``##`` heading, outside fenced code blocks; the index is ``None``
    for a note with no line before the next heading.

    Raises:
        ValueError: If ``lines`` has no :data:`RELEASE_NOTES_SECTION` line.
    """
    return upgrade_notes.first_lines(lines)


def release_notes(text: str) -> list[tuple[str, str]]:
    """``(heading, first non-blank line under it)`` for every upgrade note in ``text``."""
    lines = text.splitlines()
    return [
        (heading, "" if first is None else lines[first])
        for heading, first in release_note_first_lines(lines)
    ]


def released_versions(root: Path | None = None) -> list[str]:
    """The releases ``root`` (default: the project) has ``vX.Y.Z`` tags for, without the ``v``.

    Empty when git cannot list the tags (no git, not a checkout); a shallow
    clone without tags also lists none.
    """
    try:
        listed = subprocess.run(
            ["git", "tag", "--list", "v*"],
            cwd=root or PROJECT_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return []
    if listed.returncode != 0:
        return []
    return [match[1] for tag in listed.stdout.split() if (match := _RELEASE_TAG.fullmatch(tag))]


def release_shipping(named: str, version: str, released: Sequence[str]) -> str:
    """The release that shipped a note whose first line is ``Since the release after v<named>.``.

    The first tagged release after ``named`` when there is one: a note merged
    while that release was being cut shipped in it, but its bump had already
    run, so the line was left for the next bump. Otherwise the release being
    cut, ``version``.
    """
    later = [
        release
        for release in released
        if upgrade_notes.release_key(release) > upgrade_notes.release_key(named)
    ]
    return min(later, key=upgrade_notes.release_key) if later else version


def date_unreleased_upgrade_notes(
    text: str, version: str, released: Sequence[str] = ()
) -> tuple[str, dict[str, int]]:
    """``text`` with each note's ``Since the release after vX.Y.Z.`` line dated.

    The line becomes ``Since v<release>.`` with the release that ships the
    note (:func:`release_shipping`, from the tagged ``released`` versions and
    the ``version`` being cut). Returns the new text and how many notes each
    release dates. Only the first line under a note's heading changes; every
    other line, line endings included, is kept as it is.
    """
    bare = text.splitlines()
    lines = text.splitlines(keepends=True)
    dated: dict[str, int] = {}
    for _heading, first in release_note_first_lines(bare):
        match = None if first is None else UNRELEASED_SINCE_LINE.fullmatch(bare[first])
        if first is None or match is None:
            continue
        shipped = release_shipping(match["named"], version, released)
        lines[first] = f"Since v{shipped}." + lines[first][len(bare[first]) :]
        dated[shipped] = dated.get(shipped, 0) + 1
    return "".join(lines), dated


def _write_or_report(path: Path, content: str, done: str, dry_run: bool) -> None:
    """Write ``content`` to ``path``, or say what would change; ``done`` describes the change."""
    relative = path.relative_to(PROJECT_ROOT)
    if dry_run:
        print(f"  [dry-run] Would update {relative} ({done})")
        return
    path.write_text(content, encoding="utf-8", newline="")
    print(f"  ✓ Updated {relative} ({done})")


def update_upgrade_notes(version: str, dry_run: bool = False) -> None:
    """Date the upgrade notes this release ships, ``Since v<version>.``, and regroup them.

    A note written before its release is cut opens with ``Since the release
    after vX.Y.Z.``, naming the latest tag (CONTRIBUTING.md); this bump cuts
    that release. A note that names an older release was merged while the
    release after it was being cut, so it gets that release's version
    (:func:`release_shipping`, which needs the release tags: the release
    workflow checks out the whole history). Every note then moves into the
    ``###`` group of the release its first line names, the emptied
    ``### Unreleased`` group goes (``upgrade_notes.regroup``), and on a major
    release (``X.0.0``) the groups of every earlier major move to the top of
    docs/UPGRADING_ARCHIVE.md (``upgrade_notes.archive``). Both guides' contents
    lists are then regenerated from their headings.
    """
    path = UPGRADING_FILE.relative_to(PROJECT_ROOT)
    archive_path = UPGRADING_ARCHIVE_FILE.relative_to(PROJECT_ROOT)
    content = UPGRADING_FILE.read_text(encoding="utf-8", newline="")
    try:
        dated_content, dated = date_unreleased_upgrade_notes(content, version, released_versions())
        new_content = upgrade_notes.regroup(dated_content)
    except ValueError as exc:
        raise ValueError(f"{path}: {exc}; its upgrade notes cannot be dated.") from exc
    moved: list[str] = []
    new_archive = ""
    major, minor, patch = version.split(".")
    if minor == patch == "0":
        archive = UPGRADING_ARCHIVE_FILE.read_text(encoding="utf-8", newline="")
        try:
            new_content, new_archive, moved = upgrade_notes.archive(
                new_content, archive, int(major)
            )
            new_archive = upgrade_notes.with_contents(new_archive)
        except ValueError as exc:
            raise ValueError(
                f"{path} and {archive_path}: {exc}; the earlier majors' notes cannot be archived."
            ) from exc
    try:
        new_content = upgrade_notes.with_contents(new_content)
    except ValueError as exc:
        raise ValueError(f"{path}: {exc}; its upgrade notes cannot be dated.") from exc
    if new_content == content:
        print(f'  - {path}: no upgrade note opens "Since the release after vX.Y.Z."')
        return
    done: list[str] = []
    if dated:
        (newest, count), *older = sorted(
            dated.items(), key=lambda item: upgrade_notes.release_key(item[0]), reverse=True
        )
        notes = f"{count} upgrade note{'' if count == 1 else 's'}"
        also = "".join(f', {older_count} "Since v{release}."' for release, older_count in older)
        done.append(f'{notes} {"to open" if dry_run else "now open"} "Since v{newest}."{also}')
    groups = f"{len(moved)} release group{'' if len(moved) == 1 else 's'}"
    if moved:
        done.append(f"{groups} {'to move' if dry_run else 'moved'} to {archive_path}")
    if not done:
        done.append(
            "release groups and contents list " + ("to refresh" if dry_run else "refreshed")
        )
    _write_or_report(UPGRADING_FILE, new_content, "; ".join(done), dry_run)
    if moved:
        _write_or_report(
            UPGRADING_ARCHIVE_FILE,
            new_archive,
            f"{groups} from {path}: {', '.join(moved)}",
            dry_run,
        )


def version_locations() -> list[tuple[Path, str]]:
    """Every tracked file the bump writes, with what it holds there; ``VERSION`` first."""
    return [
        (VERSION_FILE, "source of truth"),
        (VERSION_PY, ""),
        (CLI_INIT_FILE, ""),
        (MCP_README_FILE, "MCP launch refs"),
        (ANALYTICS_DOC_FILE, "Studio CLI install ref"),
        (ROOT_README_FILE, "MCP install buttons"),
        (UPGRADING_FILE, 'upgrade notes\' "Since the release after" lines'),
        (UPGRADING_ARCHIVE_FILE, "earlier majors' upgrade notes, on a major release"),
    ]


def bump_version(bump_type: str) -> str:
    """Bump version based on type (major, minor, patch)."""
    current = get_version()
    major, minor, patch = (int(p) for p in current.split("."))

    if bump_type == "major":
        major += 1
        minor = 0
        patch = 0
    elif bump_type == "minor":
        minor += 1
        patch = 0
    elif bump_type == "patch":
        patch += 1
    else:
        raise ValueError(f"Invalid bump type: {bump_type}")

    return f"{major}.{minor}.{patch}"


def set_version(version: str, dry_run: bool = False) -> None:
    """Update the source version, Python mirrors, documented launch refs, and upgrade notes."""
    action = "Would update" if dry_run else "Updating"
    print(f"\n{action} version to {version}:")
    update_version_file(version, dry_run)
    update_version_py(version, dry_run)
    update_cli_init(version, dry_run)
    update_mcp_readme_release_refs(version, dry_run)
    update_analytics_doc_release_ref(version, dry_run)
    update_root_readme_install_table(version, dry_run)
    update_upgrade_notes(version, dry_run)


def main() -> None:
    args = [a.lower() for a in sys.argv[1:]]
    dry_run = "--dry-run" in args or "-n" in args
    args = [a for a in args if a not in ("--dry-run", "-n")]

    if len(args) < 1:
        print(f"Current version: {get_version()}")
        print("\nVersion locations:")
        for path, holds in version_locations():
            print(f"  - {path.relative_to(PROJECT_ROOT)}" + (f"  ({holds})" if holds else ""))
        return

    bump_type = args[0]
    if bump_type not in ("major", "minor", "patch"):
        print(f"Usage: {sys.argv[0]} [major|minor|patch] [--dry-run]")
        sys.exit(1)

    old_version = get_version()
    new_version = bump_version(bump_type)
    set_version(new_version, dry_run)

    if dry_run:
        print(f"\n[dry-run] Would bump version: {old_version} -> {new_version}")
    else:
        print(f"\n✓ Bumped version: {old_version} -> {new_version}")
        print("\nTo complete the release PR:")
        staged = " ".join(
            path.relative_to(PROJECT_ROOT).as_posix() for path, _ in version_locations()
        )
        print(f"  git add {staged}")
        print(f"  git commit -m 'Release v{new_version}'")
        print("  git push -u origin HEAD")
        print(
            f"  gh pr create --base main --title 'Release v{new_version}' "
            "--body 'Version bump; release-publish.yml tags the reviewed merge.'"
        )
        print("\nAfter review, squash-merge the PR; release-publish.yml creates the tag.")


if __name__ == "__main__":
    main()
