"""Structural security invariants for the GitHub Actions surface, written after
a red-team pass found it clean so the next workflow edit cannot quietly
reintroduce a known Actions vulnerability class. Parses every workflow (and
composite action) rather than grepping: no attacker-controlled expression
(`github.event.*`, `github.head_ref`, `inputs.*`) may be interpolated into a
`run:` script — the script-injection sink — while whole-line comments are
exempt so a workflow can still *document* the footgun it avoids; no
`pull_request_target`, which hands fork code a writable token and secrets;
every workflow declares explicit `permissions` (or every one of its jobs does)
and never `write-all`, so a change to the org-wide default can't silently widen
a job; `persist-credentials: true` appears only in the two release stages that
actually push a ref; every `runs-on` resolves — through `matrix.include` when
expression-driven — to a known GitHub-hosted label, since a self-hosted runner
would execute untrusted PR code on a persistent host; and `pages.yml`'s
privileged `workflow_run` trigger keeps all four of its guards (success, `push`
event, same repository, default branch). Four further invariants enforce
supply-chain pinning across both workflows and composite actions. A tag is a
mutable pointer its publisher can move onto secret-reading code with no diff
here, so every third-party `uses:` must name a commit SHA; local
`./.github/actions/*` refs are exempt because they resolve inside the commit
under review. The pinning rules themselves live in
`.github/scripts/verify_action_pins.py` so this PR-time contract and the
`lint:actions:pinning` CI job cannot disagree about what "pinned" means: every
third-party `uses:` names a 40-character commit SHA followed by an exact `#
vX.Y.Z` comment, and every reference to one action agrees on one commit and one
version (keyed per repository, so `github/codeql-action/init` and `…/analyze`
must share a commit). A separate check compares the line parser's ref count
against the structural walk, because the comment can only be read from raw
lines and a ref its regex missed would skip every other check. The last closes
the loop on maintenance: `.github/dependabot.yml` must keep both its `/` entry
(which for this ecosystem scans only `.github/workflows` plus a repository-root
`action.yml`) and a `directories` glob reaching every composite action that
names a third-party action, because a SHA nothing bumps is a pin that rots.
Each invariant was mutation-tested: injecting a PR-title interpolation, a
self-hosted label, a stray `persist-credentials`, a `pull_request_target`
trigger, a reverted tag ref, a stripped version comment, a bare `# v7` and a
two-part `# v7.0` comment, two commits for one action, split `codeql-action`
subpaths, a flow-style `{uses: ...}` step, a deleted composite-action
Dependabot block, a narrowed glob, and a moved `/` entry each fails the
matching test.

A red-team pass over ``.github/workflows`` and ``.github/actions`` found no
exploitable weakness. These tests encode *why* it was clean, so the next
workflow edit cannot quietly reintroduce one of the classic Actions
vulnerability classes. Each test states the attack it forecloses.

The checks are deliberately structural (parse the YAML, walk jobs and steps)
rather than grep-based, so a reformatted workflow cannot slip past them.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW_DIR = ROOT / ".github" / "workflows"
ACTION_DIR = ROOT / ".github" / "actions"

#: Expression contexts an attacker can influence without write access: PR
#: titles/bodies/branch names, issue and comment text, and fork metadata.
#: Interpolating any of these straight into a ``run:`` script is the GitHub
#: Actions script-injection sink — the shell sees attacker text as code.
UNTRUSTED_CONTEXT_RE = re.compile(
    r"\$\{\{[^}]*\b("
    r"github\.event\."
    r"|github\.head_ref"
    r"|github\.triggering_actor"
    r"|inputs\."
    r"|env\.GITHUB_HEAD_REF"
    r")",
)

#: Only these workflows may keep the checkout token in .git/config: both push
#: refs as part of the two-stage release. Every other workflow must run with
#: persist-credentials disabled or unset (checkout's default keeps it, so the
#: point of this list is that the set of credential-bearing jobs stays known
#: and small).
CREDENTIAL_PERSISTING_WORKFLOWS = {"release.yml", "release-publish.yml"}

#: GitHub-hosted runner labels this project uses. A self-hosted label would
#: mean untrusted PR code executing on a persistent machine with whatever
#: credentials and state that host carries.
ALLOWED_RUNNER_LABELS = {
    "ubuntu-26.04",
    "ubuntu-26.04-arm",
    "macos-26",
    "windows-latest",
}

#: The SHA-pinning rules (format, agreement, and the optional upstream check)
#: live in one module so this PR-time contract and the ``lint:actions:pinning``
#: CI job that also calls GitHub cannot drift apart.
_PIN_MODULE = ROOT / ".github" / "scripts" / "verify_action_pins.py"
_pin_spec = importlib.util.spec_from_file_location("verify_action_pins", _PIN_MODULE)
assert _pin_spec is not None and _pin_spec.loader is not None
pins = importlib.util.module_from_spec(_pin_spec)
sys.modules.setdefault("verify_action_pins", pins)
_pin_spec.loader.exec_module(pins)


def _workflow_files() -> list[Path]:
    files = sorted(WORKFLOW_DIR.glob("*.yml"))
    assert files, "no workflow files found; did the path move?"
    return files


def _composite_action_files() -> list[Path]:
    files = sorted(ACTION_DIR.glob("*/action.yml"))
    assert files, "no composite actions found; did the path move?"
    return files


def _action_reference_files() -> list[Path]:
    """Every file in which this repo may name an action to run."""
    return _workflow_files() + _composite_action_files()


def _load(path: Path) -> dict[str, Any]:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _jobs(document: dict[str, Any]) -> dict[str, Any]:
    jobs = document.get("jobs") or {}
    return {name: spec for name, spec in jobs.items() if isinstance(spec, dict)}


def _steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    return [step for step in (job.get("steps") or []) if isinstance(step, dict)]


def _ref_id(path: Path) -> str:
    """Stable pytest id: every composite action file is named ``action.yml``."""
    return path.name if path.parent == WORKFLOW_DIR else f"{path.parent.name}/{path.name}"


def _labelled_steps(document: dict[str, Any]) -> Iterator[tuple[str, dict[str, Any]]]:
    """Yield ``(label, step)`` for a workflow *or* a composite action.

    Workflow steps hang off ``jobs.<id>.steps``; composite action steps off
    ``runs.steps``. Walking both from one helper means a new action gets the
    same scrutiny as a new workflow job without a second traversal to keep in
    sync.
    """
    for job_name, job in _jobs(document).items():
        for index, step in enumerate(_steps(job)):
            yield f"{job_name} / {step.get('name') or f'step[{index}]'}", step
    for index, step in enumerate((document.get("runs") or {}).get("steps") or []):
        if isinstance(step, dict):
            yield f"runs / {step.get('name') or f'step[{index}]'}", step


def _strip_comments(script: str) -> str:
    """Drop whole-line shell comments.

    Workflows legitimately *document* the unsafe pattern in a comment (for
    example release.yml explaining why the bump input rides in ``env:``
    instead of being interpolated). Comments cannot execute, so scanning them
    would force prose to avoid naming the very footgun it warns about.
    """
    return "\n".join(line for line in script.splitlines() if not line.lstrip().startswith("#"))


@pytest.mark.parametrize("path", _workflow_files(), ids=lambda p: p.name)
def test_no_untrusted_expression_reaches_a_run_script(path: Path) -> None:
    """Attacker-controlled text must never be interpolated into a shell script.

    The safe pattern — used throughout this repo — is to bind the value to an
    ``env:`` entry and reference it as a quoted shell variable, so the runner
    passes it as data instead of splicing it into the script the shell parses.
    """
    offenders: list[str] = []
    for job_name, job in _jobs(_load(path)).items():
        for index, step in enumerate(_steps(job)):
            script = step.get("run")
            if not isinstance(script, str):
                continue
            match = UNTRUSTED_CONTEXT_RE.search(_strip_comments(script))
            if match:
                label = step.get("name") or f"step[{index}]"
                offenders.append(f"{job_name} / {label}: {match.group(0)}")

    assert offenders == [], (
        f"{path.name}: untrusted expression interpolated into a run: script "
        f"(bind it to env: and quote the variable instead): {offenders}"
    )


@pytest.mark.parametrize("path", _workflow_files(), ids=lambda p: p.name)
def test_no_privileged_pull_request_target_trigger(path: Path) -> None:
    """``pull_request_target`` runs fork code with a writable token and secrets.

    This project has no need for it: PR validation runs on ``pull_request``
    (read-only, no secrets), and the one privileged reaction to a completed
    run is ``pages.yml``'s ``workflow_run``, which is separately guarded to
    same-repository default-branch pushes.
    """
    triggers = _load(path).get(True) or _load(path).get("on") or {}
    if isinstance(triggers, str):
        triggers = {triggers: None}
    assert "pull_request_target" not in triggers, (
        f"{path.name}: pull_request_target exposes a writable token to fork code"
    )


@pytest.mark.parametrize("path", _workflow_files(), ids=lambda p: p.name)
def test_every_workflow_declares_explicit_permissions(path: Path) -> None:
    """An absent ``permissions:`` inherits the repository default.

    That default can be changed org-wide (or was historically read/write), so
    a workflow without an explicit block silently gains whatever the
    organization hands out. Declaring it pins least privilege in the file.
    """
    document = _load(path)
    top_level = document.get("permissions")
    if top_level is not None:
        assert top_level != "write-all", f"{path.name}: write-all defeats least privilege"
        return
    # A workflow may instead scope permissions per job, but then EVERY job
    # must declare its own.
    jobs = _jobs(document)
    missing = [name for name, job in jobs.items() if job.get("permissions") is None]
    assert not missing, (
        f"{path.name}: no top-level permissions: and these jobs declare none: {missing}"
    )


@pytest.mark.parametrize("path", _workflow_files(), ids=lambda p: p.name)
def test_checkout_credentials_persist_only_in_release_workflows(path: Path) -> None:
    """A persisted token is reusable by every later step in the job.

    Only the release stages need it (they push a branch and a tag). Anywhere
    else it widens the blast radius of a compromised build step for no
    benefit, so the credential-bearing set stays explicit and small.
    """
    for job_name, job in _jobs(_load(path)).items():
        for step in _steps(job):
            uses = step.get("uses") or ""
            if not uses.startswith("actions/checkout"):
                continue
            persists = (step.get("with") or {}).get("persist-credentials")
            if persists in (True, "true"):
                assert path.name in CREDENTIAL_PERSISTING_WORKFLOWS, (
                    f"{path.name} / {job_name}: unexpected persist-credentials: true "
                    "(set it to false unless this job pushes a ref)"
                )


@pytest.mark.parametrize("path", _workflow_files(), ids=lambda p: p.name)
def test_all_jobs_run_on_github_hosted_runners(path: Path) -> None:
    """A self-hosted runner executes untrusted PR code on a persistent host.

    Matrix-driven labels are resolved against the job's own matrix so an
    expression cannot hide a self-hosted label behind indirection.
    """
    for job_name, job in _jobs(_load(path)).items():
        runner = job.get("runs-on")
        if runner is None:
            continue
        labels: list[Any] = []
        if isinstance(runner, str) and runner.strip().startswith("${{"):
            # Resolve every value the matrix can supply for this key.
            include = ((job.get("strategy") or {}).get("matrix") or {}).get("include") or []
            key = runner.strip().removeprefix("${{").removesuffix("}}").strip()
            key = key.split(".")[-1]
            labels = [entry.get(key) for entry in include if isinstance(entry, dict)]
            assert labels, f"{path.name} / {job_name}: cannot resolve runs-on {runner}"
        elif isinstance(runner, list):
            labels = runner
        else:
            labels = [runner]

        for label in labels:
            assert label in ALLOWED_RUNNER_LABELS, (
                f"{path.name} / {job_name}: runner {label!r} is not a known "
                f"GitHub-hosted label {sorted(ALLOWED_RUNNER_LABELS)}"
            )


def test_composite_actions_do_not_interpolate_untrusted_input_into_scripts() -> None:
    """Composite actions are the same injection sink as workflow steps.

    An action that splices ``${{ inputs.x }}`` into ``run:`` inherits its
    caller's trust level; every action here binds inputs through ``env:``
    instead, so a caller passing attacker text cannot execute it.
    """
    offenders: list[str] = []
    for path in sorted(ACTION_DIR.glob("*/action.yml")):
        document = _load(path)
        for index, step in enumerate((document.get("runs") or {}).get("steps") or []):
            if not isinstance(step, dict):
                continue
            script = step.get("run")
            if not isinstance(script, str):
                continue
            match = UNTRUSTED_CONTEXT_RE.search(_strip_comments(script))
            if match:
                label = step.get("name") or f"step[{index}]"
                offenders.append(f"{path.parent.name} / {label}: {match.group(0)}")

    assert offenders == [], (
        f"composite action interpolates an input into a run: script "
        f"(bind it to env: instead): {offenders}"
    )


def test_pages_workflow_run_trigger_stays_fenced_to_trusted_code() -> None:
    """``workflow_run`` is privileged: it gets a writable token and secrets.

    pages.yml reacts to Unit Tests completing and then checks out the measured
    commit, so without these guards a fork PR's head could be built and
    published with the default branch's privileges. The guard set must keep
    asserting success, a push event, the same repository, and the default
    branch.
    """
    document = _load(WORKFLOW_DIR / "pages.yml")
    triggers = document.get(True) or document.get("on") or {}
    assert "workflow_run" in triggers

    condition = " ".join(str(job.get("if", "")) for job in _jobs(document).values())
    for required in (
        "workflow_run.conclusion == 'success'",
        "workflow_run.event == 'push'",
        "head_repository.full_name == github.repository",
        "head_branch == github.event.repository.default_branch",
    ):
        assert required in condition, f"pages.yml lost its workflow_run guard: {required}"


def test_pages_build_cannot_publish_and_the_publishing_job_runs_no_code() -> None:
    """Only a job that runs no repository or third-party code may publish Pages.

    The site build installs the docs toolchain and the npm tooling and runs
    repository scripts. While it shared a job with actions/deploy-pages, any
    of that code (a compromised transitive package included) could request
    the Pages OIDC token, or read the checkout token, and publish arbitrary
    content. The build is read-only with no persisted token; the one job
    holding ``pages: write`` and ``id-token: write`` checks nothing out and
    runs only the TMPDIR export and deploy-pages.
    """
    jobs = _jobs(_load(WORKFLOW_DIR / "pages.yml"))
    publishing = {
        name
        for name, job in jobs.items()
        if {"pages", "id-token"} & set(job.get("permissions") or {})
    }
    assert publishing == {"deploy"}
    deploy = jobs["deploy"]
    assert deploy["permissions"] == {"pages": "write", "id-token": "write"}
    assert deploy["needs"] == "build", "the deploy must inherit the build's workflow_run guard"
    assert [step.get("uses", "").split("@")[0] for step in _steps(deploy) if "uses" in step] == [
        "actions/deploy-pages"
    ]
    assert [step["run"] for step in _steps(deploy) if "run" in step] == [
        'echo "TMPDIR=${RUNNER_TEMP}" >> "${GITHUB_ENV}"'
    ]
    for name, job in jobs.items():
        if name == "deploy":
            continue
        assert set((job.get("permissions") or {}).values()) == {"read"}, name
        for step in _steps(job):
            if str(step.get("uses", "")).startswith("actions/checkout"):
                assert (step.get("with") or {}).get("persist-credentials") is False, name


@pytest.mark.parametrize("path", _action_reference_files(), ids=_ref_id)
def test_every_third_party_action_is_pinned_with_an_exact_version_comment(path: Path) -> None:
    """A tag is a mutable pointer; whoever owns the action can move it.

    ``uses: owner/action@v7`` — or even ``@v7.0.1`` — resolves at run time to
    whatever the tag points at *then*. The action's publisher (or anyone who
    steals their account) can retarget it onto code that reads this repo's
    secrets and the ``GITHUB_TOKEN`` of whichever job runs it, retroactively,
    with no diff here. A 40-character commit SHA is the only ref that cannot
    be repointed, which is why supply-chain guidance for Actions is to pin to
    one. Local ``./.github/actions/*`` refs are exempt: they resolve inside the
    checked-out commit, so they are already as pinned as the workflow itself.

    The trailing ``# vX.Y.Z`` is part of the contract, not decoration:
    Dependabot rewrites it alongside the SHA, and it is the only thing that
    lets a reviewer say which release a hash is *supposed* to be. It must be an
    exact three-part version — a bare ``# v7`` is unfalsifiable, so nothing
    downstream (including the upstream check below) could catch a wrong pin.

    Rules live in ``.github/scripts/verify_action_pins.py`` so this contract and
    the ``lint:actions:pinning`` job cannot disagree about what "pinned" means.
    """
    problems = pins.format_problems(pins.collect_pins(path))
    assert problems == [], (
        f"{_ref_id(path)}: resolve a tag with "
        f"`gh api repos/<owner>/<repo>/commits/<tag> --jq .sha` and keep it as a "
        f"trailing `# vX.Y.Z` comment: {problems}"
    )


@pytest.mark.parametrize("path", _action_reference_files(), ids=_ref_id)
def test_pinned_refs_are_all_visible_to_the_line_parser(path: Path) -> None:
    """The version comment can only be checked by reading raw lines.

    Comments do not survive YAML parsing, so ``verify_action_pins`` is
    line-based — which means a ref written in a shape its regex misses would
    skip every check above. Comparing its count against a structural walk of
    the same file closes that hole: a flow-style ``- {uses: 'owner/a@sha'}``
    step is invisible to the line parser and must therefore fail here.
    """
    seen = len(pins.collect_pins(path))
    structural = sum(
        1 for _, step in _labelled_steps(_load(path)) if isinstance(step.get("uses"), str)
    )
    assert seen == structural, (
        f"{_ref_id(path)}: found {seen} ref(s) by line but {structural} by structure; "
        "a ref is formatted so the pinning checks cannot see it"
    )


def test_every_action_reference_agrees_on_one_commit_and_one_version() -> None:
    """One action must mean one commit and one version, repo-wide.

    Two SHAs for the same action would run two different builds of it in the
    same pipeline — the drift this repo already forbids for tool version pins.
    Two *versions* for one commit means at least one comment is lying, which
    makes every version comment untrustworthy. Subpath actions
    (``github/codeql-action/init`` and ``…/analyze``) are keyed per repository
    because they are one repo at one commit.
    """
    problems = pins.consistency_problems(pins.collect_all_pins())
    assert problems == [], f"action pins disagree with each other: {problems}"


def test_dependabot_covers_composite_actions_that_pin_third_party_actions() -> None:
    """SHA pins only stay safe if something keeps bumping them.

    For the ``github-actions`` ecosystem a ``directory`` of ``/`` scans
    ``.github/workflows`` plus an ``action.yml`` at the *repository root* — it
    does not walk ``.github/actions/*/action.yml``. Unless those directories are
    listed too, the composite pins freeze at whatever SHA they were introduced
    with, quietly accumulating the very CVEs pinning was supposed to let us
    adopt on our own schedule. A glob only works under the plural
    ``directories`` key.
    """
    config = yaml.safe_load((ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8"))
    entries = [
        entry
        for entry in (config.get("updates") or [])
        if isinstance(entry, dict) and entry.get("package-ecosystem") == "github-actions"
    ]
    assert entries, "dependabot.yml no longer tracks the github-actions ecosystem"

    locations = {
        location
        for entry in entries
        for location in (
            [entry["directory"]] if entry.get("directory") else entry.get("directories") or []
        )
    }
    assert "/" in locations, "dependabot lost the '/' entry that scans .github/workflows"

    needs_coverage = {
        path.parent.name
        for path in _composite_action_files()
        for _, step in _labelled_steps(_load(path))
        if isinstance(step.get("uses"), str) and not step["uses"].startswith("./")
    }
    uncovered = sorted(
        name
        for name in needs_coverage
        if not any(
            location == f"/.github/actions/{name}"
            or (location.endswith("*") and f"/.github/actions/{name}".startswith(location[:-1]))
            for location in locations
        )
    )
    assert uncovered == [], (
        "these composite actions pin a third-party action that Dependabot never "
        f"sees; add their directory to .github/dependabot.yml: {uncovered}"
    )
