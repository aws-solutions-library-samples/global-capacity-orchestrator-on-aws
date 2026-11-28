"""The C901 complexity ratchet: the set of over-limit functions only shrinks.

ruff's C901 rule fails any function whose McCabe complexity exceeds
``[tool.ruff.lint.mccabe] max-complexity``. The 27 functions already above the
limit when the rule arrived are grandfathered here, by file and name. Most
carry ``# noqa: C901 - predates the complexity limit`` on their ``def`` line;
the ones in a deployed artifact (a Lambda bundle or a service image, where a
comment would change the shipped bytes) or in the diagram tooling are exempted
per file in ``[tool.ruff.lint.per-file-ignores]`` instead.

A per-file exemption would also wave through any new function in that file,
and a fresh ``# noqa: C901`` would wave through any new function anywhere, so
this module runs ruff with every suppression disabled and requires the
over-limit set to equal the grandfathered one. A new over-limit function fails
until it is split; a grandfathered function brought under the limit fails
until it leaves the list (and its noqa, which RUF100 then reports as unused).
"""

from __future__ import annotations

import json
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent

#: The limit may come down; it may not go up.
CEILING = 25

#: Every function above the limit, as (repository-relative path, name).
GRANDFATHERED: frozenset[tuple[str, str]] = frozenset(
    {
        (".github/scripts/autopilot_ci_contract.py", "verify_opencode_config"),
        ("cli/capacity/advisor.py", "_build_prompt"),
        ("cli/capacity/multi_region.py", "_weighted_recommend"),
        ("cli/commands/autopilot_cmd.py", "autopilot"),
        ("cli/commands/inference_cmd.py", "inference_deploy"),
        ("cli/commands/inference_cmd.py", "inference_invoke"),
        ("cli/commands/release_cmd.py", "release_validate"),
        ("cli/commands/upgrade_cmd.py", "upgrade"),
        ("cli/inference.py", "deploy"),
        ("cli/pcs_preflight.py", "_managed_mode_checks"),
        ("cli/stacks.py", "_destroy"),
        ("cli/stacks.py", "_execute_prepared_change_set"),
        ("cli/stacks.py", "deploy"),
        ("cli/stacks.py", "deploy_orchestrated"),
        ("cli/stacks.py", "destroy_orchestrated"),
        ("diagrams/api_specs/generate.py", "topology_model"),
        ("diagrams/generate.py", "_code_artifact_contract"),
        ("gco/services/inference_monitor.py", "_build_inference_deployment_object"),
        ("gco_mcp/resources/ci.py", "ci_index"),
        ("gco_mcp/tools/_long_task.py", "_run_long_task"),
        ("lambda/helm-installer/handler.py", "_validate_resource_readiness"),
        ("lambda/helm-installer/handler.py", "lambda_handler"),
        ("lambda/kubectl-applier-simple/handler.py", "_resource_readiness_failure"),
        ("lambda/kubectl-applier-simple/handler.py", "apply_manifests"),
        ("lambda/kubectl-applier-simple/handler.py", "plan_manifests"),
        ("scripts/live_release_validation/checks/alb_tls.py", "_alb_https_target_evidence"),
        ("scripts/live_release_validation/ownership/log_groups.py", "_checkpoint_owned_log_groups"),
    }
)

#: Files exempted from C901 as a whole, and why a per-line noqa will not do.
PER_FILE_EXEMPTIONS: dict[str, str] = {
    "lambda/kubectl-applier-simple/handler.py": "ships in the Lambda bundle",
    "lambda/helm-installer/handler.py": "ships in the Lambda image",
    "gco/services/inference_monitor.py": "ships in every service image",
    "diagrams/generate.py": "owned by the diagram tooling",
    "diagrams/api_specs/generate.py": "owned by the diagram tooling",
}

INLINE_NOQA = "# noqa: C901 - predates the complexity limit"


def _ruff_config() -> dict[str, Any]:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    ruff: dict[str, Any] = pyproject["tool"]["ruff"]
    return ruff


def _over_limit(*extra: str) -> set[tuple[str, str]]:
    """Run ruff's C901 over the repository; ``extra`` disables suppressions."""
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "ruff",
            "check",
            ".",
            "--select",
            "C901",
            "--output-format",
            "json",
            "--exit-zero",
            *extra,
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    found: set[tuple[str, str]] = set()
    for finding in json.loads(result.stdout):
        name = finding["message"].split("`")[1]
        path = Path(finding["filename"]).resolve().relative_to(ROOT).as_posix()
        found.add((path, name))
    return found


def test_the_limit_is_on_and_never_rises() -> None:
    lint = _ruff_config()["lint"]
    assert "C901" in lint["select"]
    assert lint["mccabe"]["max-complexity"] <= CEILING


def test_only_the_grandfathered_functions_exceed_the_limit() -> None:
    """With every noqa and per-file ignore disabled, ruff finds exactly the list."""
    found = _over_limit("--ignore-noqa", "--config", "lint.per-file-ignores = {}")
    new = sorted(found - GRANDFATHERED)
    assert not new, (
        "these functions are above the McCabe limit; split them rather than "
        f"adding a noqa or a per-file exemption: {new}"
    )
    fixed = sorted(GRANDFATHERED - found)
    assert not fixed, (
        "these grandfathered functions are under the limit now; drop them from "
        f"GRANDFATHERED and remove their noqa: {fixed}"
    )


def test_the_configured_suppressions_cover_every_grandfathered_function() -> None:
    """The lint job itself must pass: every listed function is suppressed somewhere."""
    assert _over_limit() == set()


def test_per_file_exemptions_are_exactly_the_documented_files() -> None:
    ignores = _ruff_config()["lint"]["per-file-ignores"]
    exempt = {pattern for pattern, codes in ignores.items() if "C901" in codes}
    assert exempt == set(PER_FILE_EXEMPTIONS)
    assert exempt <= {path for path, _ in GRANDFATHERED}


def test_every_other_grandfathered_function_carries_the_inline_noqa() -> None:
    """Outside the exempt files, the suppression sits on the ``def`` line, with its reason."""
    for path, name in sorted(GRANDFATHERED):
        if path in PER_FILE_EXEMPTIONS:
            continue
        text = (ROOT / path).read_text(encoding="utf-8")
        assert any(
            line.lstrip().startswith((f"def {name}(", f"async def {name}("))
            and line.rstrip().endswith(INLINE_NOQA)
            for line in text.splitlines()
        ), f"{path}: `def {name}(` should end with `{INLINE_NOQA}`"
