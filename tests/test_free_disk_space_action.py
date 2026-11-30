"""The free-disk-space composite action cleans up only when a job needs the space.

``.github/actions/free-disk-space`` used to delete the runner's unused
toolchains and prune its Docker images on every call. On Ubuntu 26.04 runners,
which start with about 86 GiB free, that cost 0.2 to 5.2 minutes per job for
space nothing used. Each caller now passes ``required-gb`` and the action
compares it with the least free space across ``/``, the workspace and
``RUNNER_TEMP``.

These tests run the action's own ``run:`` script under bash, the way a
composite step runs it, with ``df``, ``sudo`` and ``docker`` stubbed on
``PATH``: enough space skips the cleanup, too little runs it, a runner still
short afterwards gets a warning, and a malformed ``required-gb`` fails the step.
They also hold every workflow call site to a whole-number ``required-gb``.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
ACTION = ROOT / ".github" / "actions" / "free-disk-space" / "action.yml"
WORKFLOWS = ROOT / ".github" / "workflows"
USES = "./.github/actions/free-disk-space"
GIB_IN_KIB = 1024 * 1024

#: ``df`` stub: ``--output=avail -k`` prints one value per path from
#: $DF_STATE (one KiB figure per line); anything else prints a plain table.
DF_STUB = """#!/usr/bin/env bash
if [[ " $* " == *" --output=avail "* ]]; then
  echo "Avail"
  cat "$DF_STATE"
else
  echo "Filesystem Size Used Avail Use% Mounted on"
  echo "/dev/root 145G 59G 86G 41% /"
fi
"""

#: ``sudo`` stub: records the command, and the first call frees the space.
SUDO_STUB = """#!/usr/bin/env bash
echo "sudo $*" >> "$CALLS"
cp "$DF_AFTER" "$DF_STATE"
"""

DOCKER_STUB = """#!/usr/bin/env bash
echo "docker $*" >> "$CALLS"
"""


def _script() -> str:
    action = yaml.safe_load(ACTION.read_text(encoding="utf-8"))
    (step,) = action["runs"]["steps"]
    assert step["shell"] == "bash"
    assert step["env"] == {"REQUIRED_GB": "${{ inputs.required-gb }}"}
    return str(step["run"])


def _write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)
    return path


def _run(
    tmp_path: Path, required: str, before_gib: list[float], after_gib: list[float]
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Run the action script with ``before_gib`` free per path, ``after_gib`` after cleanup."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write(bin_dir / "df", DF_STUB)
    _write(bin_dir / "sudo", SUDO_STUB)
    _write(bin_dir / "docker", DOCKER_STUB)
    state = tmp_path / "df-state"
    state.write_text("".join(f"{int(g * GIB_IN_KIB)}\n" for g in before_gib), encoding="utf-8")
    after = tmp_path / "df-after"
    after.write_text("".join(f"{int(g * GIB_IN_KIB)}\n" for g in after_gib), encoding="utf-8")
    calls = tmp_path / "calls"
    calls.touch()
    script = tmp_path / "step.sh"
    script.write_text(_script(), encoding="utf-8")
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "REQUIRED_GB": required,
        "GITHUB_WORKSPACE": str(tmp_path),
        "RUNNER_TEMP": str(tmp_path),
        "DF_STATE": str(state),
        "DF_AFTER": str(after),
        "CALLS": str(calls),
    }
    # How GitHub runs a composite step's `shell: bash`.
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", str(script)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return result, calls.read_text(encoding="utf-8").splitlines()


def test_enough_free_space_skips_the_cleanup(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, "25", [86.4, 86.4, 86.4], [116.0, 116.0, 116.0])
    assert result.returncode == 0, result.stderr
    assert "86 GiB free; this job needs 25 GiB, so the cleanup is skipped." in result.stdout
    assert calls == []


def test_exactly_the_required_space_is_enough(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, "25", [25.0, 25.0, 25.0], [55.0, 55.0, 55.0])
    assert result.returncode == 0, result.stderr
    assert calls == []


def test_too_little_space_runs_the_cleanup(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, "25", [14.2, 14.2, 14.2], [44.0, 44.0, 44.0])
    assert result.returncode == 0, result.stderr
    assert "14 GiB free; this job needs 25 GiB, so unused toolchains are removed." in result.stdout
    assert "sudo rm -rf /usr/share/dotnet" in calls
    assert "docker image prune --all --force" in calls
    assert "Disk usage after cleanup:" in result.stdout
    assert "::warning::" not in result.stdout


def test_the_fullest_disk_decides(tmp_path: Path) -> None:
    """A roomy / does not hide a small disk under the workspace or RUNNER_TEMP."""
    result, calls = _run(tmp_path, "25", [86.0, 86.0, 9.0], [86.0, 86.0, 40.0])
    assert result.returncode == 0, result.stderr
    assert "9 GiB free" in result.stdout
    assert calls, "the cleanup should have run"


def test_a_runner_still_short_after_the_cleanup_gets_a_warning(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, "45", [14.0, 14.0, 14.0], [30.0, 30.0, 30.0])
    assert result.returncode == 0, result.stderr
    assert calls
    assert (
        "::warning::free-disk-space: 30 GiB free after the cleanup; this job needs 45 GiB."
        in result.stdout
    )


@pytest.mark.parametrize("required", ["", "abc", "2.5", "-1", "25 "])
def test_a_malformed_requirement_fails_the_step(tmp_path: Path, required: str) -> None:
    result, calls = _run(tmp_path, required, [86.0, 86.0, 86.0], [86.0, 86.0, 86.0])
    assert result.returncode == 1
    assert "::error::free-disk-space: required-gb must be a whole number of GiB" in result.stdout
    assert calls == []


def _call_sites() -> list[tuple[str, str, dict[str, Any]]]:
    sites: list[tuple[str, str, dict[str, Any]]] = []
    for path in sorted(WORKFLOWS.glob("*.yml")):
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        for job_id, job in (document.get("jobs") or {}).items():
            for step in job.get("steps") or []:
                if step.get("uses") == USES:
                    sites.append((path.name, job_id, step))
    return sites


def test_every_call_site_states_the_space_its_job_needs() -> None:
    sites = _call_sites()
    assert len(sites) >= 5, sites
    for workflow, job_id, step in sites:
        required = str((step.get("with") or {}).get("required-gb", ""))
        assert required.isdigit() and int(required) > 0, (
            f"{workflow} / {job_id}: pass `required-gb` (whole GiB the job needs)"
        )


def test_the_input_is_declared_required() -> None:
    action = yaml.safe_load(ACTION.read_text(encoding="utf-8"))
    assert action["inputs"]["required-gb"]["required"] is True
