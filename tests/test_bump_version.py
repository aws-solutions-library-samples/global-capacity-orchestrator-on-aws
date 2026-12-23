"""
Tests for scripts/bump_version.py.

Exercises the SemVer version bumper that reads the source of truth from
the top-level ``VERSION`` file and keeps ``gco/_version.py``,
``cli/__init__.py``, exact MCP launch refs, and the top-level README's
generated one-click MCP install table in sync, and dates the upgrade notes
written for the release (``Since the release after vX.Y.Z.`` becomes
``Since v<new version>.`` on the first line of a note in docs/UPGRADING.md's
"Release notes for running deployments", and nowhere else), moves them into
the new release's group, and on a major release moves the earlier majors'
groups to docs/UPGRADING_ARCHIVE.md: reading the
current version, patch/minor/major bumps with correct field resets, dry-run
mode that prints but doesn't write, invalid-input error paths, and the main()
CLI dispatcher including case-insensitive bump arguments and a ``git add``
that names every file the bump changed. Uses a tmp_path-backed fixture that
patches the module's ``PROJECT_ROOT``, ``VERSION_FILE``, ``VERSION_PY``,
``CLI_INIT_FILE``, ``MCP_README_FILE``, ``ANALYTICS_DOC_FILE``,
``ROOT_README_FILE``, ``UPGRADING_FILE`` and ``UPGRADING_ARCHIVE_FILE``
constants so the real repo files are never touched.
"""

import base64
import json
import os
import re
import subprocess
import sys
import urllib.parse
from pathlib import Path
from unittest.mock import patch

import pytest

# Import the module under test
sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
import bump_version

REAL_UPGRADING = Path(__file__).resolve().parent.parent / "docs" / "UPGRADING.md"

CONTENTS_BEGIN = bump_version.upgrade_notes.CONTENTS_BEGIN
CONTENTS_END = bump_version.upgrade_notes.CONTENTS_END

#: An UPGRADING.md with every shape the dating must tell apart: the phrase as a
#: note's first line inside the section (dated), as a released note's line or in
#: a sentence (kept), in a code block, and under headings outside the section;
#: the two notes waiting under "Unreleased" move into the group of the release
#: that ships them, and the contents list follows.
UPGRADING_SAMPLE = "\n".join(
    [
        "# Upgrading",
        "",
        "## Table of Contents",
        "",
        CONTENTS_BEGIN,
        "",
        "- [Before the section](#before-the-section)",
        "  - [A heading before the section](#a-heading-before-the-section)",
        "- [Release notes for running deployments](#release-notes-for-running-deployments)",
        "  - [Unreleased](#unreleased)",
        "  - [v1.2.0](#v120)",
        "- [After the section](#after-the-section)",
        "  - [Not a note](#not-a-note)",
        "",
        CONTENTS_END,
        "",
        "## Before the section",
        "",
        "### A heading before the section",
        "",
        "Since the release after v1.2.3.",
        "",
        "## Release notes for running deployments",
        "",
        "Each note opens with the release it first shipped in.",
        "",
        "### Unreleased",
        "",
        "#### Written for this release",
        "",
        "Since the release after v1.2.3.",
        "",
        "```text",
        "#### a code comment, not a heading",
        "Since the release after v1.2.3.",
        "```",
        "",
        "#### Written before the last release was cut",
        "Since the release after v1.1.0.",
        "",
        "### v1.2.0",
        "",
        "#### Shipped earlier",
        "",
        "Since v1.2.0.",
        "",
        "From the release after v1.1.0, this sentence names a release and stays.",
        "",
        "## After the section",
        "",
        "### Not a note",
        "",
        "Since the release after v1.2.3.",
        "",
    ]
)


#: The archive the sample's earlier majors move to on a major release.
ARCHIVE_SAMPLE = "\n".join(
    [
        "# Upgrading: earlier major releases",
        "",
        "## Table of Contents",
        "",
        CONTENTS_BEGIN,
        "",
        "- [Release notes for running deployments](#release-notes-for-running-deployments)",
        "  - [v0.9.0](#v090)",
        "",
        CONTENTS_END,
        "",
        "## Release notes for running deployments",
        "",
        "### v0.9.0",
        "",
        "#### Oldest",
        "",
        "Since v0.9.0.",
        "",
    ]
)
#: The sample's v1.2.0 group, which a bump to 2.0.0 or later archives.
V120_GROUP = (
    "### v1.2.0\n\n#### Shipped earlier\n\nSince v1.2.0.\n\n"
    "From the release after v1.1.0, this sentence names a release and stays.\n\n"
)


def _without_v120(text: str) -> str:
    """``text``, a dated sample, after a major release moved its v1.2.0 group to the archive."""
    assert text.count(V120_GROUP) == 1
    return text.replace(V120_GROUP, "").replace("  - [v1.2.0](#v120)\n", "")


def _archive_with_v120() -> str:
    """``ARCHIVE_SAMPLE`` once a major release moved the sample's v1.2.0 group into it."""
    return ARCHIVE_SAMPLE.replace("### v0.9.0\n", V120_GROUP + "### v0.9.0\n").replace(
        "  - [v0.9.0](#v090)", "  - [v1.2.0](#v120)\n  - [v0.9.0](#v090)"
    )


def _dated(text: str, version: str) -> str:
    """``UPGRADING_SAMPLE`` as the bump to ``version`` must leave it, with no release tags.

    Both notes under "Unreleased" open ``Since v<version>.`` and form that
    release's group, which takes the place of "Unreleased" in the section and
    in the contents list.
    """
    lines = text.split("\n")
    for index in (30, 38):
        assert lines[index].startswith("Since the release after v"), lines[index]
        lines[index] = f"Since v{version}."
    assert lines[26] == "### Unreleased"
    lines[26] = f"### v{version}"
    assert lines[9] == "  - [Unreleased](#unreleased)"
    lines[9] = f"  - [v{version}](#v{version.replace('.', '')})"
    return "\n".join(lines)


@pytest.fixture
def version_files(tmp_path):
    """Create temporary VERSION, gco/_version.py, and cli/__init__.py."""
    version_file = tmp_path / "VERSION"
    version_file.write_text("1.2.3\n")

    version_py = tmp_path / "gco" / "_version.py"
    version_py.parent.mkdir(parents=True)
    version_py.write_text('"""Version."""\n\n__version__ = "1.2.3"\n')

    cli_init = tmp_path / "cli" / "__init__.py"
    cli_init.parent.mkdir(parents=True)
    cli_init.write_text(
        '"""CLI."""\n\ntry:\n    from gco._version import __version__\n'
        'except ImportError:\n    __version__ = "1.2.3"\n'
    )

    mcp_readme = tmp_path / "gco_mcp" / "README.md"
    mcp_readme.parent.mkdir(parents=True)
    mcp_readme.write_text(
        "GCO_REF=v1.2.3\n"
        "git+https://example.invalid/global-capacity-orchestrator-on-aws.git@v1.2.3\n"
        "historical first release: v3.2.0\n",
        encoding="utf-8",
    )

    analytics_doc = tmp_path / "docs" / "ANALYTICS.md"
    analytics_doc.parent.mkdir(parents=True)
    analytics_doc.write_text(
        "GCO_REF=v1.2.3   # the GCO release your deployment runs\n"
        'uv tool install "git+https://example.invalid/gco.git@${GCO_REF}"\n'
        "added in v3.2.0\n",
        encoding="utf-8",
    )
    root_readme = tmp_path / "README.md"
    root_readme.write_text(
        "# Fake project\n\nintro prose\n\n"
        + bump_version.render_mcp_install_table("1.2.3")
        + "\n\ntrailing prose\n",
        encoding="utf-8",
    )
    upgrading = tmp_path / "docs" / "UPGRADING.md"
    upgrading.write_text(UPGRADING_SAMPLE, encoding="utf-8")
    upgrading_archive = tmp_path / "docs" / "UPGRADING_ARCHIVE.md"
    upgrading_archive.write_text(ARCHIVE_SAMPLE, encoding="utf-8")

    with (
        patch.object(bump_version, "PROJECT_ROOT", tmp_path),
        patch.object(bump_version, "VERSION_FILE", version_file),
        patch.object(bump_version, "VERSION_PY", version_py),
        patch.object(bump_version, "CLI_INIT_FILE", cli_init),
        patch.object(bump_version, "MCP_README_FILE", mcp_readme),
        patch.object(bump_version, "ANALYTICS_DOC_FILE", analytics_doc),
        patch.object(bump_version, "ROOT_README_FILE", root_readme),
        patch.object(bump_version, "UPGRADING_FILE", upgrading),
        patch.object(bump_version, "UPGRADING_ARCHIVE_FILE", upgrading_archive),
        patch.object(bump_version, "released_versions", return_value=[]),
    ):
        yield tmp_path, version_file, version_py, cli_init


class TestGetVersion:
    def test_reads_version(self, version_files):
        _, _, _, _ = version_files
        assert bump_version.get_version() == "1.2.3"

    def test_strips_trailing_whitespace(self, version_files):
        _, version_file, _, _ = version_files
        version_file.write_text("  2.3.4  \n\n")
        assert bump_version.get_version() == "2.3.4"

    def test_missing_version_file_raises(self, version_files):
        _, version_file, _, _ = version_files
        version_file.unlink()
        with pytest.raises(FileNotFoundError, match="VERSION file not found"):
            bump_version.get_version()

    def test_invalid_version_raises(self, version_files):
        _, version_file, _, _ = version_files
        version_file.write_text("not-a-version\n")
        with pytest.raises(ValueError, match="Invalid version"):
            bump_version.get_version()

    def test_two_part_version_rejected(self, version_files):
        _, version_file, _, _ = version_files
        version_file.write_text("1.2\n")
        with pytest.raises(ValueError, match="Invalid version"):
            bump_version.get_version()


class TestBumpVersion:
    def test_patch(self):
        with patch.object(bump_version, "get_version", return_value="1.2.3"):
            assert bump_version.bump_version("patch") == "1.2.4"

    def test_minor(self):
        with patch.object(bump_version, "get_version", return_value="1.2.3"):
            assert bump_version.bump_version("minor") == "1.3.0"

    def test_major(self):
        with patch.object(bump_version, "get_version", return_value="1.2.3"):
            assert bump_version.bump_version("major") == "2.0.0"

    def test_patch_resets_nothing(self):
        with patch.object(bump_version, "get_version", return_value="0.0.0"):
            assert bump_version.bump_version("patch") == "0.0.1"

    def test_minor_resets_patch(self):
        with patch.object(bump_version, "get_version", return_value="1.5.9"):
            assert bump_version.bump_version("minor") == "1.6.0"

    def test_major_resets_minor_and_patch(self):
        with patch.object(bump_version, "get_version", return_value="3.7.11"):
            assert bump_version.bump_version("major") == "4.0.0"

    def test_invalid_bump_type(self):
        with (
            patch.object(bump_version, "get_version", return_value="1.0.0"),
            pytest.raises(ValueError, match="Invalid bump type"),
        ):
            bump_version.bump_version("hotfix")


class TestUpdateVersionFile:
    def test_updates_version(self, version_files):
        _, version_file, _, _ = version_files
        bump_version.update_version_file("2.0.0")
        assert version_file.read_text() == "2.0.0\n"

    def test_dry_run_no_change(self, version_files):
        _, version_file, _, _ = version_files
        original = version_file.read_text()
        bump_version.update_version_file("2.0.0", dry_run=True)
        assert version_file.read_text() == original


class TestUpdateVersionPy:
    def test_updates_double_quoted(self, version_files):
        _, _, version_py, _ = version_files
        bump_version.update_version_py("2.0.0")
        assert '__version__ = "2.0.0"' in version_py.read_text()

    def test_updates_single_quoted(self, version_files):
        _, _, version_py, _ = version_files
        version_py.write_text("__version__ = '9.8.7'\n")
        bump_version.update_version_py("2.0.0")
        assert '__version__ = "2.0.0"' in version_py.read_text()

    def test_dry_run_no_change(self, version_files):
        _, _, version_py, _ = version_files
        original = version_py.read_text()
        bump_version.update_version_py("2.0.0", dry_run=True)
        assert version_py.read_text() == original


class TestUpdateCliInit:
    def test_updates_fallback_version(self, version_files):
        _, _, _, cli_init = version_files
        bump_version.update_cli_init("2.0.0")
        assert '__version__ = "2.0.0"' in cli_init.read_text()

    def test_dry_run_no_change(self, version_files):
        _, _, _, cli_init = version_files
        original = cli_init.read_text()
        bump_version.update_cli_init("2.0.0", dry_run=True)
        assert cli_init.read_text() == original


class TestUpdateMcpReadme:
    def test_updates_exact_refs_but_preserves_historical_version(self, version_files):
        root, _, _, _ = version_files
        readme = root / "gco_mcp" / "README.md"

        bump_version.update_mcp_readme_release_refs("2.0.0")

        content = readme.read_text(encoding="utf-8")
        assert "GCO_REF=v2.0.0" in content
        assert ".git@v2.0.0" in content
        assert "historical first release: v3.2.0" in content

    def test_dry_run_no_change(self, version_files):
        root, _, _, _ = version_files
        readme = root / "gco_mcp" / "README.md"
        original = readme.read_text(encoding="utf-8")

        bump_version.update_mcp_readme_release_refs("2.0.0", dry_run=True)

        assert readme.read_text(encoding="utf-8") == original


class TestUpdateAnalyticsDoc:
    def test_updates_the_studio_install_pin_only(self, version_files):
        root, _, _, _ = version_files
        doc = root / "docs" / "ANALYTICS.md"

        bump_version.update_analytics_doc_release_ref("2.0.0")

        content = doc.read_text(encoding="utf-8")
        assert content.startswith("GCO_REF=v2.0.0   # the GCO release your deployment runs\n")
        assert "@${GCO_REF}" in content
        assert "added in v3.2.0" in content

    def test_dry_run_no_change(self, version_files):
        root, _, _, _ = version_files
        doc = root / "docs" / "ANALYTICS.md"
        original = doc.read_text(encoding="utf-8")

        bump_version.update_analytics_doc_release_ref("2.0.0", dry_run=True)

        assert doc.read_text(encoding="utf-8") == original


class TestRenderMcpInstallTable:
    def test_embeds_release_ref_in_every_deeplink(self):
        table = bump_version.render_mcp_install_table("9.9.9")

        # Kiro and VS Code embed the URL-encoded config JSON.
        encoded_ref = urllib.parse.quote('.git@v9.9.9"', safe="")
        assert "https://kiro.dev/launch/mcp/add?name=gco&config=" in table
        assert "https://insiders.vscode.dev/redirect/mcp/install?name=gco&config=" in table
        assert table.count(encoded_ref) == 2

        # Grok Build embeds the same config base64-encoded, on the cursor.com
        # install page it kept through the rename.
        grok_build_match = re.search(r"cursor\.com/install-mcp\?name=gco&config=([^\"]+)", table)
        assert grok_build_match is not None
        decoded = base64.b64decode(urllib.parse.unquote(grok_build_match.group(1))).decode("utf-8")
        config = json.loads(decoded)
        assert config["command"] == "uvx"
        assert config["args"][-1] == "gco-mcp"
        assert config["args"][-2].endswith(".git@v9.9.9")

    def test_wrapped_in_ownership_markers(self):
        table = bump_version.render_mcp_install_table("1.0.0")
        assert table.startswith(bump_version.MCP_INSTALL_TABLE_BEGIN)
        assert table.endswith(bump_version.MCP_INSTALL_TABLE_END)


class TestUpdateRootReadmeInstallTable:
    def test_regenerates_block_and_preserves_surroundings(self, version_files):
        root, _, _, _ = version_files
        readme = root / "README.md"

        bump_version.update_root_readme_install_table("2.0.0")

        content = readme.read_text(encoding="utf-8")
        assert content.startswith("# Fake project\n\nintro prose\n\n")
        assert content.endswith("\n\ntrailing prose\n")
        assert bump_version.render_mcp_install_table("2.0.0") in content
        assert "v1.2.3" not in content

    def test_dry_run_no_change(self, version_files):
        root, _, _, _ = version_files
        readme = root / "README.md"
        original = readme.read_text(encoding="utf-8")

        bump_version.update_root_readme_install_table("2.0.0", dry_run=True)

        assert readme.read_text(encoding="utf-8") == original

    def test_missing_markers_raises(self, version_files):
        root, _, _, _ = version_files
        (root / "README.md").write_text("no markers here\n", encoding="utf-8")
        with pytest.raises(ValueError, match="markers not found"):
            bump_version.update_root_readme_install_table("2.0.0")


class TestUpdateUpgradeNotes:
    """A release names itself in the notes written for it, and they form its group."""

    def test_dates_the_unreleased_notes_and_moves_them_into_the_new_group(
        self, version_files, capsys
    ):
        root, _, _, _ = version_files
        guide = root / "docs" / "UPGRADING.md"

        bump_version.update_upgrade_notes("1.3.0")

        assert guide.read_text(encoding="utf-8") == _dated(UPGRADING_SAMPLE, "1.3.0")
        out = capsys.readouterr().out
        assert 'Updated docs/UPGRADING.md (2 upgrade notes now open "Since v1.3.0.")' in out

    def test_one_note_is_counted_in_the_singular(self, version_files, capsys):
        root, _, _, _ = version_files
        guide = root / "docs" / "UPGRADING.md"
        guide.write_text(
            "## Release notes for running deployments\n\n### Unreleased\n\n#### Note\n\n"
            "Since the release after v1.2.3.\n\n"
            f"## Table of Contents\n\n{CONTENTS_BEGIN}\n{CONTENTS_END}\n",
            encoding="utf-8",
        )

        bump_version.update_upgrade_notes("1.3.0")

        assert guide.read_text(encoding="utf-8").startswith(
            "## Release notes for running deployments\n\n### v1.3.0\n\n#### Note\n\n"
            "Since v1.3.0.\n\n"
        )
        assert '(1 upgrade note now open "Since v1.3.0.")' in capsys.readouterr().out

    def test_dry_run_counts_the_notes_and_writes_nothing(self, version_files, capsys):
        root, _, _, _ = version_files
        guide = root / "docs" / "UPGRADING.md"

        bump_version.update_upgrade_notes("1.3.0", dry_run=True)

        assert guide.read_text(encoding="utf-8") == UPGRADING_SAMPLE
        out = capsys.readouterr().out
        assert (
            '[dry-run] Would update docs/UPGRADING.md (2 upgrade notes to open "Since v1.3.0.")'
            in out
        )

    @pytest.mark.parametrize("dry_run", [False, True])
    def test_with_every_note_dated_the_file_is_left_alone(self, version_files, capsys, dry_run):
        root, _, _, _ = version_files
        guide = root / "docs" / "UPGRADING.md"
        released = _dated(UPGRADING_SAMPLE, "1.2.3")
        guide.write_text(released, encoding="utf-8")
        before = guide.stat().st_mtime_ns

        bump_version.update_upgrade_notes("1.3.0", dry_run=dry_run)

        assert guide.read_text(encoding="utf-8") == released
        assert guide.stat().st_mtime_ns == before
        out = capsys.readouterr().out
        assert 'docs/UPGRADING.md: no upgrade note opens "Since the release after vX.Y.Z."' in out

    @pytest.mark.parametrize(
        ("dry_run", "summary"),
        [
            (False, "✓ Updated docs/UPGRADING.md (release groups and contents list refreshed)"),
            (
                True,
                "[dry-run] Would update docs/UPGRADING.md "
                "(release groups and contents list to refresh)",
            ),
        ],
    )
    def test_a_misplaced_note_and_a_stale_contents_list_are_put_right(
        self, version_files, capsys, dry_run, summary
    ):
        """With nothing to date, the bump still leaves the guide in its release-group shape."""
        root, _, _, _ = version_files
        guide = root / "docs" / "UPGRADING.md"
        released = _dated(UPGRADING_SAMPLE, "1.2.3")
        # "Shipped earlier" lost its group heading, so it sits under v1.2.3, and
        # the contents list names a group the guide no longer has.
        misplaced = released.replace("### v1.2.0\n\n", "", 1)
        guide.write_text(misplaced, encoding="utf-8")

        bump_version.update_upgrade_notes("1.3.0", dry_run=dry_run)

        assert summary in capsys.readouterr().out
        assert guide.read_text(encoding="utf-8") == (misplaced if dry_run else released)

    def test_a_major_release_moves_the_earlier_majors_to_the_archive(self, version_files, capsys):
        root, _, _, _ = version_files

        bump_version.update_upgrade_notes("2.0.0")

        docs = root / "docs"
        assert (docs / "UPGRADING.md").read_text(encoding="utf-8") == _without_v120(
            _dated(UPGRADING_SAMPLE, "2.0.0")
        )
        assert (docs / "UPGRADING_ARCHIVE.md").read_text(encoding="utf-8") == _archive_with_v120()
        out = capsys.readouterr().out
        assert (
            '✓ Updated docs/UPGRADING.md (2 upgrade notes now open "Since v2.0.0."; '
            "1 release group moved to docs/UPGRADING_ARCHIVE.md)"
        ) in out
        assert (
            "✓ Updated docs/UPGRADING_ARCHIVE.md (1 release group from docs/UPGRADING.md: v1.2.0)"
        ) in out

    def test_a_major_release_dry_run_names_the_groups_and_writes_nothing(
        self, version_files, capsys
    ):
        root, _, _, _ = version_files
        guide = root / "docs" / "UPGRADING.md"
        guide.write_text(_dated(UPGRADING_SAMPLE, "1.2.3"), encoding="utf-8")

        bump_version.update_upgrade_notes("2.0.0", dry_run=True)

        out = capsys.readouterr().out
        assert (
            "[dry-run] Would update docs/UPGRADING.md "
            "(2 release groups to move to docs/UPGRADING_ARCHIVE.md)"
        ) in out
        assert (
            "[dry-run] Would update docs/UPGRADING_ARCHIVE.md "
            "(2 release groups from docs/UPGRADING.md: v1.2.3, v1.2.0)"
        ) in out
        assert guide.read_text(encoding="utf-8") == _dated(UPGRADING_SAMPLE, "1.2.3")
        archive = root / "docs" / "UPGRADING_ARCHIVE.md"
        assert archive.read_text(encoding="utf-8") == ARCHIVE_SAMPLE

    def test_a_major_release_with_no_earlier_major_leaves_both_guides(self, version_files, capsys):
        root, _, _, _ = version_files
        guide = root / "docs" / "UPGRADING.md"
        current = _without_v120(_dated(UPGRADING_SAMPLE, "2.0.0"))
        guide.write_text(current, encoding="utf-8")

        bump_version.update_upgrade_notes("2.0.0")

        assert guide.read_text(encoding="utf-8") == current
        archive = root / "docs" / "UPGRADING_ARCHIVE.md"
        assert archive.read_text(encoding="utf-8") == ARCHIVE_SAMPLE
        assert "UPGRADING_ARCHIVE" not in capsys.readouterr().out

    def test_an_archive_without_the_section_fails_a_major_release(self, version_files):
        root, _, _, _ = version_files
        (root / "docs" / "UPGRADING_ARCHIVE.md").write_text("# Archive\n", encoding="utf-8")

        with pytest.raises(ValueError, match="cannot be archived") as raised:
            bump_version.update_upgrade_notes("2.0.0")

        assert str(raised.value) == (
            "docs/UPGRADING.md and docs/UPGRADING_ARCHIVE.md: no '## Release notes for running "
            "deployments' line; the earlier majors' notes cannot be archived."
        )
        assert (root / "docs" / "UPGRADING.md").read_text(encoding="utf-8") == UPGRADING_SAMPLE

    def test_a_guide_without_its_contents_markers_fails_the_bump(self, version_files):
        root, _, _, _ = version_files
        guide = root / "docs" / "UPGRADING.md"
        guide.write_text(UPGRADING_SAMPLE.replace(CONTENTS_END, ""), encoding="utf-8")

        with pytest.raises(ValueError, match="one contents block") as raised:
            bump_version.update_upgrade_notes("1.3.0")

        assert str(raised.value).endswith("; its upgrade notes cannot be dated.")

    def test_line_endings_are_kept(self, version_files):
        root, _, _, _ = version_files
        guide = root / "docs" / "UPGRADING.md"
        guide.write_bytes(UPGRADING_SAMPLE.replace("\n", "\r\n").encode("utf-8"))

        bump_version.update_upgrade_notes("1.3.0")

        assert guide.read_bytes() == (
            _dated(UPGRADING_SAMPLE, "1.3.0").replace("\n", "\r\n").encode("utf-8")
        )

    def test_a_guide_without_the_section_fails_the_bump(self, version_files):
        root, _, _, _ = version_files
        guide = root / "docs" / "UPGRADING.md"
        guide.write_text(
            "# Upgrading\n\n### A note\n\nSince the release after v1.2.3.\n", encoding="utf-8"
        )

        with pytest.raises(ValueError, match="cannot be dated") as raised:
            bump_version.update_upgrade_notes("2.0.0")

        assert str(raised.value) == (
            "docs/UPGRADING.md: no '## Release notes for running deployments' line; "
            "its upgrade notes cannot be dated."
        )
        assert "Since the release after v1.2.3." in guide.read_text(encoding="utf-8")

    def test_the_real_guide_changes_only_the_unreleased_first_lines(self):
        text = REAL_UPGRADING.read_text(encoding="utf-8")
        unreleased = {
            first
            for _heading, first in bump_version.release_notes(text)
            if first.startswith("Since the release after ")
        }

        dated, counts = bump_version.date_unreleased_upgrade_notes(text, "99.0.0")
        count = sum(counts.values())

        changed = [
            (before, after)
            for before, after in zip(text.splitlines(), dated.splitlines(), strict=True)
            if before != after
        ]
        assert len(changed) == count
        assert {before for before, _ in changed} <= unreleased
        assert {after for _, after in changed} <= {"Since v99.0.0."}
        notes = bump_version.release_notes(dated)
        assert all(bump_version.SINCE_LINE.fullmatch(first) for _heading, first in notes)
        assert not any(first.startswith("Since the release after") for _heading, first in notes)
        # The phrase inside a sentence is prose, not a note's first line
        # (UPGRADING_SAMPLE has one): only first lines changed.
        assert all(after.startswith("Since v") for _before, after in changed)

    def test_the_real_guide_regroups_into_the_release_being_cut(self):
        """The Unreleased notes become the new release's group, first, in their order."""
        upgrade_notes = bump_version.upgrade_notes
        text = REAL_UPGRADING.read_text(encoding="utf-8")
        before = upgrade_notes.parse(text).groups
        waiting = [
            note.heading
            for group in before
            if group.title == upgrade_notes.UNRELEASED
            for note in group.notes
        ]

        dated, _counts = bump_version.date_unreleased_upgrade_notes(text, "99.0.0")
        after = upgrade_notes.parse(upgrade_notes.with_contents(upgrade_notes.regroup(dated)))

        released = [group for group in before if group.title != upgrade_notes.UNRELEASED]
        if waiting:
            assert after.groups[0].title == "v99.0.0"
            assert [note.heading for note in after.groups[0].notes] == waiting
            assert after.groups[1:] == released
        else:
            assert after.groups == released


class TestReleaseTags:
    """Which release a "Since the release after vX.Y.Z." note shipped in, from the release tags."""

    def test_a_note_merged_while_its_release_was_cut_joins_that_release(self, version_files):
        root, _, _, _ = version_files
        guide = root / "docs" / "UPGRADING.md"

        with patch.object(
            bump_version, "released_versions", return_value=["1.1.0", "1.2.0", "1.2.3"]
        ):
            bump_version.update_upgrade_notes("1.3.0")

        groups = bump_version.upgrade_notes.parse(guide.read_text(encoding="utf-8")).groups
        notes = {group.title: [note.heading for note in group.notes] for group in groups}
        # "after v1.2.3": no later tag, so the release being cut.
        assert notes["v1.3.0"] == ["Written for this release"]
        # "after v1.1.0": v1.2.0 was cut after it and shipped the note.
        assert notes["v1.2.0"] == ["Shipped earlier", "Written before the last release was cut"]
        assert [group.title for group in groups] == ["v1.3.0", "v1.2.0"]
        assert groups[1].notes[1].first_line == "Since v1.2.0."

    def test_the_summary_names_every_release_it_dated_notes_to(self, version_files, capsys):
        with patch.object(bump_version, "released_versions", return_value=["1.1.0", "1.2.0"]):
            bump_version.update_upgrade_notes("1.3.0", dry_run=True)

        out = capsys.readouterr().out
        assert (
            '[dry-run] Would update docs/UPGRADING.md (1 upgrade note to open "Since v1.3.0.", '
            '1 "Since v1.2.0.")'
        ) in out

    def test_notes_dated_only_to_earlier_releases_name_the_newest_first(
        self, version_files, capsys
    ):
        root, _, _, _ = version_files
        guide = root / "docs" / "UPGRADING.md"
        guide.write_text(
            f"## Table of Contents\n\n{CONTENTS_BEGIN}\n{CONTENTS_END}\n\n"
            "## Release notes for running deployments\n\n### Unreleased\n\n"
            "#### One\n\nSince the release after v1.0.0.\n\n"
            "#### Two\n\nSince the release after v1.1.0.\n",
            encoding="utf-8",
        )

        with patch.object(
            bump_version, "released_versions", return_value=["1.0.0", "1.1.0", "1.2.0"]
        ):
            bump_version.update_upgrade_notes("1.3.0")

        out = capsys.readouterr().out
        assert (
            'Updated docs/UPGRADING.md (1 upgrade note now open "Since v1.2.0.", 1 "Since v1.1.0.")'
        ) in out
        groups = bump_version.upgrade_notes.parse(guide.read_text(encoding="utf-8")).groups
        assert [group.title for group in groups] == ["v1.2.0", "v1.1.0"]

    @pytest.mark.parametrize(
        ("named", "released", "shipped"),
        [
            ("1.2.3", [], "2.0.0"),
            ("1.2.3", ["1.2.3"], "2.0.0"),
            ("1.2.3", ["1.10.0", "1.3.0", "1.2.3"], "1.3.0"),
            ("1.9.0", ["1.10.0", "1.9.0"], "1.10.0"),
        ],
    )
    def test_release_shipping(self, named, released, shipped):
        assert bump_version.release_shipping(named, "2.0.0", released) == shipped

    def test_released_versions_reads_the_release_tags(self, tmp_path):
        env = {
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.invalid",
            "PATH": os.environ["PATH"],
            "HOME": str(tmp_path),
        }
        for args in (
            ["init", "-q"],
            ["commit", "-q", "--allow-empty", "-m", "c"],
            ["tag", "v1.2.3"],
            ["tag", "v1.10.0"],
            ["tag", "vnext"],
            ["tag", "1.0.0"],
        ):
            subprocess.run(["git", *args], cwd=tmp_path, env=env, check=True)

        assert sorted(bump_version.released_versions(tmp_path)) == ["1.10.0", "1.2.3"]

    def test_released_versions_is_empty_when_git_cannot_list_tags(self, tmp_path):
        with patch.object(bump_version.subprocess, "run") as run:
            run.return_value.returncode = 128
            run.return_value.stdout = ""
            assert bump_version.released_versions(tmp_path) == []

    def test_released_versions_is_empty_without_git(self, tmp_path):
        with patch.object(bump_version.subprocess, "run", side_effect=FileNotFoundError("git")):
            assert bump_version.released_versions(tmp_path) == []

    def test_released_versions_defaults_to_the_project(self):
        with patch.object(bump_version.subprocess, "run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = "v9.4.0\nv9.3.0\n"
            assert bump_version.released_versions() == ["9.4.0", "9.3.0"]
        assert run.call_args.kwargs["cwd"] == bump_version.PROJECT_ROOT


class TestSetVersion:
    def test_updates_all_version_surfaces(self, version_files):
        root, version_file, version_py, cli_init = version_files
        bump_version.set_version("5.0.0")
        assert version_file.read_text() == "5.0.0\n"
        assert '__version__ = "5.0.0"' in version_py.read_text()
        assert '__version__ = "5.0.0"' in cli_init.read_text()
        mcp_readme = (root / "gco_mcp" / "README.md").read_text(encoding="utf-8")
        assert "GCO_REF=v5.0.0" in mcp_readme
        assert ".git@v5.0.0" in mcp_readme
        root_readme = (root / "README.md").read_text(encoding="utf-8")
        assert bump_version.render_mcp_install_table("5.0.0") in root_readme
        analytics_doc = (root / "docs" / "ANALYTICS.md").read_text(encoding="utf-8")
        assert "GCO_REF=v5.0.0" in analytics_doc
        upgrading = (root / "docs" / "UPGRADING.md").read_text(encoding="utf-8")
        assert upgrading == _without_v120(_dated(UPGRADING_SAMPLE, "5.0.0"))
        archive = (root / "docs" / "UPGRADING_ARCHIVE.md").read_text(encoding="utf-8")
        assert archive == _archive_with_v120()

    def test_dry_run_updates_nothing(self, version_files, capsys):
        root, version_file, version_py, cli_init = version_files
        mcp_readme = root / "gco_mcp" / "README.md"
        analytics_doc = root / "docs" / "ANALYTICS.md"
        root_readme = root / "README.md"
        upgrading = root / "docs" / "UPGRADING.md"
        archive = root / "docs" / "UPGRADING_ARCHIVE.md"
        orig_version = version_file.read_text()
        orig_py = version_py.read_text()
        orig_cli = cli_init.read_text()
        orig_mcp = mcp_readme.read_text(encoding="utf-8")
        orig_analytics = analytics_doc.read_text(encoding="utf-8")
        orig_root = root_readme.read_text(encoding="utf-8")
        bump_version.set_version("5.0.0", dry_run=True)
        assert version_file.read_text() == orig_version
        assert version_py.read_text() == orig_py
        assert cli_init.read_text() == orig_cli
        assert mcp_readme.read_text(encoding="utf-8") == orig_mcp
        assert analytics_doc.read_text(encoding="utf-8") == orig_analytics
        assert root_readme.read_text(encoding="utf-8") == orig_root
        assert upgrading.read_text(encoding="utf-8") == UPGRADING_SAMPLE
        assert archive.read_text(encoding="utf-8") == ARCHIVE_SAMPLE
        out = capsys.readouterr().out
        assert "[dry-run] Would update docs/UPGRADING.md (2 upgrade notes" in out
        assert "[dry-run] Would update docs/UPGRADING_ARCHIVE.md (1 release group" in out


class TestMain:
    def test_no_args_shows_current_version(self, version_files, capsys):
        with patch.object(sys, "argv", ["bump_version.py"]):
            bump_version.main()
        out = capsys.readouterr().out
        assert "Current version: 1.2.3" in out
        assert "VERSION" in out
        assert "gco/_version.py" in out
        assert "cli/__init__.py" in out
        assert "README.md  (MCP install buttons)" in out
        assert "docs/ANALYTICS.md  (Studio CLI install ref)" in out
        assert 'docs/UPGRADING.md  (upgrade notes\' "Since the release after" lines)' in out
        assert (
            "docs/UPGRADING_ARCHIVE.md  (earlier majors' upgrade notes, on a major release)" in out
        )

    @pytest.mark.parametrize(
        ("bump", "unchanged"), [("major", set()), ("minor", {"docs/UPGRADING_ARCHIVE.md"})]
    )
    def test_the_git_add_names_every_file_the_bump_changed(
        self, version_files, capsys, bump, unchanged
    ):
        """The manual release stages what the bump wrote; only a major release writes the archive."""
        root, _, _, _ = version_files
        before = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}
        with patch.object(sys, "argv", ["bump_version.py", bump]):
            bump_version.main()
        changed = {
            path.relative_to(root).as_posix()
            for path, content in before.items()
            if path.read_bytes() != content
        }
        (git_add,) = [line for line in capsys.readouterr().out.splitlines() if "git add " in line]
        staged = git_add.split("git add ", 1)[1].split()
        assert set(staged) - changed == unchanged
        assert changed <= set(staged)
        assert "docs/UPGRADING.md" in staged
        assert staged == [
            path.relative_to(root).as_posix() for path, _ in bump_version.version_locations()
        ]

    def test_patch_bump(self, version_files, capsys):
        _, version_file, version_py, cli_init = version_files
        with patch.object(sys, "argv", ["bump_version.py", "patch"]):
            bump_version.main()
        out = capsys.readouterr().out
        assert "1.2.3 -> 1.2.4" in out
        assert version_file.read_text() == "1.2.4\n"
        assert '__version__ = "1.2.4"' in version_py.read_text()
        assert '__version__ = "1.2.4"' in cli_init.read_text()
        assert "git push -u origin HEAD" in out
        assert "gh pr create --base main --title 'Release v1.2.4'" in out
        assert "release-publish.yml creates the tag" in out
        assert "git push origin main" not in out
        assert "git tag" not in out

    def test_minor_bump(self, version_files, capsys):
        _, version_file, version_py, _ = version_files
        with patch.object(sys, "argv", ["bump_version.py", "minor"]):
            bump_version.main()
        assert version_file.read_text() == "1.3.0\n"
        assert '__version__ = "1.3.0"' in version_py.read_text()

    def test_major_bump(self, version_files, capsys):
        root, version_file, version_py, _ = version_files
        with patch.object(sys, "argv", ["bump_version.py", "major"]):
            bump_version.main()
        assert version_file.read_text() == "2.0.0\n"
        assert '__version__ = "2.0.0"' in version_py.read_text()
        archive = (root / "docs" / "UPGRADING_ARCHIVE.md").read_text(encoding="utf-8")
        assert archive == _archive_with_v120()

    def test_dry_run_flag(self, version_files, capsys):
        _, version_file, version_py, _ = version_files
        orig_version = version_file.read_text()
        orig_py = version_py.read_text()
        with patch.object(sys, "argv", ["bump_version.py", "patch", "--dry-run"]):
            bump_version.main()
        out = capsys.readouterr().out
        assert "[dry-run]" in out
        assert version_file.read_text() == orig_version
        assert version_py.read_text() == orig_py

    def test_dry_run_short_flag(self, version_files, capsys):
        _, version_file, _, _ = version_files
        original = version_file.read_text()
        with patch.object(sys, "argv", ["bump_version.py", "minor", "-n"]):
            bump_version.main()
        assert version_file.read_text() == original

    def test_invalid_bump_type_exits(self, version_files):
        with (
            patch.object(sys, "argv", ["bump_version.py", "hotfix"]),
            pytest.raises(SystemExit),
        ):
            bump_version.main()

    def test_case_insensitive(self, version_files, capsys):
        _, version_file, version_py, _ = version_files
        with patch.object(sys, "argv", ["bump_version.py", "PATCH"]):
            bump_version.main()
        assert version_file.read_text() == "1.2.4\n"
        assert '__version__ = "1.2.4"' in version_py.read_text()
