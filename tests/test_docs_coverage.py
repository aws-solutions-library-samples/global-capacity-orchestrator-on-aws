"""Documentation-coverage guards: the generated test index, BATS counts,
package file tables and upgrade-guide contents list are current, every `gco`
Click command is documented in `docs/CLI.md`, every registered MCP tool
appears in `gco_mcp/tools/README.md`, every documented `uvx` /
`uv tool install` snippet pins the project's minimum Python, and the wiki's
copy-paste commands and example paths exist.

Nine checks fail CI when reference docs fall behind the code they describe:

* test_tests_readme_index_is_current: tests/README.md's per-module index is
  what scripts/generate_doc_indexes.py renders from the module docstrings and
  tests/categories.toml, so every top-level tests/*.py module has a docstring,
  a category and a current row.
* test_bats_readme_counts_are_current: the per-file @test counts and the total
  in tests/BATS/README.md match the suites.
* test_package_file_indexes_are_current: the file table of every package
  README in generate_doc_indexes.FILE_INDEX_READMES is what the module
  docstrings and the subdirectories' READMEs render, so a new module or
  subdirectory there has a description and a current row.
* test_upgrade_guides_contents_are_current: the contents list of
  docs/UPGRADING.md is the one scripts/upgrade_notes.py generates from its
  headings, the release groups of its release notes included.
* test_every_cli_command_is_documented: every command in the gco Click tree is
  documented in docs/CLI.md (matched as `gco <path>`).
* test_every_mcp_tool_is_documented: every registered MCP tool (all feature
  flags on) appears in gco_mcp/tools/README.md.
* test_every_documented_uvx_invocation_pins_the_project_python: every uvx / uv
  tool install snippet in gco_mcp/README.md pins --python to the minimum
  version from pyproject's requires-python.
* test_every_wiki_gco_invocation_is_a_real_command: every `gco <group>
  [<subcommand>]` inside a wiki shell block resolves in the Click tree (the
  wiki's copy-paste commands are the first thing a newcomer runs).
* test_every_wiki_example_manifest_exists: every `examples/…` path the wiki
  names is a shipped file.

A stale generated index fails with a diff and the command that regenerates it.
The other guards fail with the full list of undocumented items, so the fix is
mechanical: add the missing entry, with a short description, to the doc. Each
guard also asserts a sanity floor on the number of items it discovered, so a
broken enumeration (an import error, an empty subprocess result) fails loudly
instead of passing vacuously. The MCP catalog is listed in a subprocess with
GCO_ENABLE_ALL_TOOLS set (``generate_doc_indexes.mcp_tool_modules``) so the
guard sees the full set without perturbing the import-time tool registration
the other MCP tests rely on.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

from scripts import generate_doc_indexes

REPO_ROOT = Path(__file__).resolve().parent.parent
TESTS_DIR = REPO_ROOT / "tests"


def _assert_generated_docs_current(target: str) -> None:
    problems = generate_doc_indexes.check(REPO_ROOT, [target])
    assert not problems, (
        "\n\n".join(problems)
        + f"\n\nRegenerate with: {generate_doc_indexes.command('write', [target])}"
    )


def test_tests_readme_index_is_current() -> None:
    _assert_generated_docs_current("tests-index")
    readme = (TESTS_DIR / "README.md").read_text(encoding="utf-8")
    rows = set(re.findall(r"^\| `([^`]+\.py)` \|", readme, re.MULTILINE))
    modules = {path.name for path in TESTS_DIR.glob("*.py")}
    assert len(modules) > 100, f"sanity floor: only discovered {len(modules)} modules"
    missing = sorted(modules - rows)
    assert not missing, f"modules without a row in tests/README.md: {missing}"


def test_bats_readme_counts_are_current() -> None:
    _assert_generated_docs_current("bats-index")
    counts = generate_doc_indexes.bats_counts(REPO_ROOT)
    assert sum(counts.values()) > 100, f"sanity floor: only counted {counts}"


def test_package_file_indexes_are_current() -> None:
    _assert_generated_docs_current("file-index")
    rows = 0
    for readme in generate_doc_indexes.FILE_INDEX_READMES:
        text = (REPO_ROOT / readme).read_text(encoding="utf-8")
        block = text.partition(generate_doc_indexes.FILE_INDEX_BEGIN)[2].partition(
            generate_doc_indexes.FILE_INDEX_END
        )[0]
        listed = set(re.findall(r"^\| `([^`]+\.py)` \|", block, re.MULTILINE))
        modules = {path.name for path in (REPO_ROOT / readme).parent.glob("*.py")}
        assert listed == modules, f"{readme}: rows {sorted(listed ^ modules)} do not match"
        rows += len(listed)
    assert rows > 50, f"sanity floor: only {rows} module rows across the package READMEs"


def test_upgrade_guides_contents_are_current() -> None:
    _assert_generated_docs_current("upgrade-notes")
    assert generate_doc_indexes.UPGRADE_GUIDES, "sanity floor: no upgrade guide is listed"


def _iter_cli_commands(cmd: object, prefix: str = "") -> list[str]:
    out: list[str] = []
    for name, sub in sorted(getattr(cmd, "commands", {}).items()):
        path = (prefix + " " + name).strip()
        out.append(path)
        out.extend(_iter_cli_commands(sub, path))
    return out


def test_every_cli_command_is_documented() -> None:
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    from cli.main import cli

    doc = (REPO_ROOT / "docs" / "CLI.md").read_text(encoding="utf-8")
    commands = _iter_cli_commands(cli)
    assert len(commands) > 50, f"sanity floor: only walked {len(commands)} CLI commands"
    missing = [c for c in commands if not re.search(r"gco " + re.escape(c) + r"(?![\w-])", doc)]
    assert not missing, (
        "CLI commands missing from docs/CLI.md (document each as a `gco <command>` entry):\n "
        + "\n ".join(missing)
    )


def test_every_mcp_tool_is_documented() -> None:
    readme = (REPO_ROOT / "gco_mcp" / "tools" / "README.md").read_text(encoding="utf-8")
    names = sorted(generate_doc_indexes.mcp_tool_modules(REPO_ROOT, all_flags=True))
    assert len(names) >= 100, f"sanity floor: only enumerated {len(names)} MCP tools"
    missing = [n for n in names if n not in readme]
    assert not missing, (
        "MCP tools missing from gco_mcp/tools/README.md (add a Tool Reference row for each):\n "
        + "\n ".join(missing)
    )


def _project_minimum_python() -> str:
    """The project's minimum Python (``X.Y``) from pyproject's requires-python.

    Single source of truth for the version every documented ``uvx`` /
    ``uv tool install`` invocation must request: when ``requires-python``
    moves (e.g. to >= 3.15), this guard fails on every stale ``--python``
    value so the docs bump in the same change.
    """
    import tomllib

    with (REPO_ROOT / "pyproject.toml").open("rb") as fh:
        pyproject = tomllib.load(fh)
    requires = pyproject["project"]["requires-python"]
    match = re.fullmatch(r">=\s*(\d+\.\d+)", requires.strip())
    assert match, (
        f"requires-python {requires!r} is not the expected '>=X.Y' shape; "
        "update _project_minimum_python() alongside it"
    )
    return match.group(1)


def test_every_documented_uvx_invocation_pins_the_project_python() -> None:
    """uvx / uv tool install snippets pin --python to the project's version.

    ``uvx`` resolves against the host's default interpreter unless told
    otherwise, so on machines whose default Python is older than the
    project's ``requires-python`` a documented invocation without
    ``--python`` fails resolution with ``No solution found … does not
    satisfy Python>=3.14``. With ``--python <min>`` uv selects a matching
    interpreter and auto-downloads a managed CPython when the host has
    none, so the snippet works on any machine.

    The guard checks both presence and value: every ``--python`` in
    gco_mcp/README.md's uvx JSON configs and shell snippets must equal the
    minimum version from pyproject's ``requires-python``, so a future
    Python bump cannot leave the documented commands requesting a stale
    interpreter. Failures list each offender; the fix is mechanical.
    """
    expected = _project_minimum_python()
    readme = (REPO_ROOT / "gco_mcp" / "README.md").read_text(encoding="utf-8")
    offenders: list[str] = []

    # JSON config blocks: every mcpServers entry that launches THIS package's
    # gco-mcp via uvx must carry --python immediately followed by the
    # project's minimum version. Entries for third-party servers documented
    # alongside (aws-docs, fetch, …) have their own Python requirements and
    # are out of scope.
    json_blocks = re.findall(r"```json\n(.*?)```", readme, flags=re.DOTALL)
    uvx_json_entries = 0
    for block in json_blocks:
        try:
            payload = json.loads(block)
        except json.JSONDecodeError:
            continue
        for name, server in (payload.get("mcpServers") or {}).items():
            args_blob = json.dumps(server.get("args") or [])
            if server.get("command") != "uvx" or "gco-mcp" not in args_blob:
                continue
            uvx_json_entries += 1
            args = list(server.get("args") or [])
            if "--python" not in args:
                offenders.append(f"mcpServers[{name!r}] json block missing --python in args")
                continue
            value_index = args.index("--python") + 1
            value = args[value_index] if value_index < len(args) else "<missing>"
            if value != expected:
                offenders.append(
                    f"mcpServers[{name!r}] json block pins --python {value!r}, "
                    f"expected {expected!r}"
                )

    # Shell snippets: any uvx run or uv tool install of THIS package must
    # carry --python <expected> on the same line. Scoped to lines that
    # reference the gco-mcp script or the GCO repository so documented
    # third-party uvx commands stay out of scope.
    uvx_shell_lines = 0
    for line in readme.splitlines():
        stripped = line.strip()
        is_ours = "gco-mcp" in stripped or "global-capacity-orchestrator-on-aws" in stripped
        is_uvx_run = "uvx " in stripped and "--from" in stripped
        is_tool_install = stripped.startswith("uv tool install")
        if not is_ours or not (is_uvx_run or is_tool_install):
            continue
        uvx_shell_lines += 1
        match = re.search(r"--python\s+(\S+)", stripped)
        if match is None:
            offenders.append(f"shell snippet missing --python: {stripped}")
        elif match.group(1) != expected:
            offenders.append(
                f"shell snippet pins --python {match.group(1)!r}, expected {expected!r}: {stripped}"
            )

    # Sanity floors so a broken enumeration fails loudly instead of passing
    # vacuously (same pattern as the other guards in this module).
    assert uvx_json_entries >= 5, (
        f"sanity floor: only discovered {uvx_json_entries} uvx JSON config entries"
    )
    assert uvx_shell_lines >= 2, (
        f"sanity floor: only discovered {uvx_shell_lines} uvx/uv-tool shell snippets"
    )
    assert not offenders, (
        "Documented uvx invocations out of sync with requires-python "
        f"(every one must pin --python {expected}):\n  " + "\n  ".join(offenders)
    )


# =============================================================================
# Wiki quick-start commands
# =============================================================================

_WIKI_DIR = REPO_ROOT / "wiki_source"
_FENCED_BLOCK = re.compile(r"```(?:bash|sh|shell|console)\n(.*?)```", re.DOTALL)
#: ``gco <group> [<subcommand>]`` at the start of a shell line (after an
#: optional prompt or ``&&`` chain), ignoring the global options that may sit
#: between ``gco`` and the group (``gco -o json jobs policy``).
_GCO_INVOCATION = re.compile(
    r"(?:^|&&|\|\|)\s*gco(?:\s+-\S+(?:\s+[^-\s]\S*)?)*\s+([a-z][a-z-]*)(?:\s+([a-z][a-z-]*))?"
)
_EXAMPLE_PATH = re.compile(r"\bexamples/[\w./-]+\.(?:yaml|yml|json)\b")


def _wiki_shell_lines() -> list[tuple[str, str]]:
    """``(page, line)`` for every non-comment line inside a wiki shell block."""
    out: list[tuple[str, str]] = []
    for page in sorted(_WIKI_DIR.glob("*.md")):
        text = page.read_text(encoding="utf-8")
        for block in _FENCED_BLOCK.findall(text):
            for raw in block.splitlines():
                line = raw.split("#", 1)[0].strip()
                if line and not line.startswith("#"):
                    out.append((page.name, line))
    return out


def test_every_wiki_gco_invocation_is_a_real_command() -> None:
    """The wiki's copy-paste commands must exist in the Click tree.

    The wiki is the first thing a newcomer runs; a renamed subcommand there
    is the most expensive kind of documentation rot. ``gco <group>`` and
    ``gco <group> <subcommand>`` tokens inside every shell block are checked
    against the real command tree (option-only lines such as ``gco --version``
    are skipped, since they carry no command path).
    """
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    from cli.main import cli

    commands = set(_iter_cli_commands(cli))
    groups = {c for c in commands if " " not in c}
    checked = 0
    offenders: list[str] = []
    for page, line in _wiki_shell_lines():
        for group, sub in _GCO_INVOCATION.findall(line):
            checked += 1
            if group not in groups:
                offenders.append(f"{page}: unknown command group 'gco {group}' in: {line}")
            elif (
                sub
                and f"{group} {sub}" not in commands
                and any(c.startswith(f"{group} ") for c in commands)
            ):
                offenders.append(f"{page}: unknown subcommand 'gco {group} {sub}' in: {line}")
    assert checked >= 10, f"sanity floor: only found {checked} gco invocations in wiki shell blocks"
    assert not offenders, "Wiki shell blocks invoke commands that do not exist:\n  " + "\n  ".join(
        offenders
    )


def test_every_wiki_example_manifest_exists() -> None:
    """``examples/…`` paths in wiki shell blocks and prose name shipped files."""
    checked = 0
    missing: list[str] = []
    for page in sorted(_WIKI_DIR.glob("*.md")):
        for rel in sorted(set(_EXAMPLE_PATH.findall(page.read_text(encoding="utf-8")))):
            checked += 1
            if not (REPO_ROOT / rel).is_file():
                missing.append(f"{page.name}: {rel}")
    assert checked >= 5, f"sanity floor: only found {checked} example paths in the wiki"
    assert not missing, "Wiki references example manifests that do not exist:\n  " + "\n  ".join(
        missing
    )
