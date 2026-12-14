"""Bidirectional contracts for human-facing repository inventories.
Bidirectional human-index contracts: all 43 top-level guides exactly match
`docs/README.md`; all 32 Click command modules exactly match the `docs/CLI.md`
TOC and `cli/README.md`; all 14 workflows have the same
six-primary/eight-satellite partition in the three authoritative inventories;
all six `image-*` dependency groups map one-to-one to Dockerfiles selecting
only their own group; and the platform's cost is stated once, in the README's
Sample Cost Table, which every other document links to.
"""

from __future__ import annotations

import re
import subprocess
import tomllib
from pathlib import Path

from cli.main import cli
from gco.service_images import SERVICE_DOCKERFILE, discover_services

ROOT = Path(__file__).resolve().parents[1]

_PRIMARY_WORKFLOWS = {
    "unit-tests.yml",
    "inference-streaming-proxy.yml",
    "floci-tests.yml",
    "integration-tests.yml",
    "security.yml",
    "lint.yml",
}

_NUMBER_WORDS = (
    "zero",
    "one",
    "two",
    "three",
    "four",
    "five",
    "six",
    "seven",
    "eight",
    "nine",
    "ten",
    "eleven",
    "twelve",
    "thirteen",
    "fourteen",
    "fifteen",
    "sixteen",
    "seventeen",
    "eighteen",
    "nineteen",
    "twenty",
)


def _spelled(count: int) -> str:
    """``count`` as the docs write it: a word, so prose counts can be checked."""
    assert 0 < count < len(_NUMBER_WORDS), f"add a word for {count} to _NUMBER_WORDS"
    return _NUMBER_WORDS[count]


def _prose(relative: str) -> str:
    """A doc's text with every whitespace run (line wraps included) as one space."""
    return " ".join((ROOT / relative).read_text(encoding="utf-8").split())


def _section(text: str, start: str, end: str | None) -> str:
    assert start in text, f"missing documentation section {start!r}"
    section = text.split(start, 1)[1]
    if end is not None:
        assert end in section, f"missing documentation section boundary {end!r}"
        section = section.split(end, 1)[0]
    return section


def _workflow_rows(section: str) -> set[str]:
    workflows: set[str] = set()
    for line in section.splitlines():
        if not line.startswith("|"):
            continue
        first_cell = line.split("|", 2)[1]
        match = re.search(
            r"(?:\.github/)?(?:workflows/)?([a-z0-9-]+\.yml)\b",
            first_cell,
        )
        if match:
            workflows.add(match.group(1))
    return workflows


def test_top_level_docs_index_is_exact() -> None:
    docs_dir = ROOT / "docs"
    actual = {path.name for path in docs_dir.glob("*.md") if path.name != "README.md"}
    index = (docs_dir / "README.md").read_text(encoding="utf-8")
    indexed = {
        target for target in re.findall(r"\]\(([A-Z][A-Z0-9_]+\.md)\)", index) if "/" not in target
    }
    assert len(actual) > 10, f"sanity floor: only found {sorted(actual)}"
    assert indexed == actual, (
        f"docs/README.md drifted; missing={sorted(actual - indexed)!r}, "
        f"stale={sorted(indexed - actual)!r}"
    )


def test_cli_toc_and_module_readme_match_command_modules() -> None:
    modules = sorted((ROOT / "cli" / "commands").glob("*_cmd.py"))
    expected_groups = set(cli.commands)
    expected_files = {path.name for path in modules}
    # Every top-level command group lives in its own *_cmd.py module.
    assert len(expected_groups) == len(expected_files) > 10, (
        f"{len(expected_groups)} command groups but {len(expected_files)} *_cmd.py modules"
    )

    cli_doc = (ROOT / "docs" / "CLI.md").read_text(encoding="utf-8")
    toc = _section(cli_doc, "## Table of Contents", "## Installation")
    documented_groups = set(re.findall(r"^  - \[([^]]+)\]\(#[^)]+-commands?\)$", toc, re.MULTILINE))
    assert documented_groups == expected_groups, (
        f"docs/CLI.md command TOC drifted; "
        f"missing={sorted(expected_groups - documented_groups)!r}, "
        f"stale={sorted(documented_groups - expected_groups)!r}"
    )

    module_readme = (ROOT / "cli" / "README.md").read_text(encoding="utf-8")
    command_table = _section(module_readme, "### commands/", "### capacity/")
    documented_files = set(
        re.findall(r"^\| `([a-z0-9_]+_cmd\.py)` \|", command_table, re.MULTILINE)
    )
    assert documented_files == expected_files, (
        f"cli/README.md command table drifted; "
        f"missing={sorted(expected_files - documented_files)!r}, "
        f"stale={sorted(documented_files - expected_files)!r}"
    )


def test_workflow_inventories_are_complete_and_partitioned() -> None:
    actual = {path.name for path in (ROOT / ".github" / "workflows").glob("*.yml")}
    satellites = actual - _PRIMARY_WORKFLOWS
    assert actual >= _PRIMARY_WORKFLOWS, (
        f"primary workflows that do not exist: {sorted(_PRIMARY_WORKFLOWS - actual)}"
    )
    assert satellites, "sanity floor: no satellite workflows found"

    inventories = (
        (
            ROOT / ".github" / "CI.md",
            "### Primary (run on every push + PR)",
            "### Satellites",
            "### Naming conventions",
        ),
        (
            ROOT / ".github" / "workflows" / "README.md",
            "## Primary Workflows",
            "## Satellite Workflows",
            "## Naming Conventions",
        ),
        (
            ROOT / "CONTRIBUTING.md",
            "#### Primary workflows (run on every push + PR)",
            "#### Satellite workflows",
            "#### Published coverage reports and badges",
        ),
    )
    for path, primary_heading, satellite_heading, end_heading in inventories:
        text = path.read_text(encoding="utf-8")
        primary = _workflow_rows(_section(text, primary_heading, satellite_heading))
        satellite = _workflow_rows(_section(text, satellite_heading, end_heading))
        assert primary == _PRIMARY_WORKFLOWS, (
            f"{path.relative_to(ROOT)} primary workflow drift: "
            f"missing={sorted(_PRIMARY_WORKFLOWS - primary)!r}, "
            f"extra={sorted(primary - _PRIMARY_WORKFLOWS)!r}"
        )
        assert satellite == satellites, (
            f"{path.relative_to(ROOT)} satellite workflow drift: "
            f"missing={sorted(satellites - satellite)!r}, "
            f"extra={sorted(satellite - satellites)!r}"
        )
        assert not primary & satellite
        assert primary | satellite == actual

    # The prose that says how many workflows each set holds follows the sets,
    # so adding a workflow means updating these sentences, never this test.
    primary = _spelled(len(_PRIMARY_WORKFLOWS))
    satellite = _spelled(len(satellites))
    sentences = {
        "wiki_source/build-and-test.md": (
            f"{primary.capitalize()} primary workflows run on every push",
            f"{satellite.capitalize()} satellite workflows cover",
        ),
        "CONTRIBUTING.md": (
            f"runs {primary} primary workflows in parallel",
            f"{satellite.capitalize()} satellite workflows cover",
        ),
        ".github/workflows/README.md": (
            f"{primary.capitalize()} primary workflows run on every push",
            f"{satellite.capitalize()} satellite workflows sit outside",
        ),
    }
    for relative, expected in sentences.items():
        text = _prose(relative)
        missing = [sentence for sentence in expected if sentence not in text]
        assert not missing, (
            f"{relative} must state the current workflow counts "
            f"({len(_PRIMARY_WORKFLOWS)} primary, {len(satellites)} satellite): {missing}"
        )


def test_image_dependency_groups_match_service_stages_one_to_one() -> None:
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    groups = {
        name for name in config["project"]["optional-dependencies"] if name.startswith("image-")
    }
    services = discover_services(ROOT)
    stage_groups = {f"image-{service}" for service in services}
    assert groups, "sanity floor: no image-* dependency groups found"
    assert groups == stage_groups
    # The shared builder stage installs the group its SERVICE build arg names,
    # which every consumer sets to the target stage, and no fixed group.
    dockerfile = (ROOT / SERVICE_DOCKERFILE).read_text(encoding="utf-8")
    assert dockerfile.count('group = "image-" + os.environ.get("SERVICE", "")') == 1
    assert not re.findall(r'"image-[a-z0-9-]+"', dockerfile)

    contributing = (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
    assert f"The {_spelled(len(groups))} `image-*` groups" in contributing
    assert all(f"[{group}]" in contributing for group in groups)


def _backticked_first_cells(section: str) -> set[str]:
    """Return backticked identifiers from the first cell of Markdown rows."""
    values: set[str] = set()
    for line in section.splitlines():
        if not line.startswith("|"):
            continue
        first_cell = line.split("|", 2)[1].strip()
        match = re.fullmatch(r"`([^`]+)`", first_cell)
        if match:
            values.add(match.group(1))
    return values


def test_service_module_readme_inventory_is_exact() -> None:
    services = ROOT / "gco" / "services"
    actual = {path.name for path in services.glob("*.py")}
    readme = (services / "README.md").read_text(encoding="utf-8")
    documented = _backticked_first_cells(_section(readme, "## Module Inventory", "## API Routes"))
    assert documented == actual, (
        "gco/services/README.md module inventory drifted; "
        f"missing={sorted(actual - documented)!r}, "
        f"stale={sorted(documented - actual)!r}"
    )


#: One entry of README.md's repository tree: the box-drawing indent (four
#: characters per level), the connector, then the name.
_TREE_ENTRY = re.compile(r"^(?P<indent>(?:│   |    )*)(?:├── |└── )(?P<name>[^\s#]+)")


def _readme_tree() -> set[str]:
    """Every path the README's Project Structure tree lists, directories ending in ``/``."""
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    block = _section(readme, "## Project Structure", "## Contributing")
    tree = block.split("```text\n", 1)[1].split("```", 1)[0]
    entries: set[str] = set()
    parents: list[str] = []
    for line in tree.splitlines():
        match = _TREE_ENTRY.match(line)
        if match is None:
            continue
        depth = len(match["indent"]) // 4
        del parents[depth:]
        entries.add("".join(parents) + match["name"])
        if match["name"].endswith("/"):
            parents.append(match["name"])
    return entries


def _tracked_paths() -> tuple[set[str], set[str]]:
    """``(tracked files, directories holding a tracked file)``, directories ending in ``/``."""
    listed = subprocess.run(
        ["git", "ls-files", "-z"], cwd=ROOT, check=True, capture_output=True, text=True
    ).stdout
    files = {path for path in listed.split("\0") if path}
    directories = {
        "/".join(parts[:depth]) + "/"
        for parts in (path.split("/")[:-1] for path in files)
        for depth in range(1, len(parts) + 1)
    }
    return files, directories


def test_readme_repository_tree_lists_every_directory() -> None:
    """The tree names every top-level directory and every directory under gco/ and lambda/.

    Those are the parents whose children the tree enumerates; a new Lambda
    package or top-level directory fails here until it has a line. Every path
    the tree names must also be tracked, so a removed directory cannot linger.
    """
    tree = _readme_tree()
    files, directories = _tracked_paths()
    assert len(tree) > 20, f"sanity floor: parsed only {sorted(tree)} from the README tree"
    expected = {path for path in directories if path.count("/") == 1}
    for parent in ("gco/", "lambda/"):
        expected |= {
            path for path in directories if path.startswith(parent) and path.count("/") == 2
        }
    missing = sorted(expected - tree)
    stale = sorted(
        path for path in tree if path not in (directories if path.endswith("/") else files)
    )
    assert not missing and not stale, (
        f"README.md's Project Structure tree drifted; missing={missing!r}, not tracked={stale!r}"
    )


def test_lambda_readme_inventory_is_exact() -> None:
    lambda_dir = ROOT / "lambda"
    actual = {
        path.name + "/"
        for path in lambda_dir.iterdir()
        if path.is_dir() and not path.name.endswith("-build")
    }
    readme = (lambda_dir / "README.md").read_text(encoding="utf-8")
    documented = _backticked_first_cells(_section(readme, "## Contents", "## Build"))
    assert documented == actual, (
        "lambda/README.md package inventory drifted; "
        f"missing={sorted(actual - documented)!r}, "
        f"stale={sorted(documented - actual)!r}"
    )


def test_scripts_readme_inventory_is_exact() -> None:
    scripts = ROOT / "scripts"
    actual_files = {
        path.name
        for path in scripts.iterdir()
        if path.is_file() and path.suffix in {".py", ".sh"} and path.name != "__init__.py"
    }
    actual_packages = {
        path.name + "/"
        for path in scripts.iterdir()
        if path.is_dir() and (path / "__init__.py").is_file() and not path.name.startswith("__")
    }
    readme = (scripts / "README.md").read_text(encoding="utf-8")
    documented = _backticked_first_cells(_section(readme, "## Contents", "## Usage"))
    actual = actual_files | actual_packages
    assert documented == actual, (
        "scripts/README.md inventory drifted; "
        f"missing={sorted(actual - documented)!r}, "
        f"stale={sorted(documented - actual)!r}"
    )


def test_mcp_copy_paste_release_refs_match_version() -> None:
    """Every exact MCP launch ref follows VERSION; historical prose is exempt."""
    expected = "v" + (ROOT / "VERSION").read_text(encoding="utf-8").strip()
    readme = (ROOT / "gco_mcp" / "README.md").read_text(encoding="utf-8")
    exact_refs = re.findall(r"@v\d+\.\d+\.\d+", readme)
    variable_refs = re.findall(r"(?m)^GCO_REF=(v\d+\.\d+\.\d+)\b", readme)

    assert len(exact_refs) >= 10, "MCP setup examples no longer expose the expected exact refs"
    assert variable_refs, "MCP setup no longer defines GCO_REF"
    assert set(exact_refs) == {f"@{expected}"}
    assert set(variable_refs) == {expected}


def test_readme_mcp_install_table_matches_generator_and_version() -> None:
    """The README's one-click MCP install table is exactly what
    ``scripts/bump_version.py`` renders for the current ``VERSION``.

    The deep links embed the release ref URL-encoded (Kiro, VS Code) and
    base64-encoded (Grok Build), so the plain ``@vX.Y.Z`` scan above cannot see
    them; comparing against the generator catches both version drift and
    hand edits inside the generated block.
    """
    import sys

    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import bump_version
    finally:
        sys.path.pop(0)

    version = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    expected_block = bump_version.render_mcp_install_table(version)
    assert expected_block in readme, (
        "README.md one-click MCP install table drifted from "
        "scripts/bump_version.py — rerun "
        "`python -c \"import sys; sys.path.insert(0, 'scripts'); "
        'import bump_version as b; b.update_root_readme_install_table(b.get_version())"`.'
    )


def test_stack_module_readme_inventory_is_exact() -> None:
    stacks = ROOT / "gco" / "stacks"
    actual = {path.name for path in stacks.glob("*.py")} | {
        f"{package.parent.name}/" for package in stacks.glob("*/__init__.py")
    }
    readme = (stacks / "README.md").read_text(encoding="utf-8")
    documented = _backticked_first_cells(_section(readme, "## Files", "## Deployment"))
    assert documented == actual, (
        "gco/stacks/README.md module inventory drifted; "
        f"missing={sorted(actual - documented)!r}, "
        f"stale={sorted(documented - actual)!r}"
    )


def test_regional_stack_parts_readme_inventory_is_exact() -> None:
    regional = ROOT / "gco" / "stacks" / "regional"
    actual = {path.name for path in regional.glob("*.py")}
    readme = (regional / "README.md").read_text(encoding="utf-8")
    documented = _backticked_first_cells(
        _section(readme, "## Files", "## How the Parts Fit Together")
    )
    assert documented == actual, (
        "gco/stacks/regional/README.md module inventory drifted; "
        f"missing={sorted(actual - documented)!r}, "
        f"stale={sorted(documented - actual)!r}"
    )


def test_model_module_readme_inventory_is_exact() -> None:
    models = ROOT / "gco" / "models"
    actual = {path.name for path in models.glob("*.py")}
    readme = (models / "README.md").read_text(encoding="utf-8")
    documented = _backticked_first_cells(_section(readme, "## Files", "## Usage"))
    assert documented == actual, (
        "gco/models/README.md module inventory drifted; "
        f"missing={sorted(actual - documented)!r}, "
        f"stale={sorted(documented - actual)!r}"
    )


def test_config_package_readme_inventory_is_exact() -> None:
    config = ROOT / "gco" / "config"
    actual = {
        path.name for path in config.iterdir() if path.is_file() and path.suffix in {".py", ".json"}
    }
    readme = (config / "README.md").read_text(encoding="utf-8")
    documented = _backticked_first_cells(_section(readme, "## Source Files", None))
    assert documented == actual, (
        "gco/config/README.md source inventory drifted; "
        f"missing={sorted(actual - documented)!r}, "
        f"stale={sorted(documented - actual)!r}"
    )


def test_the_platform_cost_is_stated_once_in_the_readme() -> None:
    """The wiki, the Learning Path and the customization guide each restated what
    one Region of the platform costs, and the copies drifted: about $560 a
    month and $250 to $300 a month against the README's $565. The README's
    Sample Cost Table is the one place the figure is kept. Its summary and its
    notes must agree with the table's subtotal, and no other tracked Markdown
    file may repeat the monthly or the hourly figure: it links to the table."""
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    section = _section(readme, "## Sample Cost Table", "## Supported AWS Regions")
    subtotal = re.search(
        r"^\| \*\*Subtotal \(platform, no GPU workloads\)\*\* \| \| "
        r"\*\*~\$(?P<monthly>\d[\d,]*)/month\*\* \|$",
        section,
        re.MULTILINE,
    )
    assert subtotal, "the Sample Cost Table lost its platform subtotal row"
    monthly = subtotal["monthly"]
    summary = re.search(
        r"costs roughly \*\*\$(?P<monthly>\d[\d,]*) a month\*\* "
        r"\(about \$(?P<hourly>\d+\.\d\d) an hour\)",
        section,
    )
    assert summary, "the Sample Cost Table lost its summary sentence"
    hourly = summary["hourly"]
    assert summary["monthly"] == monthly, "the summary and the subtotal row disagree"
    assert f"The platform subtotal (~${monthly}/month)" in section, (
        "the table's notes and its subtotal row disagree"
    )
    # 730 hours: the month the table's own notes price a GPU instance over.
    assert abs(int(monthly.replace(",", "")) / 730 - float(hourly)) < 0.01, (
        f"${monthly} a month is not ${hourly} an hour"
    )

    restated = re.compile(
        rf"\${re.escape(monthly)}(?![\d,.]*\d)"
        rf"|\${re.escape(hourly)}\d*\s*(?:an hour|per hour|/hour|/hr)"
    )
    files, _directories = _tracked_paths()
    documents = sorted(path for path in files if path.endswith(".md") and path != "README.md")
    assert len(documents) > 100, f"sanity floor: only {len(documents)} Markdown files"
    repeats = [
        f"{path}:{number}: {line.strip()[:120]}"
        for path in documents
        if (ROOT / path).is_file()
        for number, line in enumerate((ROOT / path).read_text(encoding="utf-8").splitlines(), 1)
        if restated.search(line)
    ]
    assert not repeats, (
        "the platform's cost is restated outside README.md; link to its Sample Cost Table "
        "(README.md#sample-cost-table) instead of repeating the figure:\n  " + "\n  ".join(repeats)
    )
