"""Tests for ``.github/scripts/classify_changes.py``, the CI path filter.

Every gated workflow's ``changes`` job runs the script once per pull request,
and its verdicts decide which heavy jobs run (``code``), whether the
dependency-path jobs run (``deps``), and whether the Trivy scans fail on
findings (``images``). A verdict that is wrongly ``false`` skips a job that
should have caught something, so most of this module pins the conservative
direction: anything that is not plainly documentation counts as code, an empty
diff and every non-pull-request event run everything, a rename counts as a
deletion plus an addition, and every file a Dockerfile copies counts as an
image input. The last tests hold the classifier to the repository itself: each
image build discovered by ``gco.service_images``, each ``COPY`` source and
each ``.dockerignore`` entry must be an image input, and no path-filtered job
may run one of the checks known to read documentation.
"""

from __future__ import annotations

import importlib.util
import re
import shlex
import subprocess
import sys
from pathlib import Path, PurePosixPath
from types import ModuleType
from typing import Any

import pytest
import yaml

from gco.service_images import discover_image_builds

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = PROJECT_ROOT / ".github" / "scripts" / "classify_changes.py"
WORKFLOWS = PROJECT_ROOT / ".github" / "workflows"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("classify_changes", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


classifier = _load()


# ─── the predicates ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "path",
    [
        "README.md",
        "docs/CLI.md",
        "docs/adr/0006-runai-read-only-capacity-source.md",
        "wiki_source/index.md",
        ".github/CI.md",
        "gco_mcp/README.md",
        "tests/README.md",
        "images/gco-logo.svg",
        "images/grafana-cost.png",
    ],
)
def test_documentation(path: str) -> None:
    assert classifier.is_documentation(path)


@pytest.mark.parametrize(
    "path",
    [
        # A Lambda directory's README ships in its bundle.
        "lambda/kubectl-applier-simple/manifests/README.md",
        "lambda/helm-installer/README.md",
        # Code and data under docs/ are not prose.
        "docs/client-examples/aws_cli_examples.sh",
        "docs/openapi/cluster-gateway.json",
        "LICENSE",
        "gco/services/health_api.py",
        ".github/workflows/unit-tests.yml",
        "demo/assets/deploy.gif",
    ],
)
def test_not_documentation(path: str) -> None:
    assert not classifier.is_documentation(path)


@pytest.mark.parametrize(
    "path",
    [
        "Dockerfile.cli",
        "Dockerfile.dashboard",
        "service_images/Dockerfile.health-monitor",
        "service_images/build_scratch_rootfs.py",
        "lambda/helm-installer/Dockerfile",
        "lambda/helm-installer/charts.yaml",
        "lambda/tls-certificate-manager/handler.py",
        "gco_mcp/server.py",
        ".dockerignore",
        "Dockerfile.cli.dockerignore",
        "requirements-lock.txt",
        "lambda/cross-region-aggregator/requirements.txt",
        "requirements-dev.txt",
        "pyproject.toml",
        "package-lock.json",
        "lambda/inference-streaming-proxy/package.json",
        "Gemfile.lock",
        "gco/services/health_api.py",
        "cli/dashboard/app.py",
        ".github/config/.trivyignore",
        ".github/workflows/security.yml",
        ".github/actions/install-trivy/action.yml",
        ".github/actions/build-image-with-retry/action.yml",
        ".github/actions/setup-buildx-with-retry/action.yml",
    ],
)
def test_image_inputs(path: str) -> None:
    assert classifier.is_image_input(path)


@pytest.mark.parametrize(
    "path",
    [
        "docs/CLI.md",
        "tests/test_cli.py",
        "scripts/split_tests.py",
        "lambda/cross-region-aggregator/handler.py",
        ".github/workflows/unit-tests.yml",
        ".github/workflows/cve-scan.yml",
        "app.py",
        "cdk.json",
    ],
)
def test_not_image_inputs(path: str) -> None:
    assert not classifier.is_image_input(path)


def test_dependency_inputs_are_exactly_the_three_paths() -> None:
    assert {
        path
        for path in (
            "pyproject.toml",
            "requirements-lock.txt",
            ".github/workflows/unit-tests.yml",
            "package.json",
            ".github/workflows/lint.yml",
        )
        if classifier.is_dependency_input(path)
    } == {"pyproject.toml", "requirements-lock.txt", ".github/workflows/unit-tests.yml"}


# ─── classify ─────────────────────────────────────────────────────────────────


def test_a_documentation_only_change_skips_code_and_nothing_else_runs() -> None:
    assert classifier.classify(["docs/CLI.md", "README.md", "images/a.png"]) == {
        "code": False,
        "deps": False,
        "images": False,
    }


def test_one_non_documentation_path_makes_it_a_code_change() -> None:
    verdicts = classifier.classify(["docs/CLI.md", "tests/test_cli.py"])
    assert verdicts == {"code": True, "deps": False, "images": False}


def test_dependency_and_image_inputs_are_reported() -> None:
    assert classifier.classify(["requirements-lock.txt"]) == {
        "code": True,
        "deps": True,
        "images": True,
    }


def test_an_empty_change_set_runs_everything() -> None:
    assert classifier.classify([]) == dict.fromkeys(classifier.CATEGORIES, True)


# ─── git ──────────────────────────────────────────────────────────────────────


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "ci@example.invalid")
    _git(tmp_path, "config", "user.name", "CI")
    _git(tmp_path, "config", "commit.gpgsign", "false")
    (tmp_path / "gco").mkdir()
    (tmp_path / "gco" / "notes.py").write_text("print('hello')\n" * 20, encoding="utf-8")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "CLI.md").write_text("# CLI\n", encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    return tmp_path


def test_a_rename_into_markdown_is_a_deletion_plus_an_addition(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "mv", "gco/notes.py", "docs/notes.md")
    _git(repo, "commit", "-q", "-m", "move")
    head = _git(repo, "rev-parse", "HEAD")
    monkeypatch.chdir(repo)
    paths = classifier.changed_paths(base, head)
    assert sorted(paths) == ["docs/notes.md", "gco/notes.py"]
    assert classifier.classify(paths)["code"] is True


def test_changed_paths_reads_unusual_names_intact(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "docs" / "a file\twith tab.md").write_text("x\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "odd name")
    head = _git(repo, "rev-parse", "HEAD")
    monkeypatch.chdir(repo)
    assert classifier.changed_paths(base, head) == ["docs/a file\twith tab.md"]


def test_a_failing_diff_raises(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(repo)
    with pytest.raises(RuntimeError, match=r"^fatal: "):
        classifier.changed_paths("0" * 40, "HEAD")


def test_a_failing_diff_without_stderr_still_explains(monkeypatch: pytest.MonkeyPatch) -> None:
    def silent_failure(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(args, 128, stdout=b"", stderr=b"")

    monkeypatch.setattr(classifier.subprocess, "run", silent_failure)
    with pytest.raises(RuntimeError, match="git diff failed"):
        classifier.changed_paths("a", "b")


# ─── main and the summary ─────────────────────────────────────────────────────


def _outputs(path: Path) -> dict[str, str]:
    return dict(line.split("=", 1) for line in path.read_text(encoding="utf-8").splitlines())


@pytest.mark.parametrize("event", ["push", "workflow_dispatch"])
def test_other_events_run_everything_without_a_diff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, event: str
) -> None:
    output = tmp_path / "out"
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setattr(classifier, "changed_paths", pytest.fail)
    assert classifier.main(["--event", event, "--github-output", str(output)]) == 0
    assert _outputs(output) == {"code": "true", "deps": "true", "images": "true"}
    assert "Not a pull request: every category runs." in summary.read_text(encoding="utf-8")


def test_a_pull_request_is_classified_from_its_diff(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "docs" / "CLI.md").write_text("# CLI, revised\n", encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "docs")
    head = _git(repo, "rev-parse", "HEAD")
    monkeypatch.chdir(repo)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    output = tmp_path / "out"
    args = [
        "--event",
        "pull_request",
        "--base",
        base,
        "--head",
        head,
        "--github-output",
        str(output),
    ]
    assert classifier.main(args) == 0
    assert _outputs(output) == {"code": "false", "deps": "false", "images": "false"}
    assert "code=false" in capsys.readouterr().out


def test_without_github_output_the_verdicts_are_only_printed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    assert classifier.main(["--event", "push"]) == 0
    assert capsys.readouterr().out == "code=true\ndeps=true\nimages=true\n"


@pytest.mark.parametrize("missing", ["--base", "--head"])
def test_a_pull_request_without_both_shas_is_refused(
    missing: str, capsys: pytest.CaptureFixture[str]
) -> None:
    args = {"--base": "a" * 40, "--head": "b" * 40}
    del args[missing]
    argv = ["--event", "pull_request", *(item for pair in args.items() for item in pair)]
    assert classifier.main(argv) == 2
    assert "needs --base and --head" in capsys.readouterr().err


def test_a_pull_request_whose_diff_fails_is_refused(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(repo)
    argv = ["--event", "pull_request", "--base", "0" * 40, "--head", "HEAD"]
    assert classifier.main(argv) == 2
    assert "::error::classify_changes:" in capsys.readouterr().err


def test_the_summary_lists_paths_and_abbreviates_long_diffs() -> None:
    paths = [f"docs/page{index}.md" for index in range(classifier.SUMMARY_PATH_LIMIT + 3)]
    text = classifier.render_summary(classifier.classify(paths), paths)
    assert "| `code` | `false` |" in text
    assert f"{len(paths)} changed path(s):" in text
    assert "- `docs/page0.md`" in text
    assert f"- `docs/page{classifier.SUMMARY_PATH_LIMIT}.md`" not in text
    assert "- … and 3 more" in text


def test_the_summary_explains_an_empty_diff() -> None:
    text = classifier.render_summary(classifier.classify([]), [])
    assert "The diff named no path, so every category runs." in text


def test_the_summary_of_a_short_diff_lists_every_path() -> None:
    text = classifier.render_summary(classifier.classify(["app.py"]), ["app.py"])
    assert "- `app.py`" in text
    assert "more" not in text


def test_script_runs_as_a_file(tmp_path: Path) -> None:
    """The action runs it with the runner's ``python3``: standard library only."""
    completed = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "--event", "push"],
        capture_output=True,
        text=True,
        check=False,
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin"},
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout == "code=true\ndeps=true\nimages=true\n"


# ─── the classifier against the repository ────────────────────────────────────

_COPY = re.compile(r"^\s*(?:COPY|ADD)\s+(.*)$", re.IGNORECASE | re.MULTILINE)


def _copy_sources(dockerfile: Path) -> list[str]:
    """Every source of every ``COPY``/``ADD`` that reads the build context."""
    sources: list[str] = []
    for arguments in _COPY.findall(dockerfile.read_text(encoding="utf-8")):
        words = shlex.split(arguments)
        if any(word.startswith("--from") for word in words):
            continue
        words = [word for word in words if not word.startswith("--")]
        sources.extend(words[:-1])
    return sources


def test_every_image_build_input_is_an_image_input() -> None:
    """Whatever a Dockerfile copies from its context must put the scan in fail mode."""
    builds = discover_image_builds(PROJECT_ROOT)
    assert len(builds) >= 5, builds
    checked = 0
    for build in builds:
        dockerfile = build.dockerfile
        assert classifier.is_image_input(dockerfile), dockerfile
        context = PurePosixPath(build.context)
        for source in _copy_sources(PROJECT_ROOT / dockerfile):
            if source in (".", "./") and build.context == ".":
                # The whole root context: .dockerignore decides what that is,
                # and the next test holds every entry it lets in.
                continue
            path = (context / source).as_posix().removeprefix("./")
            if source.endswith("/") or source in (".", "./") or (PROJECT_ROOT / path).is_dir():
                path = f"{path.rstrip('/')}/any_file.py"
            assert classifier.is_image_input(path), f"{dockerfile}: COPY {source} -> {path}"
            checked += 1
    assert checked >= 10, checked


def test_every_dockerignore_allowlist_entry_is_an_image_input() -> None:
    """The root context sends exactly the ``!`` entries of .dockerignore to the builder."""
    entries = [
        line[1:].strip()
        for line in (PROJECT_ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
        if line.startswith("!")
    ]
    assert entries, "the root .dockerignore allowlists nothing"
    for entry in entries:
        path = f"{entry.rstrip('/')}/any_file.py" if entry.endswith("/") else entry
        assert classifier.is_image_input(path), entry


#: Checks that read documentation, as patterns over a job's run scripts. A job
#: filtered on ``code`` must run none of them, or a documentation-only pull
#: request would skip a check its change could fail.
DOCUMENTATION_READERS = {
    # tests/BATS/test_runbooks.bats runs the shell in docs/RUNBOOKS.md.
    "bats": r"(?<![\w/.-])bats(?![\w-])",
    # The core pytest suite reads READMEs and docs all over the tree.
    "the core pytest suite": r"split_tests\.py",
    # README.md, except the cloud-assembly class unit:cdk:synth selects.
    "test_integration.py": r"tests/test_integration\.py(?!::TestCDKOutput\b)",
    # The MCP server's docs:// resources.
    "test_mcp_integration.py": r"tests/test_mcp_integration\.py",
    # docs/API.md and docs/DISTRIBUTED_TRAINING.md lockstep checks.
    "validate_helm_charts.py --mode": r"validate_helm_charts\.py\s+--mode",
    "markdownlint": r"markdownlint",
    "the wiki build": r"build_wiki\.py",
    # docs/UPGRADING.md's release notes, held to the deployed pins.
    "check_release_note_pins.py": r"check_release_note_pins\.py",
}


def _filtered_jobs() -> list[tuple[str, str, dict[str, Any]]]:
    jobs: list[tuple[str, str, dict[str, Any]]] = []
    for path in sorted(WORKFLOWS.glob("*.yml")):
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        for job_id, job in (document.get("jobs") or {}).items():
            condition = " ".join(str(job.get("if", "")).split())
            if "needs.changes.outputs.code == 'true'" in condition:
                jobs.append((path.name, job_id, job))
    return jobs


def test_no_job_filtered_on_code_runs_a_documentation_reader() -> None:
    filtered = _filtered_jobs()
    assert len(filtered) >= 20, [job_id for _, job_id, _ in filtered]
    for workflow, job_id, job in filtered:
        scripts = "\n".join(str(step.get("run", "")) for step in job.get("steps") or [])
        for reader, pattern in DOCUMENTATION_READERS.items():
            assert not re.search(pattern, scripts), (
                f"{workflow} / {job_id} runs {reader}, which reads documentation, "
                "so it cannot skip documentation-only pull requests"
            )
