"""Offline contracts for CI and runtime artifact provenance controls. Offline
provenance and workflow-policy guards: binds downloaded releases to committed
checksums, rejects mutable remote installers, requires authenticated kind/Finch
inputs (and the platform add-ons kind job's prefetched charts, fail-fast
installs and CLI-code dashboard captures), runs
`integration:kind:cluster-e2e`'s API server with the ExtendedResourceToleration
admission plugin on and pins that job's proof of the gco-jobs GPU cap (a pod
over the cap refused with the policy's own message, one at the cap admitted
with its GPU toleration, a defaulted CPU-only pod given CPU and memory defaults
and no GPU toleration), keeps new pins such as the Crossplane function package
in monthly drift inventory, enforces fail-closed dependency-scan reporting,
pins the official AWS CLI image by digest, preserves atomic release publication
and native amd64/arm64 image coverage, and verifies the runtime-verifier and
bounded scanner-prepull wiring. Also enforces cross-job pin agreement in
`integration-tests.yml`: any `*_VERSION`/`*_SHA256` pinned by more than one job
must hold a single value (the per-step checksum assertions above are substring
matches and cannot see a second, drifted declaration), every job that installs
Calico carries its own version **and** checksum because job `env` does not
inherit, and any job adopting the `disableDefaultCNI` kind config must actually
install a CNI. It also requires the core pytest shard and required Linux
CDK/NAG jobs to install `requirements-lock.txt` before the checkout with
`--no-deps`, while preserving the intentionally resolver-backed fresh-install
job, and rejects any workflow step that pip-installs a distribution
`pyproject.toml` declares, in any form including a bare name or an interpolated
version — CI installs the project or the lock instead, after a
`moto[server]==5.2.2` copy sat against a lock constraining 5.2.3 and made pip
unresolvable. Targets that are not declared distributions stay legal (`pip`
itself, `uv`, lock-derived `"$pin"`), and `deps-scan.yml` is exempt because
resolving against latest is its purpose. The examples-smoke job's MLflow HTTPS
hop is pinned too: trust-manager installed from the shipped values (and
upgraded once) with its Secret and ConfigMap scope checked, the stack-built
`mlflow-tls-proxy` executed from the stack source, the published
`gco-jobs/gco-internal-ca` bundle checked against the CA and the write fence,
and the real MLflow example run over verified HTTPS with only DNS and 443 added
for its pods.
"""

import ast
import importlib.metadata
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml
from packaging.requirements import Requirement

ROOT = Path(__file__).resolve().parents[1]


def _read(relative_path: str) -> str:
    return (ROOT / relative_path).read_text(encoding="utf-8")


def _workflow_step(relative_path: str, step_name: str) -> str:
    content = _read(relative_path)
    match = re.search(
        rf"^      - name: {re.escape(step_name)}\n.*?(?=^      - |\Z)",
        content,
        re.MULTILINE | re.DOTALL,
    )
    assert match is not None, f"workflow step not found: {relative_path}: {step_name}"
    return match.group(0)


def _workflow_job_step(relative_path: str, job_id: str, step_name: str) -> dict:
    """Return one named step from one job, rejecting duplicate/missing matches."""
    workflow = yaml.safe_load(_read(relative_path))
    job = (workflow.get("jobs") or {}).get(job_id)
    assert isinstance(job, dict), f"workflow job not found: {relative_path}: {job_id}"
    matches = [
        step
        for step in job.get("steps") or []
        if isinstance(step, dict) and step.get("name") == step_name
    ]
    assert len(matches) == 1, (
        f"expected one workflow step: {relative_path}: {job_id}: {step_name}; found {len(matches)}"
    )
    return matches[0]


def test_required_linux_unit_jobs_install_the_committed_lock() -> None:
    """Required Linux test/CDK jobs must execute the graph that keys their cache."""
    workflow = yaml.safe_load(_read(".github/workflows/unit-tests.yml"))
    locked_jobs = {
        "unit-pytest-core-shard",
        "unit-cdk-synth",
        "unit-cdk-config-matrix",
        "unit-cdk-project-name-scoping",
        "unit-cdk-nag-compliance",
    }
    for job_id in locked_jobs:
        job = workflow["jobs"][job_id]
        commands = "\n".join(step.get("run", "") for step in job["steps"] if isinstance(step, dict))
        assert "pip install -r requirements-lock.txt" in commands, job_id
        assert "pip install -e . --no-deps" in commands, job_id

    # This job intentionally proves that project metadata resolves from scratch.
    fresh_commands = "\n".join(
        step.get("run", "")
        for step in workflow["jobs"]["unit-fresh-install"]["steps"]
        if isinstance(step, dict)
    )
    assert 'pip install -e ".[cdk]"' in fresh_commands
    assert "pip install -r requirements-lock.txt" not in fresh_commands


def test_lockfile_check_uses_its_pinned_resolver_toolchain() -> None:
    step = _workflow_step(
        ".github/workflows/unit-tests.yml", "Install the locked pip-tools version"
    )
    assert 'python -m pip install "pip==26.3"' in step
    assert "grep -E '^pip-tools==' requirements-lock.txt" in step
    assert "pip install pip-tools" not in step


def test_lockfile_resolver_pip_is_one_the_locked_pip_tools_accepts() -> None:
    """The freshness job's pip pin satisfies the locked pip-tools, and the docs agree.

    pip-tools 7.7.0 requires ``pip>=26.2.2`` while the job still pinned pip
    25.0.1, so installing the locked pip-tools would have upgraded pip to the
    newest release and the resolver version would have floated. The container
    commands in docs/MAINTENANCE.md and CONTRIBUTING.md carry the same pin.
    """
    step = _workflow_step(
        ".github/workflows/unit-tests.yml", "Install the locked pip-tools version"
    )
    pinned = re.search(r'python -m pip install "pip==([^"]+)"', step)
    assert pinned is not None, "the freshness job no longer pins pip"
    pip_version = pinned.group(1)
    for doc in ("docs/MAINTENANCE.md", "CONTRIBUTING.md"):
        doc_pins = set(re.findall(r'pip install --quiet "pip==([^"]+)"', _read(doc)))
        assert doc_pins == {pip_version}, (
            f"{doc} pins pip {sorted(doc_pins)}; the freshness job pins {pip_version}"
        )
    locked = re.search(r"^pip-tools==(\S+)$", _read("requirements-lock.txt"), re.MULTILINE)
    assert locked is not None, "requirements-lock.txt does not pin pip-tools"
    try:
        installed = importlib.metadata.version("pip-tools")
    except importlib.metadata.PackageNotFoundError:
        pytest.skip("pip-tools is not installed; its metadata names the pip it accepts")
    if installed != locked.group(1):
        pytest.skip(f"installed pip-tools {installed} is not the locked {locked.group(1)}")
    pip_requirements = [
        requirement
        for requirement in map(Requirement, importlib.metadata.requires("pip-tools") or [])
        if requirement.name == "pip" and requirement.marker is None
    ]
    assert pip_requirements, f"pip-tools {installed} declares no pip requirement"
    for requirement in pip_requirements:
        assert requirement.specifier.contains(pip_version, prereleases=True), (
            f"pip-tools {installed} requires {requirement}; the freshness job pins "
            f"pip {pip_version}. Move the pin in the workflow and both docs together."
        )


@pytest.mark.parametrize(
    ("relative_path", "version", "sha256"),
    [
        (
            ".github/workflows/lint.yml",
            "1.7.12",
            "8aca8db96f1b94770f1b0d72b6dddcb1ebb8123cb3712530b08cc387b349a3d8",
        ),
        (
            ".github/workflows/integration-tests.yml",
            "v0.8.0",
            "9bc2bffbf71f261128533edaf912153948b7ff238f9a531ae6d34466ec287883",
        ),
        (
            ".github/workflows/integration-tests.yml",
            "v3.33.1",
            "3368e62807b949438842e31f46c9b6df741731b4c755d0a622dd062b2cb20495",
        ),
        (
            ".github/workflows/integration-tests.yml",
            "v0.9.1",
            "3c7f57cdbee0f57fb0259a150e8f6d6cb4f29d72d1aa5dce8803151dd6d4c2a1",
        ),
        (
            "lambda/helm-installer/Dockerfile",
            "v4.3.2",
            "d1c0278d46beab79582d7e50f5b3dc206944ba8e577cde618513fd07daa53983",
        ),
        (
            "lambda/helm-installer/Dockerfile",
            "v1.37.3",
            "9a1b55af2795b25dd288dbef62387db9b5530087ab918d28c6ad067f2e3cb07c",
        ),
    ],
)
def test_downloaded_release_assets_have_committed_checksums(
    relative_path: str,
    version: str,
    sha256: str,
) -> None:
    content = _read(relative_path)

    assert version in content
    assert sha256 in content
    assert "sha256sum -c -" in content


@pytest.mark.parametrize(
    (
        "relative_path",
        "step_name",
        "version_declaration",
        "checksum_declaration",
        "download_fragment",
        "verification_command",
    ),
    [
        (
            ".github/workflows/lint.yml",
            "Install pinned actionlint",
            'ACTIONLINT_VERSION: "1.7.12"',
            'ACTIONLINT_SHA256: "8aca8db96f1b94770f1b0d72b6dddcb1ebb8123cb3712530b08cc387b349a3d8"',
            "actionlint_${ACTIONLINT_VERSION}_linux_amd64.tar.gz",
            'echo "${ACTIONLINT_SHA256}  ${archive}" | sha256sum -c -',
        ),
        (
            # Helm pin is derived at runtime from the installer Dockerfile;
            # the "declaration" is the derive step that loads GITHUB_ENV,
            # and the download/verify binding is unchanged.
            ".github/workflows/integration-tests.yml",
            "Install Helm",
            "extract_helm_installer_pins lambda/helm-installer/Dockerfile | grep '^HELM_'",
            "grep -q '^HELM_SHA256=' \"$GITHUB_ENV\"",
            "helm-${HELM_VERSION}-linux-amd64.tar.gz",
            'echo "${HELM_SHA256}  ${archive}" | sha256sum -c -',
        ),
        (
            ".github/workflows/integration-tests.yml",
            "Install pinned kubeconform",
            'KUBECONFORM_VERSION: "v0.8.0"',
            'KUBECONFORM_SHA256: "9bc2bffbf71f261128533edaf912153948b7ff238f9a531ae6d34466ec287883"',
            "kubeconform-linux-amd64.tar.gz",
            'echo "${KUBECONFORM_SHA256}  ${archive}" | sha256sum -c -',
        ),
        (
            ".github/workflows/integration-tests.yml",
            "Install Metrics Server for HPA reconciliation",
            'METRICS_SERVER_VERSION: "v0.9.1"',
            'METRICS_SERVER_SHA256: "3c7f57cdbee0f57fb0259a150e8f6d6cb4f29d72d1aa5dce8803151dd6d4c2a1"',
            "metrics-server/releases/download/${METRICS_SERVER_VERSION}/components.yaml",
            'echo "${METRICS_SERVER_SHA256}  ${metrics_manifest}" | sha256sum -c -',
        ),
        (
            ".github/workflows/deps-scan.yml",
            "Install pinned Helm",
            "extract_helm_installer_pins lambda/helm-installer/Dockerfile | tr '|' '='",
            'grep -q "^${pin}=" "$GITHUB_ENV"',
            "helm-${HELM_VERSION}-linux-amd64.tar.gz",
            'echo "${HELM_SHA256}  ${archive}" | sha256sum -c -',
        ),
        (
            ".github/workflows/deps-scan.yml",
            "Install pinned kubectl",
            "extract_helm_installer_pins lambda/helm-installer/Dockerfile | tr '|' '='",
            'grep -q "^${pin}=" "$GITHUB_ENV"',
            "dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/amd64/kubectl",
            'echo "${KUBECTL_SHA256}  ${binary}" | sha256sum -c -',
        ),
    ],
)
def test_workflow_checksum_is_bound_to_its_download_step(
    relative_path: str,
    step_name: str,
    version_declaration: str,
    checksum_declaration: str,
    download_fragment: str,
    verification_command: str,
) -> None:
    workflow = _read(relative_path)
    step = _workflow_step(relative_path, step_name)

    assert version_declaration in workflow
    assert checksum_declaration in workflow
    assert download_fragment in step
    assert verification_command in step


def test_helm_and_kubectl_pins_live_only_in_the_installer_dockerfile() -> None:
    """Workflows derive Helm/kubectl pins; literal copies must not return.

    lambda/helm-installer/Dockerfile is the single source: CI jobs load
    HELM_* / KUBECTL_* into GITHUB_ENV from it via
    ``extract_helm_installer_pins``. A literal ``HELM_VERSION: "vX"`` in any
    workflow would shadow the derived value inside that job and silently
    drift from what the installer Lambda actually ships. (Runtime half of
    this guard: the version-consistency section of dependency-scan.sh
    reports any reintroduced workflow copy.)
    """
    installer = _read("lambda/helm-installer/Dockerfile")
    assert "get.helm.sh/helm-v" in installer
    assert "dl.k8s.io/release/v" in installer

    offenders: dict[str, list[str]] = {}
    for path in sorted((ROOT / ".github" / "workflows").glob("*.yml")):
        hits = re.findall(
            r"^\s*(?:HELM|KUBECTL)_(?:VERSION|SHA256):.*$",
            path.read_text(encoding="utf-8"),
            re.MULTILINE,
        )
        if hits:
            offenders[path.name] = hits
    assert not offenders, (
        "literal Helm/kubectl pin declarations reintroduced in workflows "
        f"(derive them from lambda/helm-installer/Dockerfile instead): {offenders}"
    )

    # Both deriving workflows must actually run the derive step.
    for workflow in (".github/workflows/integration-tests.yml", ".github/workflows/deps-scan.yml"):
        assert "extract_helm_installer_pins" in _read(workflow), (
            f"{workflow} no longer derives its Helm/kubectl pins from the installer Dockerfile"
        )


def test_workflows_never_pip_install_a_package_pyproject_declares() -> None:
    """CI installs the project, never a distribution pyproject already declares.

    Naming a declared package in a workflow creates a second copy of its
    version with nothing reconciling the two. That drifted for real: the moto
    server step pinned 5.2.2 while pyproject moved to 5.2.3 and, because the
    step also constrained against requirements-lock.txt, pip refused to resolve
    at all. Deriving the version would have fixed the symptom and left the
    second copy in place, so the packages are not named at all any more — jobs
    install ``.``/``.[extra]`` or the lock, and the queue-processor job gets its
    SQS wire API from the same digest-pinned emulator floci-tests.yml uses.

    Targets that are not a declared distribution stay legal: ``pip==26.3``
    (the installer bootstrapping a throwaway resolver env), ``uv``, and
    lock-derived ``"$pin"`` installs. ``deps-scan.yml`` is exempt outright —
    resolving packages against *latest* is that workflow's entire purpose.
    """
    pyproject = tomllib.loads(_read("pyproject.toml"))
    project = pyproject.get("project", {})
    specs = list(project.get("dependencies", []) or [])
    for group in (project.get("optional-dependencies", {}) or {}).values():
        specs.extend(group or [])

    def normalize(name: str) -> str:
        return re.sub(r"[-_.]+", "-", name).lower()

    declared = {normalize(re.split(r"[\[=!<>;~ ]", spec, maxsplit=1)[0]) for spec in specs}
    declared.discard("gco-cli")

    def named_packages(command: str) -> list[str]:
        """Distribution names a ``pip install`` command installs by name."""
        found = []
        for invocation in re.findall(r"pip install([^\n|;&]*)", command):
            for raw in invocation.split():
                token = raw.strip("\"'")
                if not token:
                    continue
                # Flags, requirement/constraint files, the project itself, and
                # wholly shell-interpolated targets (``"$pin"`` read out of the
                # lock) are all legitimate. A token that merely *contains* a
                # variable is not exempt: ``pyyaml==${v}`` still names the
                # package, which is the copy this guard exists to prevent.
                if token.startswith(("-", ".", "$")) or "/" in token or token.endswith(".txt"):
                    continue
                name = normalize(re.split(r"[\[=!<>;~]", token, maxsplit=1)[0])
                if name in declared:
                    found.append(token)
        return found

    offenders: dict[str, list[str]] = {}
    for path in sorted((ROOT / ".github" / "workflows").glob("*.yml")):
        if path.name == "deps-scan.yml":
            continue
        hits = named_packages(path.read_text(encoding="utf-8"))
        if hits:
            offenders[path.name] = hits

    assert not offenders, (
        "workflow steps pip-install a distribution pyproject.toml already declares, "
        "creating a second copy of its version; install the project "
        '(``pip install -e .`` / ``-e ".[extra]"``) or requirements-lock.txt instead: '
        f"{offenders}"
    )


# Jobs that install the project without the lock, each for a stated reason.
_UNCONSTRAINED_PROJECT_INSTALLS = {
    # Proves a cold install resolves from pyproject.toml's metadata alone.
    ("unit-tests.yml", "unit-fresh-install"),
}


def _project_install_commands(run: str) -> list[str]:
    """Every ``pip install`` invocation in ``run`` that installs the project itself."""
    joined = re.sub(r"\\\n\s*", " ", run)
    commands = []
    for invocation in re.findall(r"pip install([^\n|;&]*)", joined):
        tokens = [token.strip("\"'") for token in invocation.split()]
        if any(token == "." or token.startswith(".[") for token in tokens):
            commands.append(" ".join(["pip", "install", *invocation.split()]))
    return commands


def test_project_installs_are_constrained_by_the_lock() -> None:
    """Every job that installs the project resolves its transitive graph from the lock.

    ``pip install -e ".[extra]"`` alone resolves every transitive dependency
    against live PyPI, so mypy, the strict wiki build and the Pages site could
    change or break between two runs of one commit: 58 of the 127 packages
    ``.[docs]`` resolved to had already moved past the lock when this guard
    landed. The lock has no direct references, so it works as a constraints
    file, the way the service Dockerfiles use it. A ``--no-deps`` install
    (after ``pip install -r requirements-lock.txt``) resolves nothing, and
    deps-scan.yml resolves against latest on purpose.
    """
    sources = sorted((ROOT / ".github" / "workflows").glob("*.yml"))
    sources += sorted((ROOT / ".github" / "actions").glob("*/action.yml"))
    unconstrained: list[str] = []
    exempted: set[tuple[str, str]] = set()
    for path in sources:
        if path.name == "deps-scan.yml":
            continue
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        jobs = document.get("jobs") or {"runs": document.get("runs") or {}}
        for job_id, job in jobs.items():
            for step in job.get("steps") or []:
                for command in _project_install_commands(step.get("run") or ""):
                    tokens = command.split()
                    if "--no-deps" in tokens or "-c requirements-lock.txt" in command:
                        continue
                    key = (path.name, job_id)
                    if key in _UNCONSTRAINED_PROJECT_INSTALLS:
                        exempted.add(key)
                        continue
                    unconstrained.append(f"{path.relative_to(ROOT)}:{job_id}: {command}")

    assert not unconstrained, (
        "project installs must constrain the transitive graph with "
        "`-c requirements-lock.txt`: " + "; ".join(unconstrained)
    )
    assert exempted == _UNCONSTRAINED_PROJECT_INSTALLS, (
        "an exemption no longer matches an unconstrained install; drop it"
    )
    assert _project_install_commands('pip install -e ".[docs]" && x') == [
        'pip install -e ".[docs]"'
    ]
    assert _project_install_commands("pip install \\\n  -e .") == ["pip install -e ."]
    assert _project_install_commands("pip install uv") == []


def test_dev_container_installs_the_project_against_the_lock() -> None:
    """Dockerfile.cli constrains its project installs the way CI and the service images do.

    Its ``.[dev,mcp]`` install resolved every transitive dependency against
    live PyPI, so two builds of one commit could ship different packages.
    """
    commands = [
        command
        for run in _dockerfile_run_instructions(_read("Dockerfile.cli"))
        for command in _project_install_commands(run)
    ]
    assert len(commands) == 2, commands
    for command in commands:
        assert "-c requirements-lock.txt" in command, command
    assert "COPY pyproject.toml requirements-lock.txt ./" in _read("Dockerfile.cli")


def _pip_install_arguments(run: str) -> list[list[str]]:
    """The arguments of every ``pip install`` command in one joined RUN instruction.

    The instruction is split as the shell splits it, so a quoted message that
    mentions pip install is not a command, and each command's arguments end
    at the first shell operator.
    """
    lexer = shlex.shlex(run, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    tokens = list(lexer)
    installs: list[list[str]] = []
    for index in range(len(tokens) - 1):
        if tokens[index : index + 2] != ["pip", "install"]:
            continue
        arguments: list[str] = []
        for token in tokens[index + 2 :]:
            if set(token) <= set("();<>|&"):
                break
            arguments.append(token)
        installs.append(arguments)
    return installs


def test_lambda_images_install_their_requirements_against_the_lock() -> None:
    """Each Lambda image constrains its one pip install with requirements-lock.txt.

    requirements.txt pins only a Lambda's direct dependencies. Installed alone,
    every transitive one resolved to whatever PyPI served at build time, which
    is neither the graph the lock records nor the one its scans cover. The
    lock is copied next to requirements.txt, into the working directory the
    install runs in, before that install.
    """
    dockerfiles = sorted(
        path
        for path in (ROOT / "lambda").glob("*/Dockerfile")
        if not path.parent.name.endswith("-build")
    )
    assert [path.parent.name for path in dockerfiles] == [
        "helm-installer",
        "tls-certificate-manager",
    ]
    for path in dockerfiles:
        content = path.read_text(encoding="utf-8")
        installs = [
            arguments
            for run in _dockerfile_run_instructions(content)
            for arguments in _pip_install_arguments(run)
        ]
        assert len(installs) == 1, f"{path}: {installs}"
        (arguments,) = installs
        requirements = [
            arguments[i + 1] for i, a in enumerate(arguments) if a in {"-r", "--requirement"}
        ]
        constraints = [
            arguments[i + 1] for i, a in enumerate(arguments) if a in {"-c", "--constraint"}
        ]
        assert requirements == ["requirements.txt"], path
        assert constraints == ["requirements-lock.txt"], path
        lines = content.splitlines()
        copies = [
            number
            for number, line in enumerate(lines)
            if re.fullmatch(
                r"COPY (?:lambda/[a-z0-9-]+/)?requirements\.txt requirements-lock\.txt \./", line
            )
        ]
        install = next(
            number
            for number, line in enumerate(lines)
            if "pip install" in line and not line.lstrip().startswith("#")
        )
        assert len(copies) == 1, f"{path} does not copy the lock next to requirements.txt"
        assert copies[0] < install, path

    assert _pip_install_arguments("if pip install -r a.txt -c b.txt; then break; fi") == [
        ["-r", "a.txt", "-c", "b.txt"]
    ]
    assert (
        _pip_install_arguments('echo "pip install failed" >&2; python -m pip uninstall pip') == []
    )


def test_retried_artifact_uploads_overwrite_only_their_own_first_attempt() -> None:
    """Retries overwrite, so no two uploads in one workflow may share a name.

    The artifact service can fail the finalize call after it has recorded the
    artifact, and upload-artifact v4+ refuses a second upload under that name
    (409 "an artifact with this name already exists"), so retries that kept
    the caller's ``overwrite: false`` could never succeed. They now overwrite,
    which replaces only the step's own first attempt as long as every upload
    in a workflow has its own name and every matrix leg names its artifact
    after its leg.
    """
    action = yaml.safe_load(_read(".github/actions/upload-artifact-with-retry/action.yml"))
    uploads = [
        step
        for step in action["runs"]["steps"]
        if str(step.get("uses", "")).startswith("actions/upload-artifact@")
    ]
    assert len(uploads) == 3
    assert uploads[0]["with"]["overwrite"] == "${{ inputs.overwrite }}"
    assert [upload["with"]["overwrite"] for upload in uploads[1:]] == [True, True]

    checked = 0
    for path in sorted((ROOT / ".github" / "workflows").glob("*.yml")):
        workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
        names: list[str] = []
        for job_id, job in workflow["jobs"].items():
            matrix = (job.get("strategy") or {}).get("matrix")
            for step in job.get("steps") or []:
                uses = str(step.get("uses", ""))
                if uses != "./.github/actions/upload-artifact-with-retry" and not uses.startswith(
                    "actions/upload-artifact@"
                ):
                    continue
                name = str(step["with"]["name"])
                if matrix:
                    assert "${{ matrix." in name, f"{path.name}:{job_id}: every leg uploads {name}"
                names.append(name)
        duplicates = sorted({name for name in names if names.count(name) > 1})
        assert not duplicates, f"{path.name}: several uploads share {duplicates}"
        checked += len(names)
    assert checked >= 30, checked


def test_workflows_do_not_execute_mutable_remote_installers() -> None:
    workflows = "\n".join(
        path.read_text(encoding="utf-8")
        for path in sorted((ROOT / ".github" / "workflows").glob("*.yml"))
    )

    assert "get.docker.com" not in workflows
    assert "bash <(curl" not in workflows
    assert "raw.githubusercontent.com/rhysd/actionlint/main" not in workflows


@pytest.mark.parametrize(
    ("job_id", "step_name", "download_fragment", "verification_command"),
    [
        (
            "integration-helm-charts-valid",
            "Install Helm",
            "helm-${HELM_VERSION}-linux-amd64.tar.gz",
            'echo "${HELM_SHA256}  ${archive}" | sha256sum -c -',
        ),
        (
            "integration-k8s-manifest-schema",
            "Install pinned kubeconform",
            "kubeconform-linux-amd64.tar.gz",
            'echo "${KUBECONFORM_SHA256}  ${archive}" | sha256sum -c -',
        ),
        (
            "integration-kind-cluster-e2e",
            "Install Metrics Server for HPA reconciliation",
            "metrics-server/releases/download/${METRICS_SERVER_VERSION}/components.yaml",
            'echo "${METRICS_SERVER_SHA256}  ${metrics_manifest}" | sha256sum -c -',
        ),
        (
            "integration-kind-cost-pipeline",
            "Install Helm",
            "helm-${HELM_VERSION}-linux-amd64.tar.gz",
            'echo "${HELM_SHA256}  ${archive}" | sha256sum -c -',
        ),
        (
            "integration-kind-examples-smoke",
            "Install Helm",
            "helm-${HELM_VERSION}-linux-amd64.tar.gz",
            'echo "${HELM_SHA256}  ${archive}" | sha256sum -c -',
        ),
        (
            "integration-kind-platform-addons",
            "Install Helm",
            "helm-${HELM_VERSION}-linux-amd64.tar.gz",
            'echo "${HELM_SHA256}  ${archive}" | sha256sum -c -',
        ),
    ],
)
def test_kind_bootstrap_downloads_retry_all_transport_errors_before_checksum(
    job_id: str,
    step_name: str,
    download_fragment: str,
    verification_command: str,
) -> None:
    step = _workflow_job_step(".github/workflows/integration-tests.yml", job_id, step_name)
    run = step.get("run") or ""

    for option in (
        "--connect-timeout 15",
        "--max-time 60",
        "--retry 3",
        "--retry-all-errors",
        "--retry-max-time 180",
        "--remove-on-error",
    ):
        assert option in run, f"{job_id}/{step_name} lacks {option}"
    assert download_fragment in run
    assert verification_command in run
    assert run.index("curl ") < run.index(verification_command)


def test_kind_node_and_probe_images_are_prepulled_before_use() -> None:
    workflow = yaml.safe_load(_read(".github/workflows/integration-tests.yml"))
    jobs = workflow["jobs"]

    for job_id in (
        "integration-kind-cluster-e2e",
        "integration-kind-cost-pipeline",
        "integration-kind-examples-smoke",
        "integration-kind-platform-addons",
    ):
        steps = jobs[job_id]["steps"]
        kind_index = next(
            index
            for index, step in enumerate(steps)
            if str(step.get("uses", "")).startswith("helm/kind-action")
        )
        pull_index = next(
            index
            for index, step in enumerate(steps)
            if step.get("uses") == "./.github/actions/docker-pull-with-retry"
            and "${{ env.KIND_NODE_IMAGE }}" in str((step.get("with") or {}).get("images", ""))
        )
        assert pull_index < kind_index, f"{job_id} must pre-pull the Kind node image"

    cluster_steps = jobs["integration-kind-cluster-e2e"]["steps"]
    bootstrap_pull = next(
        step
        for step in cluster_steps
        if step.get("name") == "Pre-pull Kind bootstrap images with retry"
    )
    assert "busybox:1.38.0" in bootstrap_pull["with"]["images"]
    kind_index = next(
        i
        for i, step in enumerate(cluster_steps)
        if str(step.get("uses", "")).startswith("helm/kind-action")
    )
    load_index = next(
        i
        for i, step in enumerate(cluster_steps)
        if step.get("name") == "Load pinned probe image into Kind"
    )
    probe_index = next(
        i
        for i, step in enumerate(cluster_steps)
        if step.get("name") == "Verify NetworkPolicy enforcement (allowed and denied paths)"
    )
    assert kind_index < load_index < probe_index
    assert (
        "preload_kind_images.py --cluster gco-ci --image busybox:1.38.0"
        in cluster_steps[load_index]["run"]
    )
    # The enforcement step launches its targets and probe clients through two
    # helper functions (one `kubectl run` each); the governance step runs one
    # dry-run pod. Every launch must use the pre-pulled pinned image.
    consumers = {
        "Verify NetworkPolicy enforcement (allowed and denied paths)": 2,
        "Apply ResourceQuotas and LimitRanges": 1,
    }
    for step_name, expected_count in consumers.items():
        run = next(step["run"] for step in cluster_steps if step.get("name") == step_name)
        assert run.count("--image=busybox:1.38.0") == expected_count, step_name
        assert len(re.findall(r"kubectl (?:-n \S+ )?run ", run)) == expected_count, step_name


def test_every_kind_image_load_goes_through_the_preload_script() -> None:
    """No workflow calls ``kind load`` itself; ``preload_kind_images.py`` is the one loader.

    ``kind load docker-image`` imports a ``docker save`` archive with ``ctr
    images import --all-platforms``. On Docker 29 (Ubuntu 26.04 runners) the
    containerd image store records a built or pulled image under its
    multi-platform index with content for the daemon's platform only, so that
    import fails with ``content digest ... not found`` (kubernetes-sigs/kind#4224).
    The script saves the daemon's platform alone and loads the archive. A raw
    ``kind load`` in a workflow brings the failure back, so none may exist, and
    every job that loads an image must install the project (PyYAML) first.
    """
    loaders: list[str] = []
    for path in sorted((ROOT / ".github" / "workflows").glob("*.yml")):
        text = path.read_text(encoding="utf-8")
        direct = [
            line.strip()
            for line in text.splitlines()
            if "kind load" in line and not line.strip().startswith("#")
        ]
        assert not direct, f"{path.name} runs kind load directly; use preload_kind_images.py"
        workflow = yaml.safe_load(text)
        for job_id, job in workflow["jobs"].items():
            steps = job.get("steps") or []
            installs = [
                index
                for index, step in enumerate(steps)
                if re.search(r"pip install [^\n]*-e [\"']?\.", step.get("run") or "")
            ]
            for index, step in enumerate(steps):
                run = step.get("run") or ""
                if "preload_kind_images.py" not in run:
                    continue
                loaders.append(f"{path.name}:{job_id}:{step.get('name')}")
                assert installs and installs[0] < index, (
                    f"{job_id}/{step.get('name')} loads images before pip install -e ."
                )
    assert len(loaders) >= 9, loaders


def test_kind_examples_prefetches_charts_but_keeps_mutations_fail_fast() -> None:
    workflow = yaml.safe_load(_read(".github/workflows/integration-tests.yml"))
    job = workflow["jobs"]["integration-kind-examples-smoke"]
    assert job["timeout-minutes"] >= 60
    steps = job["steps"]
    by_name = {step.get("name"): step for step in steps if isinstance(step, dict)}
    prefetch = by_name["Prefetch pinned Kind charts with retry"]["run"]

    assert "for attempt in 1 2 3 4" in prefetch
    assert "timeout 60s helm pull" in prefetch
    assert "delay=$((2 ** attempt))" in prefetch
    assert 'if [[ "${ref}" == oci://* ]]' in prefetch
    assert 'pull_args=("${ref}")' in prefetch
    assert 'pull_args=("${ref#*/}" --repo "${repo_url}")' in prefetch
    assert 'echo "${env_name}=${archive}" >> "${GITHUB_ENV}"' in prefetch
    for chart, env_name in (
        ("kube-prometheus-stack", "KPS_CHART_ARCHIVE"),
        ("cert-manager", "CERT_MANAGER_CHART_ARCHIVE"),
        ("trust-manager", "TRUST_MANAGER_CHART_ARCHIVE"),
        ("kubeflow-trainer", "TRAINER_CHART_ARCHIVE"),
        ("mlflow", "MLFLOW_CHART_ARCHIVE"),
    ):
        assert f"pull_chart {chart} {env_name}" in prefetch

    local_archives = {
        "Install ServiceMonitor CRD from the pinned kube-prometheus-stack": "${KPS_CHART_ARCHIVE}",
        "Install pinned cert-manager (the trainer chart's cert dependency)": "${CERT_MANAGER_CHART_ARCHIVE}",
        "Install pinned trust-manager with shipped values": "${TRUST_MANAGER_CHART_ARCHIVE}",
        "Re-run the trust-manager install as an upgrade (idempotency contract)": (
            "${TRUST_MANAGER_CHART_ARCHIVE}"
        ),
        "Install pinned kubeflow-trainer chart with shipped values": "${TRAINER_CHART_ARCHIVE}",
        "Re-run the trainer install as an upgrade (idempotency contract)": "${TRAINER_CHART_ARCHIVE}",
        "Install pinned mlflow chart with shipped values": "${MLFLOW_CHART_ARCHIVE}",
    }
    for step_name, archive in local_archives.items():
        run = by_name[step_name]["run"]
        assert archive in run, step_name
        assert "helm repo add" not in run, step_name
        assert "helm repo update" not in run, step_name
        assert "helm pull" not in run, step_name
        assert "for attempt in" not in run, step_name
        assert "retrying" not in run.lower(), step_name
        mutations = re.findall(r"^\s*(?:if ! )?helm (?:install|upgrade)\b", run, re.MULTILINE)
        assert len(mutations) <= 1, step_name

    install_helm_index = next(
        i for i, step in enumerate(steps) if step.get("name") == "Install Helm"
    )
    prefetch_index = next(
        i
        for i, step in enumerate(steps)
        if step.get("name") == "Prefetch pinned Kind charts with retry"
    )
    kind_index = next(
        i
        for i, step in enumerate(steps)
        if str(step.get("uses", "")).startswith("helm/kind-action")
    )
    assert install_helm_index < prefetch_index < kind_index


def test_kind_platform_addons_is_a_real_artifact_test_that_stays_fail_fast() -> None:
    """The platform add-ons job installs the pinned charts from local archives.

    Registry pulls retry; installs and every assertion stay single-shot. Every
    image a chart runs is preloaded into the node, with retry, before that
    chart's install: each preload renders the chart with the install's exact
    values and loads into the job's own cluster, so ``helm install --wait``
    never waits on a kubelet pull (ECR Public's anonymous throttle kept failing
    Argo CD's Redis that way). The chart values and post-Helm manifests come
    from the helpers the regional stack calls, Argo CD syncs this commit, the
    installer cleanup cascades the example Application inside the argocd
    namespace and leaves an AppProject elsewhere alone, and both dashboards are
    captured by the CLI's own screenshot code and uploaded even when a later
    step fails.
    """
    workflow = yaml.safe_load(_read(".github/workflows/integration-tests.yml"))
    job = workflow["jobs"]["integration-kind-platform-addons"]
    assert job["name"] == "integration:kind:platform-addons"
    assert job["env"]["GITOPS_REVISION"] == (
        "${{ github.event.pull_request.head.sha || github.sha }}"
    )
    assert "github.event.pull_request.head.repo.clone_url" in job["env"]["GITOPS_REPO_URL"]
    steps = job["steps"]
    by_name = {step.get("name"): step for step in steps if isinstance(step, dict)}
    prefetch = by_name["Prefetch the pinned platform add-on charts with retry"]["run"]
    assert "for attempt in 1 2 3 4" in prefetch
    assert "timeout 60s helm pull" in prefetch
    for chart, env_name in (
        ("argocd", "ARGOCD_CHART_ARCHIVE"),
        ("crossplane", "CROSSPLANE_CHART_ARCHIVE"),
        ("crossview", "CROSSVIEW_CHART_ARCHIVE"),
    ):
        assert f"pull_chart {chart} {env_name}" in prefetch
    for step_name, archive in (
        ("Install the pinned argo-cd chart with the shipped values", "${ARGOCD_CHART_ARCHIVE}"),
        (
            "Install the pinned crossplane and crossview charts with the shipped values",
            '"${!archive_var}"',
        ),
    ):
        run = by_name[step_name]["run"]
        assert archive in run, step_name
        assert "helm pull" not in run, step_name
        assert "helm repo" not in run, step_name
        assert "for attempt in" not in run, step_name
    render = by_name["Render the Argo CD chart values and post-Helm manifests like the stack"][
        "run"
    ]
    assert "argocd_chart_values" in render
    assert "compute_argocd_replacements" in render
    assert '"autoscaling": {"enabled": True' in render
    install = by_name["Install the pinned argo-cd chart with the shipped values"]["run"]
    assert '--values "${RUNNER_TEMP}/argocd-gco-values.json"' in install
    assert (
        "argocd-repo-server"
        in by_name["Prove the repo-server autoscaler owns the replica count"]["run"]
    )
    captures = {
        "Capture the Argo CD UI with the gco gitops screenshot code": (
            "gitops.capture_argocd_screenshot",
            "gitops.create_session_token",
        ),
        "Check and capture the Crossview dashboard with the gco crossplane code": (
            "crossplane.capture_dashboard_screenshot",
            "/api/health",
        ),
    }
    for step_name, fragments in captures.items():
        run = by_name[step_name]["run"]
        for fragment in fragments:
            assert fragment in run, (step_name, fragment)
        assert "build_port_forward_command" in run
    # The installer cleanup is limited to GCO's release namespace:
    # the survivor check covers argocd, and an AppProject in another namespace,
    # created first, keeps its finalizer and gets no deletion timestamp.
    cascade = by_name["Cascade the example Application through the installer cleanup"]["run"]
    foreign = cascade.index("namespace: gco-ci-foreign-argo")
    cleanup = cascade.index("handler._delete_chart_custom_resources(")
    untouched = cascade.index("'|gco-ci.example.com/foreign'")
    assert foreign < cleanup < untouched
    assert 'finalizers: ["gco-ci.example.com/foreign"]' in cascade
    assert 'if not message.endswith(" in namespace argocd"):' in cascade
    assert (
        "kubectl -n argocd get applications.argoproj.io,appprojects.argoproj.io -o name" in cascade
    )
    assert "appprojects.argoproj.io -A" not in cascade
    assert "kubectl delete namespace gco-ci-foreign-argo --wait=true" in cascade
    chromium = by_name["Install the headless Chromium the captures drive (with retry)"]["run"]
    assert "playwright install --with-deps --only-shell chromium" in chromium
    assert "for attempt in 1 2 3" in chromium
    assert by_name["Install project (renderers, Lambda helpers and the capture code)"]["run"] == (
        'pip install -c requirements-lock.txt -e ".[diagrams]"'
    )
    upload = by_name["Upload the dashboard captures"]
    assert upload["if"] == "always()"
    assert upload["uses"] == "./.github/actions/upload-artifact-with-retry"
    assert upload["with"]["name"] == "platform-addon-dashboards"
    order = [step.get("name") for step in steps]
    assert (
        order.index("Install the pinned argo-cd chart with the shipped values")
        < order.index("Prove the repo-server autoscaler owns the replica count")
        < order.index("Sync the GitOps fixture from this commit")
        < order.index("Capture the Argo CD UI with the gco gitops screenshot code")
        < order.index("Cascade the example Application through the installer cleanup")
        < order.index("Compose the example BatchJob")
        < order.index("Check and capture the Crossview dashboard with the gco crossplane code")
        < order.index("Tear Crossplane down the way the stack does")
        < order.index("Upload the dashboard captures")
    )

    kind_step = next(
        step for step in steps if str(step.get("uses", "")).startswith("helm/kind-action")
    )
    cluster = kind_step["with"]["cluster_name"]
    assert cluster == "gco-platform-addons"
    render_name = "Render the Argo CD chart values and post-Helm manifests like the stack"
    argocd_preload = "Preload the images the argo-cd chart runs into kind (with retry)"
    # The argo-cd preload renders with the stack's override, so it follows that render.
    assert order.index(render_name) < order.index(argocd_preload)
    values_flags = re.compile(r'--values "[^"]+"')
    for preload_name, install_name, template in (
        (
            argocd_preload,
            "Install the pinned argo-cd chart with the shipped values",
            'helm template argocd "${ARGOCD_CHART_ARCHIVE}"',
        ),
        (
            "Preload the images the crossplane and crossview charts run into kind (with retry)",
            "Install the pinned crossplane and crossview charts with the shipped values",
            'helm template "${chart}" "${!archive_var}"',
        ),
    ):
        preload_run = by_name[preload_name]["run"]
        install_run = by_name[install_name]["run"]
        assert steps.index(kind_step) < order.index(preload_name) < order.index(install_name)
        assert template in preload_run, preload_name
        # The render is the install's: the same values files, in the same order.
        assert values_flags.findall(preload_run) == values_flags.findall(install_run), preload_name
        assert values_flags.findall(install_run), install_name
        assert (
            f"python3 .github/scripts/preload_kind_images.py --cluster {cluster}" in preload_run
        ), preload_name
        assert not re.search(r"\bhelm (?:install|upgrade)\b", preload_run), preload_name
        # The retry lives in the preload; the install it precedes stays single-shot.
        assert len(re.findall(r"^\s*helm install\b", install_run, re.MULTILINE)) == 1, install_name
        assert "retry" not in install_run.lower(), install_name
        assert "helm upgrade" not in install_run, install_name
    assert (
        "for chart in crossplane crossview; do"
        in by_name[
            "Preload the images the crossplane and crossview charts run into kind (with retry)"
        ]["run"]
    )


def test_kind_cluster_e2e_dry_runs_the_inference_deployments_the_monitor_renders() -> None:
    """The rendered inference Deployments must meet a real apiserver before a live deploy.

    The step has to use the production renderer (not a hand-written manifest),
    cover the renderer's branches (vLLM default, SGLang default, SGLang with
    operator-supplied launcher flags), submit with ``--dry-run=server`` so the
    admission chain runs without persisting anything, and require all three to
    be accepted. It must run once the shipped namespaces exist and before the
    namespace picks up its ResourceQuota, so a rejection is the renderer's.
    """
    workflow = yaml.safe_load(_read(".github/workflows/integration-tests.yml"))
    steps = workflow["jobs"]["integration-kind-cluster-e2e"]["steps"]
    order = [step.get("name") or step.get("uses") for step in steps]
    name = "Server-side dry-run the inference Deployments the monitor renders"
    run = next(step["run"] for step in steps if step.get("name") == name)

    assert "from gco.services.inference_monitor import InferenceMonitor" in run
    assert "monitor._build_inference_deployment_object(" in run
    assert '"framework": "vllm"' in run
    assert run.count('"framework": "sglang"') == 2
    assert '"--attention-backend", "triton", "--disable-cuda-graph"' in run
    assert '"node_selector": {' in run
    assert 'assert container["command"] == ["python3", "-m", "sglang.launch_server"]' in run
    # Every model pod carries the endpoint-tls-proxy sidecar: containers are
    # picked by name (never by position), and each render must front the
    # model's own port on 8443 with the gco-inference wildcard leaf.
    assert '(sidecar,) = [c for c in pod["containers"] if c["name"] == "endpoint-tls-proxy"]' in run
    assert (
        '(container,) = [c for c in pod["containers"] if c["name"] != "endpoint-tls-proxy"]' in run
    )
    assert '["containers"][0]' not in run
    assert '{"containerPort": 8443, "name": "https", "protocol": "TCP"}' in run
    assert 'sidecar_env["TLS_PROXY_UPSTREAM_PORT"] == str(spec["port"])' in run
    assert '"gco-inference-tls" in {' in run
    assert "kubectl apply --dry-run=server -f" in run
    assert "kubectl -n gco-inference get serviceaccount gco-service-account" in run
    assert """test "$(grep -c 'created (server dry run)' """ in run
    assert '= "3"' in run
    assert order.index("Apply namespaces + RBAC") < order.index(name)
    assert order.index(name) < order.index("Apply ResourceQuotas and LimitRanges")


def test_kind_cluster_e2e_dry_runs_the_model_cache_cleanup_jobs_the_monitor_renders() -> None:
    """The model cache cleanup Job must meet a real apiserver before a live deletion runs it.

    The step renders the Job with the monitor's own function and directory
    choice (not a hand-written manifest), for the longest endpoint name, so
    the apiserver checks the 63-character Job name it copies into the pod
    template's ``batch.kubernetes.io/job-name`` label, and for an endpoint
    with a canary, whose directory the Job removes too. It asserts on the body
    what only pod admission on EKS would meet (the restricted security
    context, the literal argv, the pinned image, the shipped claim), waits for
    the default ServiceAccount the Job's pods run as, and requires both
    server-side dry runs to be accepted, after the shipped namespaces exist
    and before the ResourceQuotas land.
    """
    workflow = yaml.safe_load(_read(".github/workflows/integration-tests.yml"))
    steps = workflow["jobs"]["integration-kind-cluster-e2e"]["steps"]
    order = [step.get("name") or step.get("uses") for step in steps]
    name = "Server-side dry-run the model cache cleanup Jobs the monitor renders"
    run = next(step["run"] for step in steps if step.get("name") == name)

    assert run.startswith("set -euo pipefail\n")
    assert "monitor._model_cache_cleanup_job(name, " in run
    assert "directories = _model_cache_directories(name, ())" in run
    assert "monitor._active_authority = ReconcileAuthority(" in run
    assert "[:ENDPOINT_NAME_MAX_LENGTH]" in run
    assert 'assert len(documents[0]["metadata"]["name"]) == 63' in run
    assert 'f"/models/{name}-canary"' in run
    assert 'container["args"] == ["-rf", "--", *directories]' in run
    assert 'container["image"] == AWS_CLI_IMAGE' in run
    assert '"serviceAccountName" not in pod' in run
    assert 'pod["automountServiceAccountToken"] is False' in run
    assert '"runAsNonRoot": True, "runAsUser": 1000, "runAsGroup": 1000,' in run
    assert '"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,' in run
    assert "20-storage-efs.yaml" in run
    assert 'volume["persistentVolumeClaim"]["claimName"] == claim' in run
    assert "kubectl -n gco-inference wait --for=create serviceaccount/default" in run
    assert "kubectl apply --dry-run=server -f" in run
    assert """test "$(grep -c 'created (server dry run)' """ in run
    assert run.rstrip().endswith('= "2"')
    deployments = "Server-side dry-run the inference Deployments the monitor renders"
    assert order.index(deployments) + 1 == order.index(name)
    assert order.index("Apply namespaces + RBAC") < order.index(name)
    assert order.index(name) < order.index("Apply ResourceQuotas and LimitRanges")


def test_kind_cluster_e2e_model_cache_job_render_runs_offline() -> None:
    """The step's inline Python runs as written against this checkout and prints both Jobs.

    It never reaches a cluster, so the test runs it as CI does (``python3 -``
    from the repository root) and checks the YAML it prints.
    """
    workflow = yaml.safe_load(_read(".github/workflows/integration-tests.yml"))
    steps = workflow["jobs"]["integration-kind-cluster-e2e"]["steps"]
    name = "Server-side dry-run the model cache cleanup Jobs the monitor renders"
    run = next(step["run"] for step in steps if step.get("name") == name)
    script = run.split("<<'PY'", 1)[1].split("\nPY\n", 1)[0].split("\n", 1)[1]

    result = subprocess.run(
        [sys.executable, "-"],
        input=script,
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
        timeout=120,
    )

    assert result.returncode == 0, result.stderr
    jobs = list(yaml.safe_load_all(result.stdout))
    assert [job["kind"] for job in jobs] == ["Job", "Job"]
    assert [len(job["metadata"]["name"]) for job in jobs] == [63, len("ci-chat-rmcache")]
    assert {job["metadata"]["namespace"] for job in jobs} == {"gco-inference"}
    assert jobs[1]["spec"]["template"]["spec"]["containers"][0]["args"] == [
        "-rf",
        "--",
        "/models/ci-chat",
        "/models/ci-chat-canary",
    ]


def test_kind_cluster_e2e_proves_the_gco_jobs_gpu_cap_with_extended_resource_toleration() -> None:
    """04-resource-quotas.yaml in an API server that runs ExtendedResourceToleration.

    Regression: the gco-jobs LimitRange defaulted every container to
    ``nvidia.com/gpu: 0``, which ExtendedResourceToleration (on in EKS, off in a
    stock kube-apiserver) turned into a toleration of the GPU node taint, so
    CPU-only Jobs ran on GPU nodes. kind never showed it: the plugin was off and
    the step expected the zero defaults. The kind config now enables the plugin,
    and the step proves, once a dry run shows the policy enforced, that the GPU
    cap policy refuses a pod over the substituted cap (4) with its own message
    and admits one at it, which carries the toleration (so the plugin is on);
    then that a defaulted CPU-only pod gets CPU and memory defaults and no GPU
    toleration. tests/test_resource_quota_manifest.py evaluates the policy
    offline; the message the step greps for is the one it renders.
    """
    from tests.test_resource_quota_manifest import _container, _pod, _review

    kind_config = yaml.safe_load(_read(".github/kind/kind-calico.yaml"))
    (patch,) = kind_config["kubeadmConfigPatches"]
    cluster_configuration = yaml.safe_load(patch)
    assert cluster_configuration["kind"] == "ClusterConfiguration"
    assert cluster_configuration["apiServer"]["extraArgs"] == {
        "enable-admission-plugins": "NodeRestriction,ExtendedResourceToleration"
    }

    workflow = yaml.safe_load(_read(".github/workflows/integration-tests.yml"))
    steps = workflow["jobs"]["integration-kind-cluster-e2e"]["steps"]
    kind_step = next(
        step for step in steps if str(step.get("uses", "")).startswith("helm/kind-action")
    )
    assert kind_step["with"]["config"] == ".github/kind/kind-calico.yaml"
    run = next(
        step["run"] for step in steps if step.get("name") == "Apply ResourceQuotas and LimitRanges"
    )

    assert "-e 's|{{LIMIT_MAX_GPU}}|4|g'" in run
    assert "policy=\"ValidatingAdmissionPolicy 'gco-jobs-container-gpu-limit'\"" in run
    (denied,) = re.findall(r'denied="([^"]+)"', run)
    (message,) = _review(_pod(_container(limits={"nvidia.com/gpu": "5"})), cap="4")
    assert message.startswith(denied)
    checks = [
        "kubectl get validatingadmissionpolicy gco-jobs-container-gpu-limit",
        "kubectl get validatingadmissionpolicybinding gco-jobs-container-gpu-limit",
        "for gpus in 5 4; do",
        'nvidia.com/gpu: "${gpus}"',
        'kubectl create --dry-run=server -f "${work}/pod-5.yaml"',
        'echo "::error::the API server never enforced gco-jobs-container-gpu-limit"',
        'if ! grep -qF "${denied}" "${work}/over.err"; then',
        'kubectl create --dry-run=server -o json -f "${work}/pod-4.yaml"',
        'gpu = {"key": "nvidia.com/gpu", "operator": "Exists", "effect": "NoSchedule"}',
        "kubectl -n gco-jobs run limitrange-default-probe",
        '"limits": {"cpu": "1", "memory": "4Gi"},',
        '"requests": {"cpu": "100m", "memory": "256Mi"},',
        'if t.get("key") == "nvidia.com/gpu"]',
    ]
    positions = [run.index(fragment) for fragment in checks]
    assert positions == sorted(positions)
    # The old defaults are gone from the expectation as well as the manifest.
    assert '"nvidia.com/gpu": "0"' not in run


def test_kind_cluster_e2e_runs_the_platform_on_internal_ca_tls() -> None:
    """cluster-e2e issues every platform leaf from one CA and proves the TLS-only posture.

    Each Secret the platform pods mount gets a leaf carrying the dnsNames of
    the shipped Certificate of the same name plus the ``ca.crt`` key the pods
    project as their clients' only trust anchor (without it they never leave
    ContainerCreating). The render gives tracing an explicit value and lets
    only listed opaque tokens fall back to a stub; the inference proxy then
    verifies its own sidecar through ``gco.services.internal_tls``; and the
    NetworkPolicy probes cover the TLS-only ports (inference-monitor metrics
    on 9443 not 9090; model pods on 8443 from the proxy only).
    """
    workflow = yaml.safe_load(_read(".github/workflows/integration-tests.yml"))
    steps = workflow["jobs"]["integration-kind-cluster-e2e"]["steps"]
    order = [step.get("name") or step.get("uses") for step in steps]
    by_name = {step.get("name"): step for step in steps if isinstance(step, dict)}

    seed_name = "Seed the platform TLS Secrets from a CI internal CA"
    seed = by_name[seed_name]["run"]
    for secret in (
        "health-monitor-tls",
        "manifest-processor-tls",
        "inference-proxy-tls",
        "inference-monitor-tls",
        "cost-monitor-tls",
    ):
        assert secret in seed, secret
    for fragment in (
        '"post-helm-api-workload-certificates.yaml"',
        '"post-helm-cost-monitoring-tls.yaml"',
        '("ClusterIssuer", "gco-internal-ca")',
        '",".join(certificate["spec"]["dnsNames"])',
        "basicConstraints = critical, CA:TRUE",
        "subjectKeyIdentifier = hash",
        "authorityKeyIdentifier = keyid",
        "openssl verify -x509_strict -purpose sslserver",
        "--type=kubernetes.io/tls",
        '--from-file=ca.crt="${ca_dir}/ca.crt"',
    ):
        assert fragment in seed, fragment
    # `kubectl create secret tls` has no ca.crt; the self-signed leaf is gone.
    assert "create secret tls" not in seed
    assert order.index("Apply namespaces + RBAC") < order.index(seed_name)
    assert order.index(seed_name) < order.index("Render and apply deployments")

    render = by_name["Render and apply deployments"]["run"]
    assert '"{{TRACING_ENABLED}}": "false"' in render
    assert '"{{TRACING_SAMPLE_RATIO}}": "0.05"' in render
    assert "opaque = {" in render
    assert 'raise SystemExit(f"{name}: no CI value for {sorted(leftover)}")' in render

    verify_name = "Verify the internal CA chain through the services' own trust code"
    verify = by_name[verify_name]["run"]
    assert "kubectl -n gco-system exec deploy/inference-proxy -c inference-proxy --" in verify
    assert "from gco.services.internal_tls import" in verify
    assert 'get_healthz("inference-proxy.gco-system.svc.cluster.local")' in verify
    assert "except ssl.SSLCertVerificationError" in verify
    # The sidecar's key exchange: a client limited to the hybrid group
    # connects, and one limited to a group the sidecar refuses does not.
    assert 'env={**os.environ, "OPENSSL_CONF": cnf}' in verify
    assert 'hybrid = handshake_with_only("X25519MLKEM768")' in verify
    assert 'refused = handshake_with_only("ffdhe8192")' in verify
    assert '"do_handshake" in refused.stderr and "ssl.SSL" in refused.stderr' in verify
    assert (
        order.index("Wait for inference proxy TLS rollout")
        < order.index(verify_name)
        < order.index("Verify inference proxy HPA is actively computing replicas")
    )

    netpol = by_name["Verify NetworkPolicy enforcement (allowed and denied paths)"]["run"]
    assert (
        "start_target gco-system netpol-target-metrics app=inference-monitor,project=gco 9443 9090"
        in netpol
    )
    assert 'app=netpol-probe-client "$metrics_ip" 9443 reachable' in netpol
    assert 'app=netpol-probe-client "$metrics_ip" 9090 blocked' in netpol
    assert (
        "start_target gco-inference netpol-target-model app=netpol-model,gco.io/type=inference "
        "8443 8000" in netpol
    )
    assert 'app=inference-proxy,gco.aws/ci-only=true "$model_ip" 8443 reachable' in netpol
    assert 'app=inference-proxy,gco.aws/ci-only=true "$model_ip" 8000 blocked' in netpol
    foreign = 'netpol-test-model-foreign app=netpol-probe-client "$model_ip" 8443 blocked'
    assert f"probe default {foreign}" in netpol
    # A gco-inference pod without the model label is refused by the
    # namespace's default-deny ingress.
    assert "start_target gco-inference netpol-target-tenant app=netpol-tenant 8080" in netpol
    tenant = 'netpol-test-inference-tenant app=netpol-probe-client "$tenant_ip" 8080 blocked'
    assert f"probe default {tenant}" in netpol


def test_kind_cost_pipeline_runs_the_real_monitor_against_the_pinned_charts() -> None:
    """The cost-pipeline job must stay a real-artifact test, fail-fast on mutation.

    Same prefetch/local-archive contract as examples-smoke (registry retries
    only on the read-only ``helm pull``; every install consumes one local
    archive once), plus the properties that make the job worth having: the
    chart identities come from ``charts.yaml`` through ``--emit-ref`` /
    ``--emit-values`` (never a literal version), the cost monitor is the
    ``cost-monitor:ci`` image built from the shipped Dockerfile and rendered
    from the shipped ``34-cost-monitor.yaml`` with the production
    ``OPENCOST_BASE_URL`` untouched, the S3 stand-in is the digest-pinned
    Floci emulator, the monitor's real data probe and report API are what is
    asserted, and the Parquet columns are checked against
    ``ALLOCATION_REPORT_FIELDS`` inside the monitor's own container.
    """
    workflow = yaml.safe_load(_read(".github/workflows/integration-tests.yml"))
    job = workflow["jobs"]["integration-kind-cost-pipeline"]
    assert job["name"] == "integration:kind:cost-pipeline"
    assert job["timeout-minutes"] >= 45
    assert job["env"]["CI_S3_EMULATOR_IMAGE"].startswith("floci/floci:")
    steps = job["steps"]
    by_name = {step.get("name"): step for step in steps if isinstance(step, dict)}

    prefetch = by_name["Prefetch pinned Kind charts with retry"]["run"]
    assert "for attempt in 1 2 3 4" in prefetch
    assert "timeout 60s helm pull" in prefetch
    assert 'echo "${env_name}=${archive}" >> "${GITHUB_ENV}"' in prefetch
    for chart, env_name in (
        ("kube-prometheus-stack", "KPS_CHART_ARCHIVE"),
        ("opencost", "OPENCOST_CHART_ARCHIVE"),
    ):
        assert f"pull_chart {chart} {env_name}" in prefetch

    local_archives = {
        "Install pinned kube-prometheus-stack with shipped values": (
            "kube-prometheus-stack",
            "${KPS_CHART_ARCHIVE}",
        ),
        "Install pinned OpenCost with shipped values": ("opencost", "${OPENCOST_CHART_ARCHIVE}"),
    }
    for step_name, (chart, archive) in local_archives.items():
        run = by_name[step_name]["run"]
        assert archive in run, step_name
        assert f"--emit-ref {chart}" in run, step_name
        assert f"--emit-values {chart}" in run, step_name
        assert "helm repo add" not in run, step_name
        assert "helm repo update" not in run, step_name
        assert "helm pull" not in run, step_name
        assert "for attempt in" not in run, step_name
        assert "retrying" not in run.lower(), step_name
        mutations = re.findall(r"^\s*(?:if ! )?helm (?:install|upgrade)\b", run, re.MULTILINE)
        assert len(mutations) == 1, step_name
    # The deploy-time overlay mirrors the regional stack's injected values;
    # the CI-only omissions are named where they are set.
    kps = by_name["Install pinned kube-prometheus-stack with shipped values"]["run"]
    assert '["context"]["cluster_observability"]' in kps
    assert '"storageClassName": storage_class' in kps
    assert 'storage_class = "gco-observability-gp3"' in kps
    assert "rollout status statefulset/prometheus-kube-prometheus-stack-prometheus" in kps
    opencost = by_name["Install pinned OpenCost with shipped values"]["run"]
    # The deploy-time values are the stack's own output, not a copy: the two
    # functions are executed from the stack source with the loaded image.
    assert 'source = Path("gco/stacks/regional/helm_values.py")' in opencost
    assert 'node.name == "HelmValuesMixin"' in opencost
    assert 'node.name == "_chart_tls_proxy_sidecar"' in opencost
    assert 'node.name == "_opencost_chart_values"' in opencost
    assert 'cost_monitor_image=SimpleNamespace(image_uri="cost-monitor:ci")' in opencost
    assert 'cluster=SimpleNamespace(cluster_name=os.environ["CI_CLUSTER_ID"])' in opencost
    assert 'sidecar["name"] == "opencost-tls-proxy"' in opencost
    assert "python3 - <<'PY' > \"${RUNNER_TEMP}/opencost-ci-overlay.yaml\"" in opencost
    # ...and no hand-written overlay beside it.
    assert 'defaultClusterId: "${CI_CLUSTER_ID}"' not in opencost
    # The sidecar made it into the chart pod on the Service's named port,
    # from an optional Secret volume that must not exist yet (the keypair
    # wait is exercised), and the pod wears the selector labels the
    # opencost-tls Service and allow-cost-monitor-to-opencost select.
    assert 'containers[?(@.name=="opencost-tls-proxy")].ports[?(@.name=="https")]' in opencost
    assert 'volumes[?(@.name=="gco-tls")].secret.optional}\')" = "true"' in opencost
    assert "get secret opencost-tls" in opencost
    assert "-l app.kubernetes.io/name=opencost,app.kubernetes.io/instance=opencost" in opencost
    # The chart's plaintext Service stays for the ServiceMonitor the shipped
    # values enable (Prometheus scrapes 9003 in-namespace; nothing else may).
    assert '= "9003"' in opencost
    assert "get servicemonitor opencost" in opencost
    # kind has no cloud provider: the fallback price sheet needs a writable
    # /var/configs, supplied as a scratch volume INTO the shipped read-only
    # root — which the step must prove survived the overlay. Helm replaces
    # lists, so it joins the stack's extraVolumes instead of replacing them.
    assert '{"name": "pricing-configs", "mountPath": "/var/configs"}' in opencost
    assert 'values["extraVolumes"].append({"name": "pricing-configs", "emptyDir": {}})' in opencost
    assert 'securityContext.readOnlyRootFilesystem}\')" = "true"' in opencost

    # No cert-manager here: the post-Helm cost TLS file is rendered like the
    # applier renders it, its Service applied as shipped, and its two
    # Certificates issued by a CI CA with their own names — both Secrets
    # carrying ca.crt from the one CA — before the monitor rolls out.
    tls = by_name["Apply the post-Helm cost TLS objects with a CI internal CA"]["run"]
    assert "post-helm-cost-monitoring-tls.yaml" in tls
    assert 'text.replace("{{COST_MONITORING_ENABLED}}", "true")' in tls
    assert "unsubstituted token(s) remain" in tls
    assert '[("gco-system", "cost-monitor-tls"), ("monitoring", "opencost-tls")]' in tls
    assert '("Service", "opencost-tls")' in tls
    assert '("ClusterIssuer", "gco-internal-ca")' in tls
    assert "openssl verify -x509_strict -purpose sslserver" in tls
    assert "--type=kubernetes.io/tls" in tls
    assert '--from-file=ca.crt="${ca_dir}/ca.crt"' in tls
    assert 'echo "COST_PIPELINE_CA_FILE=${ca_dir}/ca.crt" >> "${GITHUB_ENV}"' in tls
    assert "kubernetes.io/service-name=opencost-tls" in tls
    assert 'internal_ssl_context("/var/run/gco/tls/ca.crt")' in tls
    assert "exec deploy/opencost -c opencost-tls-proxy" in tls
    assert "helm " not in tls

    build = by_name["Build cost-monitor image"]
    assert build["with"]["file"] == "service_images/Dockerfile.service"
    assert build["with"]["target"] == "cost-monitor"
    assert build["with"]["build-args"] == "SERVICE=cost-monitor"
    assert build["with"]["tags"] == "cost-monitor:ci"
    render = by_name["Render and apply the cost monitor"]["run"]
    assert "34-cost-monitor.yaml" in render
    assert '"{{COST_MONITOR_IMAGE}}": "cost-monitor:ci"' in render
    assert 'irsa = {"AWS_ROLE_ARN", "AWS_WEB_IDENTITY_TOKEN_FILE"}' in render
    assert '{"name": "COST_REPORT_BUCKET", "value": os.environ["COST_REPORT_BUCKET"]}' in render
    assert '"value": f"http://{s3_ip}:4566"' in render  # ClusterIP: path-style S3 addressing
    # The production OpenCost URL is asserted present, never injected: the
    # render adds emulator credentials and the bucket, nothing OpenCost-side.
    assert '{"name": "OPENCOST_BASE_URL"' not in render
    assert '>= {"OPENCOST_BASE_URL"' in render
    assert "networkpolicy allow-cost-monitor-to-opencost" in render
    assert "ci-allow-s3-emulator-egress" in render
    # Two containers now: picked by name, both on the loaded image, tracing
    # given its CI value, and only the listed opaque tokens stubbed.
    assert '(container,) = [c for c in containers if c["name"] == "cost-monitor"]' in render
    assert '(container,) = deployment["spec"]["template"]["spec"]["containers"]' not in render
    assert 'pod_container["imagePullPolicy"] = "Never"' in render
    assert '"{{TRACING_ENABLED}}": "false"' in render
    assert '"{{TRACING_SAMPLE_RATIO}}": "0.05"' in render
    assert "34-cost-monitor.yaml: no CI value for" in render
    assert 'get service cost-monitor -o jsonpath=\'{.spec.ports[*].port}\')" = "8443"' in render

    # The monitor's API is read over verified HTTPS through its TLS sidecar
    # (the manifest processor's hop), never its loopback-bound plaintext port.
    status = by_name["Wait for the cost monitor to see OpenCost returning data"]["run"]
    assert "/internal/status" in status
    assert 'status["opencost_returning_data"]' in status
    assert 'status["opencost_healthy"]' in status
    report = by_name["Generate an ad-hoc report and verify the Parquet object end to end"]["run"]
    for run in (status, report):
        assert "port-forward svc/cost-monitor 18443:8443" in run
        assert '--cacert "${COST_PIPELINE_CA_FILE}" --resolve "${api}:127.0.0.1"' in run
        assert 'api="cost-monitor.gco-system.svc.cluster.local:18443"' in run
        assert '"https://${api}/internal/' in run
        assert "18080" not in run
    assert "/internal/reports" in report
    assert "from gco.services.cost_monitor import ALLOCATION_REPORT_FIELDS" in report
    assert "table.column_names == list(ALLOCATION_REPORT_FIELDS)" in report
    assert "kubectl -n gco-system exec deploy/cost-monitor -c cost-monitor --" in report
    assert "aws s3api head-object" in report
    summary = by_name["Summary"]["run"]
    assert "exec deploy/cost-monitor -c cost-monitor --" in summary
    prometheus = by_name["Verify Prometheus scrapes the pinned OpenCost"]["run"]
    assert "node_total_hourly_cost" in prometheus
    # One probe command (a TLS client, so the loaded cost-monitor image), five
    # verdicts: the monitor reaches only OpenCost's TLS front door, only the
    # manifest processor reaches the monitor, and neither plaintext port nor
    # an unlisted peer gets through.
    netpol_name = "Verify the cost pipeline's NetworkPolicies admit only its TLS hops"
    netpol = by_name[netpol_name]["run"]
    assert netpol.count("--image=cost-monitor:ci") == 1
    assert "--image-pull-policy=Never" in netpol
    assert len(re.findall(r"kubectl (?:-n \S+ )?run ", netpol)) == 1
    assert "busybox" not in netpol
    assert "ssl.create_default_context(cadata=" in netpol
    assert "except TimeoutError:" in netpol
    for probe in (
        'probe gco-system netpol-probe-cost-monitor app=cost-monitor,project=gco "${opencost_tls}" 9443 reachable',
        "probe gco-system netpol-probe-plaintext app=cost-monitor,project=gco \\\n"
        "  opencost.monitoring.svc.cluster.local 9003 blocked",
        'probe gco-system netpol-probe-unlabelled app=netpol-probe "${opencost_tls}" 9443 blocked',
        "probe gco-system netpol-probe-manifest-processor app=manifest-processor,gco.aws/ci-only=true \\\n"
        '  "${cost_monitor}" 8443 reachable',
        'probe default netpol-probe-foreign app=netpol-probe "${cost_monitor}" 8443 blocked',
    ):
        assert probe in netpol, probe
    # busybox is no longer part of this job, so it is neither pulled nor loaded.
    assert "busybox" not in yaml.safe_dump(job)

    order = [step.get("name") or step.get("uses") for step in steps]
    kind_index = next(
        i
        for i, step in enumerate(steps)
        if str(step.get("uses", "")).startswith("helm/kind-action")
    )
    assert (
        order.index("Install Helm")
        < order.index("Prefetch pinned Kind charts with retry")
        < kind_index
    )
    assert (
        order.index("Apply the shipped NetworkPolicies (Calico-enforced)")
        < order.index("Install pinned kube-prometheus-stack with shipped values")
        < order.index("Install pinned OpenCost with shipped values")
        < order.index("Apply the post-Helm cost TLS objects with a CI internal CA")
        < order.index("Render and apply the cost monitor")
        < order.index("Verify Prometheus scrapes the pinned OpenCost")
        < order.index("Wait for the cost monitor to see OpenCost returning data")
        < order.index("Generate an ad-hoc report and verify the Parquet object end to end")
        < order.index(netpol_name)
    )
    # cost-monitor:ci is on the node before anything runs it: the OpenCost
    # pod's TLS sidecar, the monitor itself, and the NetworkPolicy probes.
    assert order.index("Load the cost-monitor image into kind") < order.index(
        "Install pinned OpenCost with shipped values"
    )


def test_kind_examples_smoke_issues_the_shipped_internal_pki() -> None:
    """The shipped gco-internal-ca chain meets the pinned cert-manager in examples-smoke.

    It is the one kind job that already installs cert-manager, and the trainer
    install before the step proves the webhook answers. The step applies the
    issuance fence and then the PKI manifest, both unrendered (neither carries
    a placeholder), waits for both ClusterIssuers and the CA Certificate, and
    for every leaf requires Ready, ``ca.crt`` equal to the CA's certificate,
    and a strict X.509 verification for the name clients dial.

    Then, once a dry run shows the fence enforced, it proves the fence in the
    real API server: a tenant Certificate from gco-internal-ca is refused with
    the policy's message, widening gco-inference-tls is refused, a
    CertificateRequest from a non-cert-manager user in system:masters is
    refused, a tenant's own Issuer still issues, and cert-manager still
    re-issues a listed leaf that verifies against the CA. Every refusal fails
    the step if the API server admits it instead.
    tests/test_internal_tls_manifests.py evaluates the same probes against the
    policy's CEL. ValidatingAdmissionPolicy v1 needs Kubernetes 1.30 or later.
    """
    workflow = yaml.safe_load(_read(".github/workflows/integration-tests.yml"))
    steps = workflow["jobs"]["integration-kind-examples-smoke"]["steps"]
    order = [step.get("name") for step in steps]
    name = "Issue the shipped internal PKI with the pinned cert-manager"
    run = next(step["run"] for step in steps if step.get("name") == name)

    assert "manifests/08-internal-ca-issuance.yaml" in run
    assert "manifests/09-tenant-write-fence.yaml" in run
    assert "manifests/post-helm-api-workload-certificates.yaml" in run
    # Both fences are in before cert-manager issues anything, so it issues
    # gco-inference-tls, which only it may write, under the write fence.
    assert (
        run.index('kubectl apply -f "${fence_manifest}"')
        < run.index('kubectl apply -f "${write_fence_manifest}"')
        < run.index('kubectl apply -f "${manifest}"')
        < run.index('done 3< "${pki}/leaves.txt"')
    )
    fence_checks = [
        'kubectl apply --dry-run=server -f "${fence}/tenant-leaf.yaml"',
        'if kubectl apply -f "${fence}/tenant-leaf.yaml"',
        "grep -qF \"ValidatingAdmissionPolicy 'gco-internal-ca-issuance'\"",
        'grep -qF "${denied}" "${fence}/tenant-leaf.err"',
        "patch certificate gco-inference-tls --dry-run=server",
        'grep -qF "may carry only its own DNS names"',
        "if kubectl create --as=gco-ci-tenant --as-group=system:masters",
        'grep -qF "accepts requests only from cert-manager"',
        'kubectl apply -f "${fence}/tenant-own-issuer.yaml"',
        "wait --for=condition=Ready certificate/gco-ci-tenant-own-issuer",
        "kubectl -n gco-system delete secret health-monitor-tls",
        "-verify_hostname health-monitor.gco-system.svc.cluster.local",
        "kubectl -n gco-jobs delete certificate gco-ci-tenant-own-issuer",
        "kubectl -n gco-jobs delete issuer gco-internal-ca",
    ]
    positions = [run.index(fragment) for fragment in fence_checks]
    assert positions == sorted(positions)
    assert run.index('done 3< "${pki}/leaves.txt"') < positions[0]
    assert 'denied="the ClusterIssuer gco-internal-ca signs only the GCO platform leaves"' in run
    # Tag AND digest: kind re-pushes the same version tag for every kind
    # release, so a tag-only pin names a different image after each one.
    node_image = re.fullmatch(
        r"kindest/node:v1\.(\d+)\.\d+@sha256:[0-9a-f]{64}", workflow["env"]["KIND_NODE_IMAGE"]
    )
    assert node_image is not None and int(node_image.group(1)) >= 30
    for wait in (
        "kubectl wait --for=condition=Ready clusterissuer/gco-internal-ca-bootstrap",
        "kubectl -n cert-manager wait --for=condition=Ready certificate/gco-internal-ca",
        "kubectl wait --for=condition=Ready clusterissuer/gco-internal-ca --timeout",
        'wait --for=condition=Ready "certificate/${certificate}"',
    ):
        assert wait in run, wait
    assert "-fingerprint -sha256" in run
    assert "openssl verify -x509_strict -purpose sslserver" in run
    assert 'doc["spec"].get("isCA")' in run
    assert (
        order.index("Install pinned cert-manager (the trainer chart's cert dependency)")
        < order.index("Re-run the trainer install as an upgrade (idempotency contract)")
        < order.index(name)
    )


def test_kind_examples_smoke_proves_the_tenant_write_fence() -> None:
    """09-tenant-write-fence.yaml, probed in a real API server right after the PKI.

    Once a dry run shows the policy enforced, an identity in system:masters
    (so RBAC stops nothing) that is not the inference monitor is refused, with
    the policy's own messages: writing gco-inference-tls (the monitor too is
    refused that), creating a monitor-labelled ConfigMap, rewriting or
    unlabelling a monitor ConfigMap, changing or removing its gco.io/endpoint
    and project labels and setting them again once the monitor has removed
    them, recreating a deleted pod program without the label, changing or
    restarting a monitor Deployment's pod template, creating the shared
    mooncake-master, and forging a lifecycle id. In between, the same identity
    labels, annotates, deletes and scales those objects and the monitor's
    ServiceAccount writes them (both labels included), all admitted. The probe
    Deployment has zero replicas, so the job pulls nothing for it.
    tests/test_tenant_write_fence.py evaluates the same rules offline.
    """
    workflow = yaml.safe_load(_read(".github/workflows/integration-tests.yml"))
    steps = workflow["jobs"]["integration-kind-examples-smoke"]["steps"]
    order = [step.get("name") for step in steps]
    name = "Prove the tenant write fence in the real API server"
    assert (
        order.index(name)
        == order.index("Issue the shipped internal PKI with the pinned cert-manager") + 1
    )
    run = next(step["run"] for step in steps if step.get("name") == name)

    assert "policy=\"ValidatingAdmissionPolicy 'gco-tenant-write-fence'\"" in run
    assert "--as=gco-ci-tenant --as-group=system:masters" in run
    assert (
        "--as=system:serviceaccount:gco-system:gco-inference-monitor-sa --as-group=system:masters"
        in run
    )
    probes = [
        'kubectl "${tenant[@]}" create --dry-run=server -f "${work}/labelled.json"',
        'echo "::error::the API server never enforced gco-tenant-write-fence"',
        'refused "a tenant replacing the ca.crt of gco-inference-tls"',
        'refused "the inference monitor writing gco-inference-tls"',
        'refused "a tenant creating a monitor-labelled ConfigMap"',
        'kubectl "${monitor[@]}" create -f "${work}/program.json"',
        'refused "a tenant rewriting a monitor ConfigMap"',
        'refused "a tenant unlabelling a monitor ConfigMap"',
        'refused "a tenant relabelling a monitor ConfigMap for another endpoint"',
        'refused "a tenant removing a monitor ConfigMap\'s endpoint label"',
        'refused "a tenant changing a monitor ConfigMap\'s project label"',
        'refused "a tenant removing a monitor ConfigMap\'s project label"',
        "label configmap gco-ci-fence-tls-proxy gco.io/endpoint- project-",
        'refused "a tenant setting a monitor ConfigMap\'s endpoint label"',
        'refused "a tenant setting a monitor ConfigMap\'s project label"',
        "gco.io/endpoint=gco-ci-fence project=gco",
        "label configmap gco-ci-fence-tls-proxy gco-ci/note=admitted",
        "annotate configmap gco-ci-fence-tls-proxy gco-ci/note=admitted",
        "delete configmap gco-ci-fence-tls-proxy",
        'refused "a tenant recreating a deleted pod program unlabelled"',
        'kubectl "${monitor[@]}" create -f "${work}/deployment.json"',
        'refused "a tenant changing a monitor Deployment\'s pod template"',
        'refused "a tenant restarting a monitor Deployment"',
        "scale deployment/gco-ci-fence --replicas=0",
        "set env deployment/gco-ci-fence GCO_CI_FENCE=monitor",
        'refused "a tenant creating mooncake-master"',
        'refused "a tenant forging a lifecycle id"',
        "kubectl -n gco-inference delete deployment gco-ci-fence",
    ]
    positions = [run.index(probe) for probe in probes]
    assert positions == sorted(positions)
    # A refusal only counts with the policy's name and its own message.
    assert 'grep -qF "${policy}" "${work}/err"' in run
    assert 'grep -qF "${message}" "${work}/err"' in run
    assert 'echo "::error::the API server admitted ${what}"' in run
    for message in (
        "only the cert-manager controller",
        "the inference monitor mounts ConfigMaps named",
        "may set, change or remove the gco.io/endpoint label of an object it manages",
        "may set, change or remove the project label of an object it manages",
        "may set, change or remove the gco.io/lifecycle-id",
    ):
        assert message in run, message
    # The relabelled object starts with both labels, and the monitor's own
    # removal and restore run as the monitor.
    assert '"gco.io/type":"inference","gco.io/endpoint":"gco-ci-fence"' in run
    assert (
        'kubectl "${monitor[@]}" -n gco-inference label configmap gco-ci-fence-tls-proxy '
        "gco.io/endpoint- project-"
    ) in run
    assert '"replicas":0' in run


def test_kind_examples_smoke_serves_mlflow_over_verified_https() -> None:
    """The MLflow HTTPS hop, end to end in examples-smoke.

    trust-manager installs from the shipped values right after cert-manager and
    may read Secrets only in its own namespace (never cert-manager's, where the
    CA key lives) and write ConfigMaps only in gco-jobs. The mlflow chart pod
    gets the TLS sidecar the regional stack builds, executed from the stack
    source, not restated; the only CI substitution is the image carrying the
    same tls_proxy.py. post-helm-mlflow-tls.yaml is applied as rendered, both
    leaves and the Bundle turn Ready/Synced, the gco-jobs bundle is exactly the
    internal CA certificate, the write fence keeps it trust-manager's, and the
    sidecar serves verified TLS. Then the REAL example runs as the processor SA
    over the shipped client policy, with DNS and 443 as the only CI additions.
    """
    workflow = yaml.safe_load(_read(".github/workflows/integration-tests.yml"))
    steps = workflow["jobs"]["integration-kind-examples-smoke"]["steps"]
    order = [step.get("name") for step in steps]
    by_name = {step.get("name"): step for step in steps if isinstance(step, dict)}

    install = "Install pinned trust-manager with shipped values"
    upgrade = "Re-run the trust-manager install as an upgrade (idempotency contract)"
    mlflow = "Install pinned mlflow chart with shipped values"
    stage = "Stage the TLS sidecar's pinned interpreter under a local tag (with retry)"
    publish = "Publish the MLflow CA bundle and serve MLflow over verified HTTPS"
    example = "Run the REAL mlflow tracking example over verified HTTPS as the processor SA"
    assert (
        order.index("Install pinned cert-manager (the trainer chart's cert dependency)")
        < order.index(install)
        < order.index(upgrade)
        < order.index("Issue the shipped internal PKI with the pinned cert-manager")
        < order.index("Prove the tenant write fence in the real API server")
        < order.index(stage)
        < order.index(mlflow)
        < order.index("Apply the post-Helm mlflow network policies")
        < order.index("Probe mlflow host validation (allowed 200 / arbitrary 403 / health exempt)")
        < order.index(publish)
        < order.index("Load the mlflow example's image into kind")
        < order.index(example)
    )

    run = by_name[install]["run"]
    assert "--emit-ref trust-manager" in run
    assert "--emit-values trust-manager" in run
    assert "--wait --timeout 5m" in run
    assert "crd/bundles.trust.cert-manager.io" in run
    for verdict in (
        'test "$(can_i get secrets "${namespace}")" = "yes"',
        'test "$(can_i get secrets cert-manager)" = "no"',
        'test "$(can_i create configmaps gco-jobs)" = "yes"',
        'test "$(can_i create configmaps gco-system)" = "no"',
        'test "$(can_i create secrets gco-jobs)" = "no"',
    ):
        assert verdict in run, verdict
    run = by_name[upgrade]["run"]
    assert 'if ! helm upgrade trust-manager "${TRUST_MANAGER_CHART_ARCHIVE}"' in run
    assert "validatingwebhookconfiguration trust-manager" in run

    run = by_name[mlflow]["run"]
    assert 'source = Path("gco/stacks/regional/helm_values.py")' in run
    assert 'node.name == "HelmValuesMixin"' in run
    assert 'helpers = {"_chart_tls_proxy_sidecar", "_mlflow_allowed_hosts"}' in run
    assert 'node.name == "_mlflow_chart_values"' in run
    assert 'manifest_processor_image=SimpleNamespace(image_uri="manifest-processor:ci")' in run
    assert 'sidecar["name"] == "mlflow-tls-proxy"' in run
    # The CI substitution is the carrier only: the pinned interpreter image the
    # inference monitor uses, running the shipped program from a ConfigMap. It
    # is staged on the node by digest under a local tag and never pulled, so an
    # ECR Public limit cannot fail the rollout.
    kind_step = next(
        step for step in steps if str(step.get("uses", "")).startswith("helm/kind-action")
    )
    cluster = kind_step["with"]["cluster_name"]
    assert steps.index(kind_step) < order.index(stage)
    local_image = workflow["jobs"]["integration-kind-examples-smoke"]["env"][
        "CI_TLS_PROXY_LOCAL_IMAGE"
    ]
    assert re.fullmatch(r"[a-z0-9-]+:[a-z0-9.-]+", local_image), local_image
    staged = by_name[stage]["run"]
    assert "from gco.services.inference_monitor import ENDPOINT_TLS_PROXY_IMAGE" in staged
    assert f"python3 .github/scripts/preload_kind_images.py --cluster {cluster}" in staged
    assert '--pinned "${image}=${CI_TLS_PROXY_LOCAL_IMAGE}"' in staged
    assert 'sidecar["image"] = os.environ["CI_TLS_PROXY_LOCAL_IMAGE"]' in run
    assert 'sidecar["imagePullPolicy"] = "Never"' in run
    assert "ENDPOINT_TLS_PROXY_IMAGE" not in run
    assert "--from-file=tls_proxy.py=gco/services/tls_proxy.py" in run
    assert 'sidecar["command"] = ["python3", "/etc/gco-tls-proxy/tls_proxy.py"]' in run
    assert '"nodeSelector": values["nodeSelector"]' in run
    assert '--values "${RUNNER_TEMP}/mlflow-ci-overlay.yaml"' in run
    assert 'containers[?(@.name=="mlflow-tls-proxy")].ports[?(@.name=="https")]' in run
    assert 'volumes[?(@.name=="gco-tls")].secret.optional}\')" = "true"' in run
    assert "get secret mlflow-tls" in run

    probe = by_name["Probe mlflow host validation (allowed 200 / arbitrary 403 / health exempt)"]
    assert '-H "Host: mlflow-tls.monitoring.svc.cluster.local:5443"' in probe["run"]
    assert 'test "$allowed_tls" = "200"' in probe["run"]

    run = by_name[publish]["run"]
    fragments = [
        "sed 's|{{MLFLOW_ENABLED}}|true|g' \"${manifest}\"",
        'kubectl apply -f "${rendered}"',
        "wait --for=condition=Ready certificate/mlflow-tls",
        "certificate/gco-internal-ca-source",
        "wait --for=condition=Synced bundles.trust.cert-manager.io/gco-internal-ca",
        "-verify_hostname mlflow-tls.monitoring.svc.cluster.local",
        'assert set(data) == {"ca.crt"}',
        '.count("-----BEGIN CERTIFICATE-----") == 1',
        '-noout -fingerprint -sha256)" != "${ca_fingerprint}"',
        '-o jsonpath=\'{.items[*].metadata.namespace}\')" = "gco-jobs"',
        "kubectl --as=gco-ci-tenant --as-group=system:masters -n gco-jobs",
        'grep -qF "${owned}"',
        "annotate configmap gco-internal-ca gco-ci/probe=admitted --dry-run=server",
        "-l kubernetes.io/service-name=mlflow-tls",
        "exec deploy/mlflow -c mlflow-tls-proxy -- python3 -c",
    ]
    positions = [run.index(fragment) for fragment in fragments]
    assert positions == sorted(positions)
    assert 'owned="only trust-manager (system:serviceaccount:${tm_namespace}:trust-manager)"' in run
    assert 'ssl.create_default_context(cafile="/var/run/gco/tls/ca.crt")' in run

    run = by_name[example]["run"]
    assert 'kubectl apply --as="$PROCESSOR_SA" -f examples/mlflow-tracking-job.yaml' in run
    assert 'grep -q "Read-back verified"' in run
    # The CI-only policy selects MLflow clients only and adds DNS and 443,
    # never the server's ports: those stay the shipped policy's to grant.
    policy_text = run[run.index("apiVersion: networking.k8s.io/v1") : run.index("EOF\n")]
    policy = yaml.safe_load(policy_text)
    assert policy["spec"]["podSelector"] == {"matchLabels": {"gco.io/mlflow-client": "true"}}
    ports = {entry["port"] for rule in policy["spec"]["egress"] for entry in rule["ports"]}
    assert ports == {53, 5353, 443}
    assert all("to" not in rule for rule in policy["spec"]["egress"])
    assert "kubectl -n gco-jobs delete networkpolicy gco-ci-mlflow-client-dns-and-https" in run


def test_kind_manifests_are_authenticated_before_local_apply() -> None:
    workflow = _read(".github/workflows/integration-tests.yml")

    assert not re.search(
        r"kubectl\s+apply\s+-f\s+(?:\\\s*)?[\"']?https://",
        workflow,
    )
    calico = _read(".github/scripts/install-calico.sh")
    assert 'kubectl apply -f "${calico_manifest}"' in calico
    assert 'kubectl apply -f "${metrics_manifest}"' in workflow
    assert 'echo "${CALICO_SHA256}  ${calico_manifest}" | sha256sum -c -' in calico
    assert 'echo "${METRICS_SERVER_SHA256}  ${metrics_manifest}" | sha256sum -c -' in workflow
    # Piping curl into kubectl would evade the URL regex above while skipping
    # the checksum; every downloaded manifest lands in a file first.
    assert not re.search(r"curl[^\n]*\|\s*kubectl\s+apply", workflow)
    # The retired hosted-Argo CD job fetched CRDs from a movable Git tag; the
    # self-managed chart ships its CRDs, so no such download may come back.
    assert "argoproj/argo-cd/" not in workflow
    assert "ARGOCD_VERSION" not in workflow


def test_finch_repository_key_is_pinned_by_primary_fingerprint() -> None:
    workflow = _read(".github/workflows/integration-tests.yml")

    assert "C97195B13509CD7BD64D7F085E9EEE296292ACB8" in workflow
    assert 'primary_fingerprints[@]}" -ne 1' in workflow
    assert "gpg --batch --show-keys --with-colons" in workflow


def test_dependency_scan_credentials_are_default_branch_only() -> None:
    workflow = _read(".github/workflows/deps-scan.yml")

    assert (
        "if: github.ref_type == 'branch' && "
        "github.ref_name == github.event.repository.default_branch"
    ) in workflow
    assert "persist-credentials: false" in workflow
    assert "persist-credentials: true" not in workflow
    assert "needs.deps-scan.outputs.scan_complete == 'true'" in workflow


def test_dependency_scan_keeps_each_credential_in_its_own_job() -> None:
    """The scan's third-party code never shares a job with the issue-writing token.

    The scan installs latest-PyPI packages and runs a ~7,000-line script. With
    ``issues: write`` and ``id-token: write`` granted workflow-wide, the OIDC
    request variables were present during those installs and the issue-writing
    GITHUB_TOKEN reached the scan step. Now the scan job alone can mint the AWS
    OIDC token, and the job that writes issues checks nothing out and runs only
    ``gh`` against the scan job's outputs and uploaded report.
    """
    workflow = yaml.safe_load(_read(".github/workflows/deps-scan.yml"))
    assert workflow["permissions"] == {"contents": "read"}
    scan, issue = workflow["jobs"]["deps-scan"], workflow["jobs"]["drift-issue"]
    assert scan["permissions"] == {"contents": "read", "id-token": "write"}
    assert issue["permissions"] == {"issues": "write"}
    assert issue["needs"] == "deps-scan"
    assert set(scan["outputs"]) == {"has_drift", "scan_complete"}
    issue_steps = issue["steps"]
    assert [step.get("uses", "").split("@")[0] for step in issue_steps if "uses" in step] == [
        "actions/download-artifact"
    ]
    for step in issue_steps:
        assert "steps.scan" not in json.dumps(step), step.get("name")
    scan_runs = "\n".join(step.get("run", "") for step in scan["steps"])
    # The runner image's AWS CLI v2; pip's awscli is v1 and pins botocore exactly.
    assert "pip install awscli" not in scan_runs


def test_dependency_scanner_records_incomplete_queries_before_issue_closure() -> None:
    scanner = _read(".github/scripts/dependency-scan.sh")

    assert "INCOMPLETE_REASONS_FILE=" in scanner
    assert "mark_scan_incomplete()" in scanner
    assert "dependency_scan_is_complete" in scanner
    assert 'echo "scan_complete=$SCAN_COMPLETE"' in scanner
    assert scanner.count("mark_scan_incomplete ") >= 20


def test_accelerator_operational_errors_always_mark_the_scan_incomplete() -> None:
    scanner = _read(".github/scripts/dependency-scan.sh")
    section = scanner[
        scanner.index("# Accelerator catalog and Karpenter NodePools") : scanner.index(
            "# Summary + Markdown report"
        )
    ]
    wrapper = section[
        section.index("record_accelerator_operational_error()") : section.index(
            "python3 scripts/accelerator_catalog.py validate"
        )
    ]

    assert 'mark_scan_incomplete "${title}: ${detail}"' in wrapper
    assert len(re.findall(r"^\s+record_accelerator_operational_error ", section, re.MULTILINE)) == 5
    assert len(re.findall(r"^\s+write_accelerator_operational_report ", section, re.MULTILINE)) == 1


def test_new_authenticated_pins_are_in_monthly_drift_inventory() -> None:
    scanner = _read(".github/scripts/dependency-scan.sh")

    assert "ACTIONLINT_PIN=" in scanner
    assert '"rhysd/actionlint"' in scanner
    assert "CALICO_PIN=" in scanner
    assert '"projectcalico/calico"' in scanner
    # The Crossplane Function package in post-helm-crossplane.yaml is an xpkg
    # reference, not an ``image:`` line or a charts.yaml pin, so nothing but
    # this scan would notice it ageing. The retired Argo CD CRD tag is gone.
    assert "FUNCTION_GO_TEMPLATING_PIN=" in scanner
    assert "extract_crossplane_function_pin" in scanner
    assert '"crossplane-contrib/function-go-templating"' in scanner
    # The package is also pinned by digest. The digest gets the same
    # committed-vs-published check as every other digest pin, and ``no`` keeps
    # the package out of the image sweep, which would report the GitHub
    # release check's drift a second time.
    assert "extract_crossplane_function_packages" in scanner
    assert (
        'check_pinned_digest "$package_ref" '
        '"lambda/kubectl-applier-simple/manifests/post-helm-crossplane.yaml" no'
    ) in scanner
    assert "ARGOCD_PIN" not in scanner
    assert "extract_python_string_constant" in scanner
    assert "AWS_CLI_IMAGE gco/services/inference_monitor_deployments.py" in scanner
    # The digest-freshness mechanics moved into shared lib helpers so every
    # digest-pinned image (AWS CLI runtime + live-validation smoke images)
    # gets the same committed-vs-published comparison.
    library = _read(".github/scripts/lib_dependency_scan.sh")
    assert 'skopeo inspect "${SCAN_SKOPEO_RETRY[@]}" --raw' in library
    assert "split_pinned_image_ref" in library
    assert "published_manifest_digest" in library
    assert "check_pinned_digest" in scanner
    assert 'check_pinned_digest "$AWS_CLI_RUNTIME_IMAGE"' in scanner
    assert "scripts/live_release_validation/manifests/" in scanner
    assert 'if [ "$committed" != "$published" ]; then' in scanner
    # The TLS sidecar's image gets the same check, read the same way.
    assert "ENDPOINT_TLS_PROXY_IMAGE gco/services/inference_monitor_tls.py" in scanner
    assert (
        'check_pinned_digest "$TLS_PROXY_IMAGE" "gco/services/inference_monitor_tls.py"' in scanner
    )


def test_every_digest_pin_the_platform_ships_gets_the_scans_digest_check() -> None:
    """Each file in gco/, cli/ or lambda/ holding a ``repo:tag@sha256:`` pin names a scan pass.

    A digest pin names the build its tag pointed at when it was written; only
    the monthly scan's ``check_pinned_digest`` notices the tag moving on. The
    TLS sidecar's image went unchecked because no pass named its file, so
    every such file must be the origin of a ``check_pinned_digest`` call.
    """
    scanner = _read(".github/scripts/dependency-scan.sh")
    tracked = subprocess.run(
        ["git", "ls-files", "-z", "--", "gco", "cli", "lambda"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split("\0")
    pinned = re.compile(r"[a-z0-9][a-z0-9._/-]*:[A-Za-z0-9._-]+@sha256:[0-9a-f]{64}")
    holders = []
    for path in filter(None, tracked):
        try:
            text = (ROOT / path).read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        # A long reference is written as two adjacent string literals.
        if pinned.search(re.sub(r"@[\"'][\s,]*[\"']sha256:", "@sha256:", text)):
            holders.append(path)
    assert "gco/services/inference_monitor_tls.py" in holders, holders
    unchecked = [
        path
        for path in holders
        if not re.search(rf'^\s*check_pinned_digest "\S+" "{re.escape(path)}"', scanner, re.M)
    ]
    assert not unchecked, f"no dependency-scan.sh check_pinned_digest pass names {unchecked}"


def _scan_completeness_arguments(scanner: str) -> str:
    """Return the argument list passed to ``dependency_scan_is_complete``.

    Matching the whole call rather than ``"$X_SKIP_REASON"; then`` means adding a
    surface to the end of the list cannot break the assertions for the ones
    already there.
    """
    match = re.search(r"dependency_scan_is_complete \\\n(?P<args>.*?); then", scanner, re.DOTALL)
    assert match is not None, "could not locate the dependency_scan_is_complete call"
    return match.group("args")


def test_runner_images_are_covered_by_the_monthly_drift_scan() -> None:
    """``runs-on:`` is not a version pin, so only this scan can catch it ageing.

    The two properties worth locking down: the result has to reach the report
    (counted, summary row, all-clear condition), and a failed catalog read has to
    become a recorded skip — otherwise an upstream README change would silently
    turn the check into a permanent all-clear.
    """
    scanner = _read(".github/scripts/dependency-scan.sh")

    assert "=== Checking runner images ===" in scanner
    assert "check_runner_images.py --format rows" in scanner
    assert "check_runner_images.py --format notes" in scanner, (
        "preview images must be reported separately from actionable drift"
    )
    assert 'summary_row "Runner Images"' in scanner
    assert "RUNNER_IMAGE_SKIP_REASON" in _scan_completeness_arguments(scanner), (
        "RUNNER_IMAGE_SKIP_REASON must reach dependency_scan_is_complete, otherwise a "
        "failed catalog read leaves the scan claiming completeness"
    )
    assert '[ "$RUNNER_IMAGE_COUNT" -eq 0 ]' in scanner
    assert scanner.count('"$RUNNER_IMAGE_RESULTS"') >= 3


def test_ruby_interpreter_pin_is_covered_by_the_monthly_drift_scan() -> None:
    """The Ruby series is pinned like Python's, so it needs the same currency check.

    Dependabot watches the gems in Gemfile.lock but says nothing about the
    interpreter, so without this the pin could sit on an end-of-life series
    indefinitely. ``.ruby-version`` is compared against endoflife.date in the
    monthly scan, and the result has to reach the report: counted, given a
    summary row, and — when the lookup fails — recorded as a skip so a failed
    query cannot read as "up to date".
    """
    pin = _read(".ruby-version").strip()
    assert re.fullmatch(r"\d+\.\d+(\.\d+)?", pin), (
        f".ruby-version must hold a bare Ruby series or version, found {pin!r}"
    )

    library = _read(".github/scripts/lib_dependency_scan.sh")
    assert "get_latest_endoflife_cycle()" in library
    assert "get_latest_ruby_release()" in library
    assert "read_ruby_version_pin()" in library

    scanner = _read(".github/scripts/dependency-scan.sh")
    assert "=== Checking Ruby release ===" in scanner
    assert 'RUBY_PIN_CURRENT="$(read_ruby_version_pin .ruby-version)"' in scanner
    assert 'LATEST_RUBY="$(get_latest_ruby_release)"' in scanner
    assert 'summary_row "Ruby Release"' in scanner
    assert "RUBY_RELEASE_SKIP_REASON" in _scan_completeness_arguments(scanner), (
        "RUBY_RELEASE_SKIP_REASON must be passed to dependency_scan_is_complete, "
        "otherwise a failed endoflife.date lookup leaves the scan claiming completeness"
    )
    assert '[ "$RUBY_RELEASE_COUNT" -eq 0 ]' in scanner, (
        "the all-clear condition must include the Ruby count"
    )
    assert scanner.count('"$RUBY_RELEASE_RESULTS"') >= 3, (
        "the Ruby results tempfile must be written, rendered and cleaned up"
    )


def test_slurm_ubuntu_base_is_covered_by_the_monthly_drift_scan() -> None:
    """The Slinky image base (``-ubuntuXX.YY``) gets an LTS currency check.

    The image sweep compares within a tag's variant family on purpose, so a
    newer Slurm patch on the same base is drift there but a newer Ubuntu LTS
    never is. Without a dedicated section the pin could ride an Ubuntu
    release towards end of life unremarked. The section must read the pin
    from ``gco/slurm_config.py``, consult endoflife.date for the newest
    adoptable LTS, probe the registry for the pinned Slurm version on that
    base, and reach the report: counted, given a summary row, and — when a
    lookup fails — recorded as a skip or an incomplete lookup.
    """
    from gco import slurm_config

    assert re.fullmatch(r"\d+\.\d+(\.\d+)?-ubuntu\d{2}\.\d{2}", slurm_config.SLURM_IMAGE_TAG), (
        "SLURM_IMAGE_TAG is expected to be an Ubuntu-based Slinky tag; if the base "
        "moves, revisit the Ubuntu LTS section of dependency-scan.sh"
    )

    library = _read(".github/scripts/lib_dependency_scan.sh")
    assert "ubuntu_variant_release()" in library
    assert "get_latest_ubuntu_lts()" in library
    assert "https://endoflife.date/api/ubuntu.json" in library

    scanner = _read(".github/scripts/dependency-scan.sh")
    assert "=== Checking Ubuntu LTS base (Slurm images) ===" in scanner
    assert (
        'SLURM_IMAGE_TAG_CURRENT="$(extract_python_string_constant SLURM_IMAGE_TAG gco/slurm_config.py)"'
        in scanner
    )
    assert 'LATEST_UBUNTU_LTS="$(get_latest_ubuntu_lts)"' in scanner
    assert 'skopeo list-tags "${SCAN_SKOPEO_RETRY[@]}" "docker://${SLURMD_REPOSITORY}"' in scanner
    assert 'summary_row "Ubuntu LTS Base"' in scanner
    assert "UBUNTU_LTS_SKIP_REASON" in _scan_completeness_arguments(scanner), (
        "UBUNTU_LTS_SKIP_REASON must be passed to dependency_scan_is_complete, "
        "otherwise a failed endoflife.date lookup leaves the scan claiming completeness"
    )
    assert '[ "$UBUNTU_LTS_COUNT" -eq 0 ]' in scanner, (
        "the all-clear condition must include the Ubuntu LTS count"
    )
    assert scanner.count('"$UBUNTU_LTS_RESULTS"') >= 3, (
        "the Ubuntu LTS results tempfile must be written, rendered and cleaned up"
    )


def _cache_restoring_steps(job: dict) -> list[dict]:
    """Steps of ``job`` that restore a GitHub Actions cache before running anything.

    ``actions/cache`` always does; ``setup-python`` does when ``cache`` is set;
    ``setup-node`` does when ``cache`` is set *or* by default, because
    ``package.json`` names npm as the package manager and v7 then caches npm
    unless ``package-manager-cache: false`` says otherwise.
    """
    restoring = []
    for step in job.get("steps") or []:
        if not isinstance(step, dict):
            continue
        uses = str(step.get("uses", ""))
        inputs = step.get("with") or {}
        explicit_cache = uses.startswith("actions/cache@")
        pip_cache = uses.startswith("actions/setup-python@") and bool(inputs.get("cache"))
        npm_cache = uses.startswith("actions/setup-node@") and (
            bool(inputs.get("cache")) or inputs.get("package-manager-cache", True) is not False
        )
        if explicit_cache or pip_cache or npm_cache:
            restoring.append(step)
    return restoring


def test_every_cache_restore_is_bounded_by_the_segment_timeout() -> None:
    """A workflow that restores any cache sets ``SEGMENT_DOWNLOAD_TIMEOUT_MINS`` once, at the top.

    @actions/cache aborts a segment download that has not finished within
    this many minutes and lets the job fall back to a fresh install. Its
    default is ten, and it leaves that timer running after a download has
    already failed, so when GitHub's cache storage refused restores on
    2026-10-30 ("Egress is over the account limit") the setup-node step sat
    idle for the full ten minutes and two jobs were cancelled by their
    timeouts with no test having failed. One minute is far above a healthy
    restore (about a second for ~120 MB) and far below every job timeout.
    Workflow-level ``env`` reaches every action step, so one setting covers
    every restore in the file; a job- or step-level copy would be a second
    place to keep in step.
    """
    missing: list[str] = []
    for workflow in sorted((ROOT / ".github/workflows").glob("*.yml")):
        document = yaml.safe_load(workflow.read_text(encoding="utf-8"))
        jobs = document.get("jobs") or {}
        if not any(_cache_restoring_steps(job) for job in jobs.values() if isinstance(job, dict)):
            continue
        env = document.get("env") or {}
        if env.get("SEGMENT_DOWNLOAD_TIMEOUT_MINS") != "1":
            missing.append(workflow.name)
    assert not missing, (
        'workflows that restore a cache must set SEGMENT_DOWNLOAD_TIMEOUT_MINS: "1" '
        f"at the workflow level: {missing}"
    )


def test_setup_node_restores_the_npm_cache_only_where_the_job_installs_from_the_lockfile() -> None:
    """``cache: npm`` where the job runs ``npm ci``/``npm install``; opt out everywhere else.

    setup-node v7 restores the npm cache by default because ``package.json``
    names npm as the package manager, keyed on the root lockfile. In a job that
    installs nothing from that lockfile the restore downloads ~90 MB for
    nothing it uses, and it was that implicit restore that stalled
    ``unit:pytest:core (shard 2/4)`` and ``unit:cli:autopilot`` on 2026-10-30.
    So the choice is explicit in every job: a job that installs from a
    lockfile asks for the cache, and every other job sets
    ``package-manager-cache: false``.
    """
    root_install = re.compile(r"\bnpm (ci|install)\b(?!\s+--global)")
    problems: list[str] = []
    for workflow in sorted((ROOT / ".github/workflows").glob("*.yml")):
        document = yaml.safe_load(workflow.read_text(encoding="utf-8"))
        for job_id, job in (document.get("jobs") or {}).items():
            if not isinstance(job, dict):
                continue
            steps = [step for step in job.get("steps") or [] if isinstance(step, dict)]
            installs = any(root_install.search(str(step.get("run", ""))) for step in steps)
            for step in steps:
                if not str(step.get("uses", "")).startswith("actions/setup-node@"):
                    continue
                inputs = step.get("with") or {}
                if installs and inputs.get("cache") != "npm":
                    problems.append(
                        f"{workflow.name}: {job_id} runs npm ci/install but does not set cache: npm"
                    )
                if not installs and inputs.get("package-manager-cache") is not False:
                    problems.append(
                        f"{workflow.name}: {job_id} installs nothing from a lockfile but still "
                        "restores the npm cache; set package-manager-cache: false"
                    )
    assert not problems, "\n".join(problems)


def test_ruby_version_file_is_the_only_source_of_the_ci_ruby() -> None:
    """One pin, read by the workflow — never a literal duplicated in YAML."""
    literals: list[str] = []
    for workflow in sorted((ROOT / ".github/workflows").glob("*.yml")):
        for match in re.finditer(
            r"ruby-version:\s*[\"']?([^\"'\n]+)[\"']?", workflow.read_text(encoding="utf-8")
        ):
            value = match.group(1).strip()
            if value != ".ruby-version":
                literals.append(f"{workflow.name}: {value}")
    assert not literals, (
        f"workflows must set ruby-version to '.ruby-version', not a literal: {literals}"
    )

    step = _workflow_job_step(
        ".github/workflows/unit-tests.yml", "unit-bats-shell-shard", "Set up Ruby"
    )
    assert step["with"]["ruby-version"] == ".ruby-version"


def test_gem_dependencies_are_exactly_pinned_and_locked() -> None:
    """Gems get the same treatment as pip and npm: exact pins plus a lockfile."""
    gemfile = _read("Gemfile")
    declared = re.findall(r'^gem "([^"]+)", "([^"]+)"$', gemfile, re.MULTILINE)
    assert declared, "Gemfile declares no exactly-pinned gems"
    for name, version in declared:
        assert re.fullmatch(r"\d+\.\d+\.\d+", version), (
            f"gem {name} must be pinned to an exact version, found {version!r}"
        )

    lock = _read("Gemfile.lock")
    assert "CHECKSUMS" in lock, (
        "Gemfile.lock must carry the Bundler CHECKSUMS block so a republished "
        "gem cannot change under us"
    )
    assert "BUNDLED WITH" in lock
    for name, version in declared:
        assert f"{name} ({version}) sha256=" in lock, f"no committed checksum for {name} {version}"

    dependabot = yaml.safe_load(_read(".github/dependabot.yml"))
    ecosystems = {entry["package-ecosystem"] for entry in dependabot["updates"]}
    assert "bundler" in ecosystems, "Dependabot must watch the bundler ecosystem"


def test_shell_coverage_gate_installs_the_committed_gem_lock() -> None:
    """Each bats shard must install exactly Gemfile.lock; the aggregate enforces the floor."""
    install = _workflow_job_step(
        ".github/workflows/unit-tests.yml",
        "unit-bats-shell-shard",
        "Install the committed gem lock",
    )["run"]
    assert "bundle config set --local frozen true" in install, (
        "without frozen, Bundler silently re-resolves instead of failing on drift"
    )
    assert "bundle install" in install

    # Outside pull requests the suite runs once plain, as a contributor runs
    # it, and once traced; a pull request runs the traced pass only
    # (tests/test_split_bats.py pins which run gates which event). The traced
    # run goes through tests/BATS/bashcov_wrapper.sh rather than
    # `bashcov -- bats`, because bashcov's own SHELLOPTS propagation dragged
    # bats's `nounset`/`errexit`/`pipefail` into scripts that never opted into
    # them; the wrapper carries tracing through BASH_ENV instead, so both runs
    # execute the same suite and both exit codes gate the job.
    plain = _workflow_job_step(
        ".github/workflows/unit-tests.yml", "unit-bats-shell-shard", "Run BATS suite"
    )["run"]
    assert 'bats "${SHARD_FILES[@]}"' in plain
    assert "bashcov" not in plain, (
        "the authoritative BATS run must not be instrumented; coverage is measured "
        "by the separate traced run"
    )

    measure = _workflow_job_step(
        ".github/workflows/unit-tests.yml", "unit-bats-shell-shard", "Measure shell coverage"
    )["run"]
    assert "bundle exec bashcov" in measure
    assert 'tests/BATS/bashcov_wrapper.sh "${SHARD_FILES[@]}"' in measure, (
        "the traced run must go through the wrapper (over the same suites as the "
        "plain run), not `bashcov -- bats`, or instrumentation leaks into the "
        "scripts under test"
    )
    assert "bashcov -- bats" not in measure
    # Both runs read the one list the shard computed, so they cannot diverge.
    assert "mapfile -t SHARD_FILES < shard-suites.txt" in plain
    assert "mapfile -t SHARD_FILES < shard-suites.txt" in measure

    gate = _workflow_job_step(
        ".github/workflows/unit-tests.yml", "unit-bats-shell", "Enforce the shell coverage floor"
    )["run"]
    assert "check_bash_coverage.py shard-artifacts/" in gate, (
        "the floor is enforced once, over every shard's resultset, by the aggregate job"
    )
    assert "--report coverage/report" in gate, (
        "the statement-level report pages.yml publishes is written by the gate step"
    )


def test_dependency_scanner_remains_directly_executable() -> None:
    mode = (ROOT / ".github/scripts/dependency-scan.sh").stat().st_mode

    assert mode & stat.S_IXUSR


def test_incomplete_reports_do_not_claim_zero_count_surfaces_are_current() -> None:
    scanner = _read(".github/scripts/dependency-scan.sh")

    assert "No drift was found in completed checks, but the scan is incomplete." in scanner
    assert 'label="no drift found (incomplete scan)"' in scanner
    assert "Zero-count surfaces are provisional, not confirmed current." in scanner


def _version_bump_outputs() -> set[str]:
    """Every tracked file ``scripts/bump_version.py`` writes, as a release stages it."""
    from scripts import bump_version

    return {
        path.relative_to(bump_version.PROJECT_ROOT).as_posix()
        for path, _holds in bump_version.version_locations()
    }


def test_release_stage_one_commits_every_version_bump_output() -> None:
    """The workflow must stage every tracked file the bumper maintains, each by name, so
    ``git diff --exit-code`` still fails on a file the bumper changed and nothing staged."""
    step = _workflow_step(".github/workflows/release.yml", "Push release branch")
    matches = re.findall(r"^\s*git add (.+)$", step, re.MULTILINE)

    assert len(matches) == 1
    assert set(matches[0].split()) == _version_bump_outputs()
    assert _version_bump_outputs() == {
        "VERSION",
        "README.md",
        "gco/_version.py",
        "cli/__init__.py",
        "gco_mcp/README.md",
        "docs/ANALYTICS.md",
        "docs/UPGRADING.md",
    }
    assert step.index("git add ") < step.index("git diff --exit-code") < step.index("git commit ")


def test_the_manual_release_stages_every_version_bump_output() -> None:
    """CONTRIBUTING.md's release without stage 1 commits everything the bumper wrote."""
    manual = _read("CONTRIBUTING.md").split("#### Manual Release (Alternative)", 1)[1]
    section = re.split(r"\n#{2,} ", manual, maxsplit=1)[0]
    staged = re.findall(r"^git add (.+)$", section, re.MULTILINE)

    assert len(staged) == 1
    assert set(staged[0].split()) == _version_bump_outputs()


def test_release_stage_one_never_writes_to_main() -> None:
    """Stage 1 (release.yml) must go through the PR gate like any other change.

    The version bump lands on a release/vX.Y.Z branch and merges through
    review + required checks. Direct pushes to the dispatching ref, tag
    creation, and GitHub Release creation are stage-2 concerns; any of them
    reappearing here would bypass branch protection.
    """
    workflow = _read(".github/workflows/release.yml")

    assert 'git push origin "HEAD:refs/heads/${BRANCH}"' in workflow
    assert "HEAD:${GITHUB_REF}" not in workflow
    assert "HEAD:refs/heads/main" not in workflow
    assert "git tag" not in workflow
    assert "gh release create" not in workflow
    # Only from main: a dispatch on a tag or side branch is fail-closed.
    assert "if: github.ref == 'refs/heads/main'" in workflow


def test_release_stage_two_publishes_only_the_merged_release_commit() -> None:
    """Stage 2 (release-publish.yml) tags main's merge commit, idempotently.

    It reacts only to main pushes that change VERSION, tags the newest
    first-parent commit that changed VERSION rather than the run's head,
    refuses to move an existing v-tag (immutability), verifies every version
    mirror agrees before tagging, and gates every publish on the
    `Release vX.Y.Z` commit subject so a stray VERSION edit is never tagged.
    """
    workflow = _read(".github/workflows/release-publish.yml")

    assert "branches: [main]" in workflow
    assert "- VERSION" in workflow
    assert 'git tag -a "v${NEW_VERSION}" -m "Release v${NEW_VERSION}" "$RELEASE_SHA"' in workflow
    assert "git log -1 --first-parent --format=%H -- VERSION" in workflow
    assert 'git push origin "refs/tags/v${NEW_VERSION}"' in workflow
    assert "--verify-tag" in workflow
    # Immutability + idempotency guards.
    assert "Released tags are immutable" in workflow
    assert "already points at" in workflow
    assert "gh release view" in workflow
    # Version mirrors must agree before anything is published.
    assert "refusing to tag" in workflow
    # Push-event publishes require a release commit subject.
    assert 'pattern="^Release v${NEW_VERSION//./\\\\.}( \\(#[0-9]+\\))?$"' in workflow


_WORKFLOW_EXPRESSION = re.compile(r"\$\{\{\s*(.+?)\s*\}\}")
_STEP_OUTPUT_EXPRESSION = re.compile(r"steps\.([\w-]+)\.outputs\.([\w-]+)")


def _git(cwd: Path, *args: str, env: dict[str, str]) -> str:
    result = subprocess.run(
        ["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=True
    )
    return result.stdout.strip()


def _release_repository(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    """A checkout of a main branch whose first commit is the v1.0.0 release."""
    env = {
        "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "tester",
        "GIT_AUTHOR_EMAIL": "tester@example.com",
        "GIT_COMMITTER_NAME": "tester",
        "GIT_COMMITTER_EMAIL": "tester@example.com",
    }
    origin = tmp_path / "origin.git"
    checkout = tmp_path / "checkout"
    _git(tmp_path, "init", "--quiet", "--bare", "--initial-branch=main", str(origin), env=env)
    _git(tmp_path, "init", "--quiet", "--initial-branch=main", str(checkout), env=env)
    _git(checkout, "remote", "add", "origin", str(origin), env=env)
    _commit_version(checkout, "1.0.0", "Release v1.0.0 (#1)", env)
    return checkout, env


def _commit_version(checkout: Path, version: str, subject: str, env: dict[str, str]) -> str:
    (checkout / "gco").mkdir(exist_ok=True)
    (checkout / "cli").mkdir(exist_ok=True)
    (checkout / "VERSION").write_text(f"{version}\n", encoding="utf-8")
    (checkout / "gco/__init__.py").write_text("", encoding="utf-8")
    (checkout / "gco/_version.py").write_text(f'__version__ = "{version}"\n', encoding="utf-8")
    (checkout / "cli/__init__.py").write_text(f'__version__ = "{version}"\n', encoding="utf-8")
    return _commit_all(checkout, subject, env)


def _commit_all(checkout: Path, subject: str, env: dict[str, str]) -> str:
    _git(checkout, "add", "--all", env=env)
    _git(checkout, "commit", "--quiet", "--allow-empty", "-m", subject, env=env)
    return _git(checkout, "rev-parse", "HEAD", env=env)


def _run_release_publish(
    checkout: Path, event_name: str, env: dict[str, str]
) -> tuple[subprocess.CompletedProcess[str], dict[str, dict[str, str]]]:
    """Run release-publish.yml's shell steps, up to the tag push, as the runner would.

    The GitHub Release step is the one step left out: it needs the GitHub API.
    """
    job = yaml.safe_load(_read(".github/workflows/release-publish.yml"))["jobs"]["publish"]
    runner = checkout.parent / "runner"
    runner.mkdir(exist_ok=True)
    outputs: dict[str, dict[str, str]] = {}

    def resolve(expression: str) -> str:
        if expression == "github.event_name":
            return event_name
        match = _STEP_OUTPUT_EXPRESSION.fullmatch(expression)
        assert match, f"unhandled workflow expression in release-publish.yml: {expression}"
        return outputs.get(match.group(1), {}).get(match.group(2), "")

    result = subprocess.CompletedProcess[str]([], 0, "", "")
    for index, step in enumerate(job["steps"]):
        if "run" not in step or step["name"].startswith("Create GitHub Release"):
            continue
        condition = step.get("if")
        if condition is not None:
            left, _, right = condition.partition(" == ")
            assert right.startswith("'") and right.endswith("'"), condition
            if resolve(left) != right.strip("'"):
                continue
        output_file = runner / f"output-{index}"
        output_file.write_text("", encoding="utf-8")
        step_env = {
            **env,
            "GITHUB_SHA": _git(checkout, "rev-parse", "HEAD", env=env),
            "GITHUB_OUTPUT": str(output_file),
            "GITHUB_ENV": str(runner / "env"),
            "GITHUB_STEP_SUMMARY": str(runner / "summary.md"),
            "RUNNER_TEMP": str(runner),
        }
        for name, value in (step.get("env") or {}).items():
            step_env[name] = _WORKFLOW_EXPRESSION.sub(lambda m: resolve(m.group(1)), str(value))
        result = subprocess.run(
            ["bash", "-e", "-c", step["run"]],
            cwd=checkout,
            env=step_env,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            break
        if "id" in step:
            lines = output_file.read_text(encoding="utf-8").splitlines()
            outputs[step["id"]] = dict(line.split("=", 1) for line in lines)
    return result, outputs


def test_release_publish_dispatch_tags_the_release_commit_not_mains_head(
    tmp_path: Path,
) -> None:
    """A re-dispatch after later merges tags, and then resumes on, the release commit.

    GITHUB_SHA of a dispatch is main's head, not the release: tagging it
    released unmerged-at-release-time commits under vX.Y.Z, and a second
    dispatch then failed the immutability check forever.
    """
    checkout, env = _release_repository(tmp_path)
    release = _git(checkout, "rev-parse", "HEAD", env=env)
    (checkout / "feature.txt").write_text("later work\n", encoding="utf-8")
    head = _commit_all(checkout, "feat: later work (#2)", env)

    result, outputs = _run_release_publish(checkout, "workflow_dispatch", env)

    assert result.returncode == 0, result.stderr
    origin = tmp_path / "origin.git"
    assert _git(origin, "rev-parse", "v1.0.0^{commit}", env=env) == release != head
    assert outputs["gate"]["publish"] == "true"

    # The documented recovery path: dispatching again resumes instead of failing.
    _git(checkout, "checkout", "--quiet", "main", env=env)
    resumed, _ = _run_release_publish(checkout, "workflow_dispatch", env)

    assert resumed.returncode == 0, resumed.stderr
    assert f"Tag v1.0.0 already points at {release}" in resumed.stdout


def test_release_publish_never_tags_a_version_change_that_is_not_a_release(
    tmp_path: Path,
) -> None:
    """A hand-edited VERSION is skipped on push and refused on dispatch, never tagged."""
    checkout, env = _release_repository(tmp_path)
    _commit_version(checkout, "1.0.1", "chore: edit VERSION by hand (#3)", env)

    pushed, outputs = _run_release_publish(checkout, "push", env)

    assert pushed.returncode == 0, pushed.stderr
    assert outputs["gate"]["publish"] == "false"
    summary = (tmp_path / "runner/summary.md").read_text(encoding="utf-8")
    assert "chore: edit VERSION by hand (#3)" in summary

    _git(checkout, "checkout", "--quiet", "main", env=env)
    dispatched, _ = _run_release_publish(checkout, "workflow_dispatch", env)

    assert dispatched.returncode != 0
    assert "not a release commit" in dispatched.stderr
    assert _git(checkout, "tag", "--list", env=env) == ""
    assert _git(tmp_path / "origin.git", "tag", "--list", env=env) == ""


def test_release_publish_refuses_to_move_an_existing_tag(tmp_path: Path) -> None:
    checkout, env = _release_repository(tmp_path)
    _git(checkout, "tag", "-a", "v1.0.1", "-m", "elsewhere", env=env)
    released = _commit_version(checkout, "1.0.1", "Release v1.0.1 (#4)", env)

    result, _ = _run_release_publish(checkout, "push", env)

    assert result.returncode != 0
    assert f"not {released}" in result.stderr
    assert "Released tags are immutable" in result.stderr


def test_release_stages_never_cancel_each_other() -> None:
    """Each stage serializes in a group of its own and never cancels a run.

    GitHub keeps at most one pending run per concurrency group, and a newer
    queued run cancels the pending one even with ``cancel-in-progress: false``.
    While both stages shared ``group: release``, a Release dispatch made while
    stage 1 was running cancelled a publish queued behind it, and that merged
    version was never tagged or released.
    """
    groups = {}
    for path in (".github/workflows/release.yml", ".github/workflows/release-publish.yml"):
        concurrency = yaml.safe_load(_read(path))["concurrency"]
        assert concurrency["cancel-in-progress"] is False, path
        groups[path] = concurrency["group"]
    assert groups == {
        ".github/workflows/release.yml": "release",
        ".github/workflows/release-publish.yml": "release-publish",
    }
    # No other workflow may join either group and cancel a pending release run.
    for path in sorted((ROOT / ".github" / "workflows").glob("*.yml")):
        if f".github/workflows/{path.name}" in groups:
            continue
        group = (yaml.safe_load(path.read_text(encoding="utf-8")).get("concurrency") or {}).get(
            "group"
        )
        assert group not in groups.values(), path.name


def _run_agent_version_check(
    tmp_path: Path, pins: dict[str, str], versions: dict[str, str], failing_pin: str = ""
) -> subprocess.CompletedProcess[str]:
    """Run unit:cli:autopilot's version-check loop against fake agent CLIs."""
    run = _workflow_job_step(
        ".github/workflows/unit-tests.yml",
        "unit-cli-autopilot",
        "Install every pinned agent CLI and re-resolve",
    )["run"]
    assert run.startswith("set -euo pipefail\n")
    start = run.index("for pair in ")
    loop = run[start : run.index("\ndone\n", start) + len("\ndone\n")]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True)
    lookup = "\n".join(
        f'  {engine}) echo "{pin}" ;;' for engine, pin in pins.items() if engine != failing_pin
    )
    (bin_dir / "python3").write_text(
        f'#!/bin/bash\ncase "$4" in\n{lookup}\n  *) exit 2 ;;\nesac\n', encoding="utf-8"
    )
    for binary, version in versions.items():
        (bin_dir / binary).write_text(f'#!/bin/bash\necho "{version}"\n', encoding="utf-8")
    for tool in bin_dir.iterdir():
        tool.chmod(0o755)
    return subprocess.run(
        ["bash", "-c", "set -euo pipefail\n" + loop],
        env={"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        check=False,
    )


_AGENT_PINS = {"claude-code": "2.1.316", "codex": "0.166.0", "opencode": "1.19.5"}
_AGENT_VERSIONS = {
    "claude": "2.1.316 (Claude Code)",
    "codex": "codex-cli 0.166.0",
    "opencode": "1.19.5",
}


def test_agent_version_check_passes_only_on_the_pinned_versions(tmp_path: Path) -> None:
    passing = _run_agent_version_check(tmp_path / "ok", _AGENT_PINS, _AGENT_VERSIONS)
    assert passing.returncode == 0, passing.stderr

    drifted = _run_agent_version_check(
        tmp_path / "drift", _AGENT_PINS, {**_AGENT_VERSIONS, "codex": "codex-cli 0.167.0"}
    )
    assert drifted.returncode == 1
    assert "codex --version reported 'codex-cli 0.167.0', not the pinned 0.166.0" in drifted.stderr


@pytest.mark.parametrize("pins", [{**_AGENT_PINS, "codex": ""}, _AGENT_PINS])
def test_agent_version_check_fails_when_a_pin_cannot_be_read(
    tmp_path: Path, pins: dict[str, str]
) -> None:
    """A failed or empty pin lookup fails the check instead of matching every version.

    The step grepped each ``--version`` for ``"$(... pin ...)"``; when the lookup
    failed, the pattern was empty and grep matched anything.
    """
    failing = "" if pins["codex"] == "" else "codex"
    result = _run_agent_version_check(tmp_path, pins, _AGENT_VERSIONS, failing_pin=failing)
    assert result.returncode != 0
    assert "--version reported" not in result.stderr


def test_no_ci_step_greps_for_an_inline_command_substitution() -> None:
    """``grep PATTERN`` where PATTERN is ``"$(cmd)"`` passes on any input when cmd fails.

    The substitution's exit status is lost inside the argument list, even
    under ``set -e``, and an empty pattern matches every line. Read the value
    into a variable (which ``set -e`` does check) and test it is non-empty.
    """
    sources = sorted((ROOT / ".github" / "workflows").glob("*.yml"))
    sources += sorted((ROOT / ".github" / "actions").glob("*/action.yml"))
    offenders: list[str] = []
    for path in sources:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        for job_id, job in (document.get("jobs") or {"runs": document.get("runs") or {}}).items():
            for step in job.get("steps") or []:
                run = re.sub(r"\\\n\s*", " ", step.get("run") or "")
                if re.search(r'\bgrep\b[^\n|;&]*"\$\(', run):
                    offenders.append(f"{path.relative_to(ROOT)}:{job_id}:{step.get('name')}")
    assert not offenders, offenders


def test_model_sync_uses_an_immutable_official_aws_cli_image() -> None:
    source = _read("gco/services/inference_monitor_deployments.py")
    module = ast.parse(source)
    image = next(
        node.value.value
        for node in module.body
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "AWS_CLI_IMAGE" for target in node.targets
        )
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    )

    assert "amazon/aws-cli:latest" not in source
    assert re.fullmatch(
        r"public\.ecr\.aws/aws-cli/aws-cli:\d+\.\d+\.\d+@sha256:[0-9a-f]{64}",
        image,
    )


def test_actionlint_download_uses_the_published_amd64_asset() -> None:
    workflow = _read(".github/workflows/lint.yml")

    assert "actionlint_${ACTIONLINT_VERSION}_linux_amd64.tar.gz" in workflow
    assert "actionlint_${ACTIONLINT_VERSION}_linux_x86_64.tar.gz" not in workflow


def test_container_tool_checksums_are_non_overridable_trust_anchors() -> None:
    dev_dockerfile = _read("Dockerfile.cli")
    buildx_section = dev_dockerfile[
        dev_dockerfile.index("# Install the Docker Buildx CLI plugin") : dev_dockerfile.index(
            "# Install uv"
        )
    ]
    installer_dockerfile = _read("lambda/helm-installer/Dockerfile")
    helm_section = installer_dockerfile[
        installer_dockerfile.index("# Install Helm") : installer_dockerfile.index(
            "# Install kubectl"
        )
    ]
    kubectl_section = installer_dockerfile[
        installer_dockerfile.index("# Install kubectl") : installer_dockerfile.index(
            "# Install Python dependencies"
        )
    ]

    assert "ARG BUILDX_SHA256" not in dev_dockerfile
    assert "ARG BUILDX_VERSION=v0.39.1" in buildx_section
    assert "buildx-${BUILDX_VERSION}.linux-${TARGETARCH}" in buildx_section
    assert (
        'amd64) BUILDX_SHA256="903090816da68f8bc1a2ff5346dd163a5adacfce4548d003c75df42cd47a9bf4"'
    ) in buildx_section
    assert (
        'arm64) BUILDX_SHA256="05c88e0f9152825e609a1cdb391faf14d5f94d23d071eaecb87bae69d98da8b8"'
    ) in buildx_section
    assert (
        'echo "${BUILDX_SHA256}  /usr/local/lib/docker/cli-plugins/docker-buildx" | sha256sum -c -'
    ) in buildx_section

    assert "ARG HELM_SHA256" not in installer_dockerfile
    assert "ARG KUBECTL_SHA256" not in installer_dockerfile
    assert "helm-v4.3.2-linux-amd64.tar.gz" in helm_section
    assert (
        "d1c0278d46beab79582d7e50f5b3dc206944ba8e577cde618513fd07daa53983  /tmp/helm.tar.gz"
    ) in helm_section
    assert "release/v1.37.3/bin/linux/amd64/kubectl" in kubectl_section
    assert (
        "9a1b55af2795b25dd288dbef62387db9b5530087ab918d28c6ad067f2e3cb07c  /tmp/kubectl"
    ) in kubectl_section


def _dockerfile_run_instructions(content: str) -> list[str]:
    """Every RUN instruction, its continuation lines joined into one command."""
    runs: list[str] = []
    current: str | None = None
    for line in content.splitlines():
        stripped = line.strip()
        if current is None:
            if not stripped.startswith("RUN "):
                continue
            current = ""
            stripped = stripped.removeprefix("RUN ")
        current += " " + stripped.removesuffix("\\").strip()
        if not stripped.endswith("\\"):
            runs.append(current.strip())
            current = None
    return runs


_CURL_DOWNLOAD = re.compile(r'curl\s+(?P<flags>(?:-\S+\s+)*)"(?P<url>[^"]+)"\s+-o\s+(?P<out>\S+)')


def test_dev_container_downloads_fail_closed_and_are_checksummed() -> None:
    """Every vendor download in Dockerfile.cli stops on HTTP errors and is verified.

    The image mounts ~/.aws and the host Docker socket, so its binaries run
    with the contributor's AWS credentials and root-equivalent access to the
    host Docker daemon. kubectl and the AWS CLI zip were fetched without
    ``--fail`` or a checksum, and the Docker archive without a checksum, while
    the comments said every tool was verified. Each download must now be a
    ``curl --fail`` to an output file that ``sha256sum -c`` checks in the same
    RUN, and the three new anchors are literals a build-arg cannot override.
    """
    dockerfile = _read("Dockerfile.cli")
    checked: list[str] = []
    for run in _dockerfile_run_instructions(dockerfile):
        downloads = list(_CURL_DOWNLOAD.finditer(run))
        invocations = re.findall(r"\bcurl\s+[-\"]", run)
        assert len(downloads) == len(invocations), f"unrecognised curl shape: {run}"
        for download in downloads:
            flags = download.group("flags").split()
            assert "--fail" in flags or any(
                flag.startswith("-") and not flag.startswith("--") and "f" in flag for flag in flags
            ), f"download without --fail: {download.group('url')}"
            out = re.escape(download.group("out"))
            assert re.search(rf'echo "\$\{{[A-Z0-9_]+\}}  {out}" \| sha256sum -c -', run), (
                f"download without a checksum: {download.group('url')}"
            )
            checked.append(download.group("url"))
    assert len(checked) == 7, checked

    for name in ("KUBECTL_SHA256", "AWSCLI_SHA256", "DOCKER_SHA256"):
        assert f"ARG {name}" not in dockerfile
    for anchor in (
        'amd64) KUBECTL_SHA256="9a1b55af2795b25dd288dbef62387db9b5530087ab918d28c6ad067f2e3cb07c"',
        'arm64) KUBECTL_SHA256="da160b41491cc5c5e575d78bb665810fb900f70fad666d834094b24ec56d304f"',
        'amd64) AWSCLI_SHA256="cee18910517b04198a454cc23c52c17181974f90f22a04b02b7d01d7935227ec"',
        'arm64) AWSCLI_SHA256="6258377c4517a9c8faee3df3402f3b7573288576be32676cebf84faa6720dc73"',
        'amd64) DOCKER_SHA256="061642059fa7f2ed9b2f04a327a951cff4249585cf04b2661c2a6539197c9962"',
        'arm64) DOCKER_SHA256="a38c8a9ef6d17bce07499bfd3a3688542274769dc3b4f75c06ea2705fe65053e"',
    ):
        assert anchor in dockerfile, anchor
    assert "ARG KUBECTL_VERSION=v1.37.3" in dockerfile
    assert "ARG AWSCLI_VERSION=2.42.7" in dockerfile
    assert "ARG DOCKER_VERSION=29.10.1" in dockerfile

    # One kubectl release, one amd64 binary: the installer Lambda pins the same.
    installer = _read("lambda/helm-installer/Dockerfile")
    installer_version = re.search(r"dl\.k8s\.io/release/(v[\d.]+)/", installer)
    installer_sha = re.search(r"([0-9a-f]{64})\s+/tmp/kubectl", installer)
    dev_version = re.search(r"^ARG KUBECTL_VERSION=(v[\d.]+)$", dockerfile, re.MULTILINE)
    assert installer_version and installer_sha and dev_version
    # Compared with the CLI image's own pin, not a literal: a literal stopped
    # checking anything at the first kubectl bump that did not edit it.
    assert installer_version.group(1) == dev_version.group(1)
    assert f'amd64) KUBECTL_SHA256="{installer_sha.group(1)}"' in dockerfile


def test_latest_cdk_enum_install_is_isolated_and_cannot_cost_the_report() -> None:
    """The latest aws-cdk-lib lives in its own virtualenv, and its install may fail.

    Installed into the scan's environment it was downgraded again by the
    scan's exact-pinned project install before the CDK-enum section read it,
    and a PyPI blip failed the job before any report or issue was written.
    CDK_ENUM_PYTHON is exported before the install, so a failed install skips
    the enum check instead of reading the pinned library.
    """
    step = _workflow_job_step(
        ".github/workflows/deps-scan.yml",
        "deps-scan",
        "Install latest aws-cdk-lib (for CDK enum drift check)",
    )
    assert step["continue-on-error"] is True
    run = step["run"]
    assert "pip install --upgrade aws-cdk-lib" not in run
    assert run.index('echo "CDK_ENUM_PYTHON=${venv}/bin/python"') < run.index(
        'python -m venv "$venv"'
    )
    assert '"${venv}/bin/pip" install --quiet aws-cdk-lib' in run
    scanner = _read(".github/scripts/dependency-scan.sh")
    assert '"${CDK_ENUM_PYTHON:-python3}" -c "import aws_cdk"' in scanner


def test_incomplete_dependency_scan_ends_with_a_failing_step() -> None:
    """An incomplete scan fails its job after uploading its report, and still refreshes."""
    workflow = _read(".github/workflows/deps-scan.yml")
    jobs = yaml.safe_load(workflow)["jobs"]
    scan_steps = [step.get("name") for step in jobs["deps-scan"]["steps"]]
    assert scan_steps[-1] == "Fail an incomplete dependency scan"
    assert scan_steps.index("Upload the drift report") < len(scan_steps) - 1
    failure = jobs["deps-scan"]["steps"][-1]
    assert "always()" in failure["if"]
    assert "steps.scan.outputs.scan_complete != 'true'" in failure["if"]
    assert "exit 1" in failure["run"]
    # The issue job must still run after that deliberate failure.
    assert jobs["drift-issue"]["if"].startswith("always() &&")
    assert "SCAN_COMPLETE: ${{ needs.deps-scan.outputs.scan_complete }}" in workflow
    assert "The report is partial because one or more checks were incomplete" in workflow


def test_workflows_invoke_behaviorally_tested_runtime_verifiers() -> None:
    lambda_step = _workflow_step(
        ".github/workflows/integration-tests.yml", "Import each Lambda handler"
    )
    helm_step = _workflow_step(
        ".github/workflows/integration-tests.yml", "Verify helm + kubectl binaries"
    )
    dev_step = _workflow_step(
        ".github/workflows/integration-tests.yml", "Verify pinned toolchain versions"
    )

    assert "python3 .github/scripts/verify_lambda_imports.py" in lambda_step
    # The handlers import from the build action's staged
    # directories, inside the Lambda base image the script pulls itself.
    lambda_job = yaml.safe_load(_read(".github/workflows/integration-tests.yml"))["jobs"][
        "integration-lambda-imports"
    ]
    steps = [step.get("uses") or step.get("run") or "" for step in lambda_job["steps"]]
    staged = steps.index("./.github/actions/build-lambda-package")
    verified = next(i for i, step in enumerate(steps) if "verify_lambda_imports.py" in step)
    assert staged < verified
    # The script's runtime probe gives `docker info` five seconds, which a busy
    # runner missed ("No container runtime is running"). Naming Docker skips
    # the probe, and the script's retried pull waits for the daemon instead.
    assert lambda_job["steps"][verified]["env"] == {"CDK_DOCKER": "docker"}
    assert "verify_container_tool_versions.py helm-installer --image helm-installer:ci" in (
        " ".join(helm_step.split())
    )
    assert "verify_container_tool_versions.py dev --image gco-dev" in " ".join(dev_step.split())


def test_dev_container_matrix_keeps_native_amd64_and_arm64_coverage() -> None:
    workflow = yaml.safe_load(_read(".github/workflows/integration-tests.yml"))
    rows = workflow["jobs"]["integration-docker-cli"]["strategy"]["matrix"]["include"]
    architecture_contract = {
        row["arch"]: (row["runner"], row["expected-uname"], row["elf-e-machine"]) for row in rows
    }

    assert architecture_contract == {
        "amd64": ("ubuntu-26.04", "x86_64", "0x3E"),
        "arm64": ("ubuntu-26.04-arm", "aarch64", "0xB7"),
    }


#: The scanners and linters the gates start with ``docker run``, by job: the
#: job ``env`` variable that is the image's one source (the pre-pull and the
#: run both read it) and the repository it names.
_DOCKER_RUN_GATES: dict[tuple[str, str], tuple[str, str]] = {
    (".github/workflows/security.yml", "security-trufflehog-secrets"): (
        "TRUFFLEHOG_IMAGE",
        "trufflesecurity/trufflehog",
    ),
    (".github/workflows/security.yml", "security-gitleaks-secrets"): (
        "GITLEAKS_IMAGE",
        "zricethezav/gitleaks",
    ),
    (".github/workflows/security.yml", "security-checkov-iac"): (
        "CHECKOV_IMAGE",
        "bridgecrew/checkov",
    ),
    (".github/workflows/security.yml", "security-kics-iac"): ("KICS_IMAGE", "checkmarx/kics"),
    (".github/workflows/lint.yml", "lint-hadolint-dockerfile"): (
        "HADOLINT_IMAGE",
        "hadolint/hadolint",
    ),
    (".github/workflows/lint.yml", "lint-shellcheck-shell"): (
        "SHELLCHECK_IMAGE",
        "koalaman/shellcheck-alpine",
    ),
}
_GATE_WORKFLOWS = (".github/workflows/security.yml", ".github/workflows/lint.yml")
_PINNED_IMAGE = re.compile(r"[a-z0-9][a-z0-9._/-]*:[A-Za-z0-9._-]+@sha256:[0-9a-f]{64}")
_ENV_EXPRESSION = re.compile(r"\$\{\{\s*env\.(\w+)\s*\}\}")
_SHELL_VARIABLE = re.compile(r"\$(?:\{(\w+)\}|(\w+))")
#: ``docker run`` options that consume the next argument.
_DOCKER_RUN_VALUE_OPTIONS = frozenset(
    {
        "-e",
        "--entrypoint",
        "--env",
        "--mount",
        "--name",
        "--network",
        "-p",
        "--platform",
        "--publish",
        "-u",
        "--user",
        "-v",
        "--volume",
        "-w",
        "--workdir",
    }
)


def _expand_env_expressions(text: str, env: dict[str, str]) -> str:
    """``text`` with each ``${{ env.X }}`` replaced; an unknown one is kept."""
    return _ENV_EXPRESSION.sub(lambda match: str(env.get(match.group(1), match.group(0))), text)


def _docker_run_images(script: str, env: dict[str, str]) -> list[str]:
    """The image operand of every ``docker run`` in a run script, with a
    ``${{ env.X }}`` expression or a whole-token ``$X`` resolved."""
    images = []
    script = _expand_env_expressions(script, env)
    for line in script.replace("\\\n", " ").splitlines():
        if "docker run" not in line or line.lstrip().startswith("#"):
            continue
        # Tokens are read lazily: an argument after the image may open a
        # quote that closes on a later line (hadolint's ``-c '...'``).
        lexer = shlex.shlex(line.split("docker run", 1)[1], posix=True)
        lexer.whitespace_split = True
        skip_value = False
        for token in lexer:
            if skip_value:
                skip_value = False
            elif token.startswith("-"):
                skip_value = token in _DOCKER_RUN_VALUE_OPTIONS
            else:
                variable = _SHELL_VARIABLE.fullmatch(token)
                name = variable and (variable.group(1) or variable.group(2))
                images.append(str(env.get(name, token)) if name else token)
                break
    return images


def _gate_job_images(workflow: dict, job: dict) -> list[str]:
    """Every image a job runs: its container, services, pre-pulls and docker runs."""
    env = {**(workflow.get("env") or {}), **(job.get("env") or {})}
    images = []
    container = job.get("container")
    if container:
        images.append(container if isinstance(container, str) else container["image"])
    images.extend(service["image"] for service in (job.get("services") or {}).values())
    for step in job.get("steps") or []:
        if step.get("uses") == "./.github/actions/docker-pull-with-retry":
            images.extend(_expand_env_expressions(step["with"]["images"], env).split())
        images.extend(_docker_run_images(step.get("run", ""), env))
    return images


def test_direct_docker_scanners_are_prepulled_with_retry() -> None:
    """Each scanner a gate starts with ``docker run`` is pulled first through
    the retrying action, and both steps read the image from one job ``env``
    value, so the pre-pull cannot warm a different image than the run uses."""
    for (path, job_id), (variable, repository) in _DOCKER_RUN_GATES.items():
        job = yaml.safe_load(_read(path))["jobs"][job_id]
        image = job["env"][variable]
        assert image.startswith(f"{repository}:"), f"{job_id}: {image}"
        steps = job["steps"]
        pull_index = next(
            index
            for index, step in enumerate(steps)
            if step.get("uses") == "./.github/actions/docker-pull-with-retry"
            and step.get("with", {}).get("images") == f"${{{{ env.{variable} }}}}"
        )
        run_index = next(
            index for index, step in enumerate(steps) if f'"${variable}"' in step.get("run", "")
        )
        assert pull_index < run_index, f"{job_id} must pre-pull {image} before scanning"
        assert not any(image in step.get("run", "") for step in steps), (
            f"{job_id}: the image must have one source, job.env.{variable}"
        )


def test_gate_images_are_pinned_by_tag_and_digest() -> None:
    """Every image a security or lint job runs names its tag and manifest-list
    digest. A tag alone can be re-pushed upstream, which changes
    what a gate runs, and so what it lets through, with no diff here; the
    monthly deps scan reports when a pinned tag's digest moves. The tag stays
    beside the digest for readers and for that scan's version sweep."""
    found: dict[tuple[str, str], list[str]] = {}
    for path in _GATE_WORKFLOWS:
        workflow = yaml.safe_load(_read(path))
        for job_id, job in workflow["jobs"].items():
            images = _gate_job_images(workflow, job)
            if images:
                found[(path, job_id)] = images

    # The walk sees every known gate (semgrep runs as the job container).
    known = set(_DOCKER_RUN_GATES) | {(".github/workflows/security.yml", "security-semgrep-sast")}
    assert known <= set(found), sorted(known - set(found))
    unpinned = {
        f"{path}:{job_id}": image
        for (path, job_id), images in found.items()
        for image in images
        if not _PINNED_IMAGE.fullmatch(image)
    }
    assert not unpinned, f"pin these as <repository>:<tag>@sha256:<digest>: {unpinned}"


@pytest.mark.parametrize(
    ("script", "expected"),
    [
        ('docker run --rm -v "$PWD":/repo -w /repo "$IMAGE" scan .', ["repo/tool:1@sha256:x"]),
        (
            "xargs -0 -- \\\n  docker run --rm \\\n    --entrypoint /bin/x \\\n    ${IMAGE} \\\n    -c '\n",
            ["repo/tool:1@sha256:x"],
        ),
        ("docker run --rm -e A=1 --name n literal/image:2 true", ["literal/image:2"]),
        ('docker run --rm "$UNSET" true', ["$UNSET"]),
        ("  # docker run --rm commented/out:1\necho docker", []),
        ("docker run --rm ${{ env.IMAGE }} --version", ["repo/tool:1@sha256:x"]),
    ],
)
def test_docker_run_image_parser_reads_the_image_operand(script: str, expected: list[str]) -> None:
    """The pinning guard is only as good as its reading of ``docker run``."""
    assert _docker_run_images(script, {"IMAGE": "repo/tool:1@sha256:x"}) == expected


def test_gate_image_walk_reads_containers_services_and_pre_pulls() -> None:
    workflow = {"env": {"SHARED": "shared/image:1"}}
    job = {
        "env": {"OWN": "own/image:2"},
        "container": {"image": "container/image:3"},
        "services": {"db": {"image": "service/image:4"}},
        "steps": [
            {
                "uses": "./.github/actions/docker-pull-with-retry",
                "with": {"images": "${{ env.SHARED }}\n${{ env.OWN }}\nbare/image:5\n"},
            },
            {"run": 'docker run --rm "$OWN" lint'},
        ],
    }
    assert _gate_job_images(workflow, job) == [
        "container/image:3",
        "service/image:4",
        "shared/image:1",
        "own/image:2",
        "bare/image:5",
        "own/image:2",
    ]
    assert _gate_job_images({}, {"container": "string/container:6"}) == ["string/container:6"]


def _kics_scan_argv() -> list[str]:
    """The shell words of ``security:kics:iac``'s ``Run KICS`` step."""
    run = _workflow_job_step(".github/workflows/security.yml", "security-kics-iac", "Run KICS")[
        "run"
    ]
    return shlex.split(run.replace("\\\n", " "), comments=True)


def test_kics_fails_on_critical_and_high_findings() -> None:
    """KICS fails only on the severities ``--fail-on`` lists, and a flag on the command
    line replaces ``.kics.yaml``'s ``fail-on`` list (its BindFlags reads the config only
    for flags not given), so ``--fail-on high`` let a CRITICAL finding pass; KICS v2.1.20
    has CRITICAL CloudFormation queries, such as S3 Bucket Access to Any Principal."""
    argv = _kics_scan_argv()
    config = yaml.safe_load(_read(".github/config/.kics.yaml"))

    assert argv[argv.index("--config") + 1] == ".github/config/.kics.yaml"
    assert set(argv[argv.index("--fail-on") + 1].split(",")) == {"critical", "high"}
    assert set(config["fail-on"]) == {"critical", "high"}


_KICS_LISTING_STEP = "List every tracked Dockerfile for KICS"
#: Every Dockerfile in the repository: the service images, the CLI container,
#: the dashboard and the two container Lambdas.
_TRACKED_DOCKERFILES = {
    "Dockerfile.dashboard",
    "Dockerfile.cli",
    "service_images/Dockerfile.service",
    "lambda/helm-installer/Dockerfile",
    "lambda/tls-certificate-manager/Dockerfile",
}


def _kics_listing_script() -> str:
    return str(
        _workflow_job_step(
            ".github/workflows/security.yml", "security-kics-iac", _KICS_LISTING_STEP
        )["run"]
    )


def _kics_reads_as_a_dockerfile(name: str) -> bool:
    """KICS v2.2.1's rule for a file it can tell is a Dockerfile from its name alone.

    ``isDockerfileExtension`` in ``pkg/utils/get_extension.go`` lower-cases the
    base name and accepts ``dockerfile``, any name starting with ``dockerfile.``,
    and any name ending in ``.dockerfile``. Its content-based rules (``.ubi8``,
    ``.debian``, extensionless files and files under a ``docker``/``dockerfiles``
    directory that start with ``FROM``) are left out: no listed name relies on them.
    """
    base = name.rsplit("/", 1)[-1].lower()
    return base == "dockerfile" or base.startswith("dockerfile.") or base.endswith(".dockerfile")


def _list_dockerfiles(
    checkout: Path, tmp_path: Path
) -> tuple[subprocess.CompletedProcess[str], str]:
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir(exist_ok=True)
    github_env = tmp_path / "github-env"
    github_env.write_text("", encoding="utf-8")
    result = subprocess.run(
        ["bash", "-c", _kics_listing_script()],
        cwd=checkout,
        env={**os.environ, "RUNNER_TEMP": str(runner_temp), "GITHUB_ENV": str(github_env)},
        capture_output=True,
        text=True,
        check=False,
    )
    return result, github_env.read_text(encoding="utf-8")


def _git_checkout(checkout: Path, tracked: list[str], untracked: tuple[str, ...] = ()) -> None:
    for index, name in enumerate([*tracked, *untracked]):
        (checkout / name).parent.mkdir(parents=True, exist_ok=True)
        (checkout / name).write_text(f"# {index}\nFROM scratch\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)
    subprocess.run(["git", "-C", str(checkout), "add", "--", *tracked], check=True)


def test_kics_scans_cdk_out_and_every_listed_dockerfile_in_place() -> None:
    steps = [
        step.get("name")
        for step in yaml.safe_load(_read(".github/workflows/security.yml"))["jobs"][
            "security-kics-iac"
        ]["steps"]
    ]
    argv = _kics_scan_argv()

    assert steps.index("cdk synth") < steps.index("Run KICS")
    assert steps.index(_KICS_LISTING_STEP) < steps.index("Run KICS")
    assert argv[argv.index("-p") + 1] == "cdk.out,${KICS_DOCKERFILES}"


def test_kics_reads_every_tracked_dockerfile_by_its_name() -> None:
    """Why the job passes the Dockerfiles as they are: KICS v2.2 reads every one of
    them by name, where v2.1 read only the container Lambdas' and the job scanned
    renamed copies of the rest."""
    assert all(_kics_reads_as_a_dockerfile(name) for name in _TRACKED_DOCKERFILES)
    assert _kics_reads_as_a_dockerfile("images/app.dockerfile")
    assert not _kics_reads_as_a_dockerfile("service_images/README.md")
    assert not _kics_reads_as_a_dockerfile(".dockerignore")


def test_the_kics_listing_selects_every_tracked_dockerfile() -> None:
    """The step's pathspec, run in this checkout, names every tracked Dockerfile, and
    only those: the files whose name starts with Dockerfile, as hadolint lints them."""
    pathspec = re.search(r"git ls-files -z -- (\S+)", _kics_listing_script())
    assert pathspec is not None
    selected = subprocess.run(
        ["git", "ls-files", "-z", "--", *shlex.split(pathspec.group(1))],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split("\0")
    tracked = subprocess.run(
        ["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout.split("\0")

    assert set(filter(None, selected)) == {
        path for path in tracked if path.rsplit("/", 1)[-1].startswith("Dockerfile")
    }
    assert set(selected) >= _TRACKED_DOCKERFILES


@pytest.mark.skipif(shutil.which("bash") is None, reason="the workflow step is a bash script")
def test_the_kics_listing_passes_each_tracked_dockerfile_to_the_scan(tmp_path: Path) -> None:
    checkout = tmp_path / "checkout"
    tracked = sorted({*_TRACKED_DOCKERFILES, "odd dir/Dockerfile.with space"})
    others = ["service_images/README.md", "docs/dockerfile.md", ".dockerignore"]
    # The build directory's copy stays untracked, as build-lambda-package leaves it.
    _git_checkout(checkout, [*tracked, *others], ["lambda/helm-installer-build/Dockerfile"])

    result, github_env = _list_dockerfiles(checkout, tmp_path)

    assert result.returncode == 0, result.stderr
    assert github_env.splitlines() == [f"KICS_DOCKERFILES={','.join(tracked)}"]
    for path in tracked:
        assert _kics_reads_as_a_dockerfile(path)
        assert f"Scanning {path}" in result.stdout
    assert not (checkout / "kics-dockerfiles").exists()


@pytest.mark.skipif(shutil.which("bash") is None, reason="the workflow step is a bash script")
@pytest.mark.parametrize("name", ["odd,dir/Dockerfile", "Dockerfile.new\nline"])
def test_the_kics_listing_refuses_a_path_it_cannot_pass(tmp_path: Path, name: str) -> None:
    """-p splits its value on commas, and a newline would end the GITHUB_ENV line and
    start another variable: either one fails the step instead of changing the scan."""
    checkout = tmp_path / "checkout"
    _git_checkout(checkout, ["Dockerfile.cli", name])

    result, github_env = _list_dockerfiles(checkout, tmp_path)

    assert result.returncode == 1
    assert "Cannot pass " in result.stderr
    assert github_env == ""


@pytest.mark.skipif(shutil.which("bash") is None, reason="the workflow step is a bash script")
def test_the_kics_listing_fails_when_it_finds_no_dockerfile(tmp_path: Path) -> None:
    """An empty selection is a broken step, not a clean scan."""
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "README.md").write_text("no Dockerfile here\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)
    subprocess.run(["git", "-C", str(checkout), "add", "README.md"], check=True)

    result, github_env = _list_dockerfiles(checkout, tmp_path)

    assert result.returncode == 1
    assert "No tracked Dockerfile found; failing instead of scanning none." in result.stderr
    assert github_env == ""


def test_npm_audit_retries_a_registry_operational_error() -> None:
    """`npm audit`'s advisory-bulk fetch against registry.npmjs.org has
    returned a transient 503, which npm reports as {"error": {...}} instead
    of a real {"vulnerabilities": {...}} report. That single unlucky fetch
    must not fail the job the way it did in CI — it is retried before the
    checker script ever sees the report."""
    step = _workflow_job_step(
        ".github/workflows/security.yml",
        "security-npm-audit",
        "Install and audit every locked npm graph",
    )
    body = step["run"]

    assert "AUDIT_ATTEMPTS" in step.get("env", {})
    assert re.search(r"npm audit .*--json", body, re.DOTALL)
    assert "isinstance(data.get('error'), dict)" in body
    assert 'sleep "$AUDIT_RETRY_DELAY"' in body
    # The retry loop must run before the exact/expiring checker, so a
    # transient fetch failure never reaches the finding-comparison logic.
    retry_index = body.index("while true; do")
    checker_index = body.index("check_npm_audit.py")
    assert retry_index < checker_index


#: Root ``overrides`` and the reason each exists: the direct dependency that
#: pins the vulnerable version exactly, and the fixed line the override lifts
#: it to. None is needed today. The smol-toml and markdown-it overrides retired
#: with markdownlint-cli2 0.24.0, and the re2js one (GHSA-gg6h-894w-4m9c,
#: fixed in 2.8.7) with markdownlint-cli2 0.24.1, whose markdownlint 0.42.1
#: requests re2js 2.9.1 itself.
_ROOT_NPM_OVERRIDES: dict[str, tuple[str, tuple[int, int, int]]] = {}


def test_root_npm_overrides_are_exact_and_still_needed() -> None:
    """``overrides`` lifts a transitive package to an advisory's fixed release
    when the direct dependency pins the vulnerable version exactly (see
    ``_ROOT_NPM_OVERRIDES``). Each override must be an exact version, must have
    taken effect in the lock, and must be removed once the direct dependency
    requests the fixed line itself -- an override that outlives its reason is
    an invisible pin the monthly drift scan does not watch."""
    manifest = json.loads(_read("package.json"))
    lock = json.loads(_read("package-lock.json"))
    packages = lock["packages"]
    overrides = manifest.get("overrides") or {}
    assert set(overrides) == set(_ROOT_NPM_OVERRIDES), (
        "document every new root override in _ROOT_NPM_OVERRIDES with the advisory it lifts"
    )
    for name, version in overrides.items():
        assert re.fullmatch(r"\d+\.\d+\.\d+", version), f"override {name} must be exact"
        assert packages[f"node_modules/{name}"]["version"] == version, (
            f"override {name}={version} did not take effect; refresh package-lock.json"
        )
        dependent, fixed_line = _ROOT_NPM_OVERRIDES[name]
        assert tuple(int(part) for part in version.split(".")) >= fixed_line, (
            f"override {name}={version} is below the advisory's fixed release"
        )
        # The direct dependency that made the override necessary. When this
        # assertion trips, drop the override and the lock entry follows upstream.
        requested = packages[f"node_modules/{dependent}"]["dependencies"][name]
        assert tuple(int(part) for part in requested.split(".")) < fixed_line, (
            f"{dependent} now requests {name} {requested}; "
            f"remove the {name} override from package.json"
        )


def _job_env_pins(workflow: dict) -> dict[str, dict[str, str]]:
    """Map job name -> its job-level ``env`` pins (``*_VERSION`` / ``*_SHA256``).

    Job-scoped rather than workflow-scoped on purpose: this repo pins CI
    tooling per job so each one declares what it installs, which means the
    same pin name can legitimately appear several times — and can therefore
    silently disagree.
    """
    pins: dict[str, dict[str, str]] = {}
    for name, job in (workflow.get("jobs") or {}).items():
        env = (job or {}).get("env") or {}
        pins[name] = {
            key: str(value) for key, value in env.items() if key.endswith(("_VERSION", "_SHA256"))
        }
    return pins


def test_repeated_workflow_pins_agree_across_jobs() -> None:
    """A tool pinned by more than one job must be pinned to ONE value.

    integration-tests.yml installs the same tooling in several jobs (Helm in
    charts-valid and examples-smoke; Calico in cluster-e2e and
    examples-smoke), and the per-step checksum tests elsewhere in this file
    are substring assertions — they are satisfied by the FIRST matching
    declaration and cannot see a second one that drifted. Two jobs running
    different Calico builds would mean two different NetworkPolicy engines
    enforcing the manifests CI claims to validate, and a version/checksum
    pair that disagrees across jobs fails the download instead, which reads
    as a flake rather than a pinning mistake.

    Checks every ``*_VERSION`` / ``*_SHA256`` pin generically so tooling
    added later inherits the guarantee without a new test.
    """
    workflow = yaml.safe_load(_read(".github/workflows/integration-tests.yml"))
    pins = _job_env_pins(workflow)

    values_by_pin: dict[str, dict[str, set[str]]] = {}
    for job_name, job_pins in pins.items():
        for pin_name, value in job_pins.items():
            values_by_pin.setdefault(pin_name, {}).setdefault(value, set()).add(job_name)

    disagreements = {
        pin_name: {value: sorted(jobs) for value, jobs in by_value.items()}
        for pin_name, by_value in values_by_pin.items()
        if len(by_value) > 1
    }
    assert not disagreements, (
        "workflow pins disagree across jobs in integration-tests.yml "
        f"(bump every declaration together): {disagreements}"
    )

    # Tooling installed by MORE than one job is single-sourced at the
    # workflow-level env block instead of repeated per job. Guard both
    # halves of that scheme: the shared declarations exist exactly there,
    # and no job-level env shadows one of them — a shadow would silently
    # fork the value while still reading as "pinned" in review.
    workflow_env = workflow.get("env") or {}
    shared_pins = {"KIND_VERSION", "KIND_NODE_IMAGE", "CALICO_VERSION", "CALICO_SHA256"}
    missing = shared_pins - set(workflow_env)
    assert not missing, (
        f"shared kind/Calico pins missing from the workflow-level env block: {sorted(missing)}"
    )
    shadows = {
        job_name: sorted(shared_pins & set(job_pins))
        for job_name, job_pins in pins.items()
        if shared_pins & set(job_pins)
    }
    assert not shadows, (
        "job-level env re-declares a workflow-level shared pin (the shadow "
        f"wins inside that job and can drift unseen): {shadows}"
    )


def _installs_calico(step: dict) -> bool:
    """The step installs Calico: the shared script, or an inline download."""
    run = step.get("run") or ""
    return "install-calico.sh" in run or "projectcalico/calico" in run


def test_every_calico_installing_job_pins_version_and_checksum() -> None:
    """Every job that installs Calico must resolve both of its pins.

    The pins live once, in the workflow-level ``env`` block, which inherits
    into every job — the historical failure mode (a job curling the manifest
    while the pins sat in a *different job's* env, expanding
    ``${CALICO_VERSION}`` to an empty string) cannot recur as long as the
    workflow-level declarations exist and every kind-action step references
    the same single source rather than carrying a literal copy.
    """
    workflow = yaml.safe_load(_read(".github/workflows/integration-tests.yml"))
    workflow_env = workflow.get("env") or {}

    installing_jobs = [
        name
        for name, job in workflow["jobs"].items()
        if any(_installs_calico(step) for step in job.get("steps") or [])
    ]
    assert installing_jobs, "no job installs Calico — has the CNI setup moved?"

    assert "CALICO_VERSION" in workflow_env, "CALICO_VERSION missing from workflow-level env"
    assert "CALICO_SHA256" in workflow_env, "CALICO_SHA256 missing from workflow-level env"

    # The kind-action steps must reference the shared declarations, not
    # carry literal version/node-image copies that can drift per job.
    kind_steps = [
        (job_name, step)
        for job_name, job in workflow["jobs"].items()
        for step in job.get("steps") or []
        if str(step.get("uses", "")).startswith("helm/kind-action")
    ]
    assert kind_steps, "no kind-action steps found — has cluster creation moved?"
    for job_name, step in kind_steps:
        with_ = step.get("with") or {}
        assert with_.get("version") == "${{ env.KIND_VERSION }}", (
            f"{job_name} pins the kind binary inline instead of referencing "
            "the workflow-level KIND_VERSION"
        )
        assert with_.get("node_image") == "${{ env.KIND_NODE_IMAGE }}", (
            f"{job_name} pins the kind node image inline instead of referencing "
            "the workflow-level KIND_NODE_IMAGE"
        )


def test_kind_clusters_without_a_default_cni_install_one() -> None:
    """Using the Calico kind config obliges the job to install Calico.

    kind-calico.yaml sets ``disableDefaultCNI: true``, so the control plane
    cannot go Ready until a CNI is installed. A job that adopts the config
    without the install step hangs instead of failing with a clear cause.
    """
    workflow = yaml.safe_load(_read(".github/workflows/integration-tests.yml"))

    for job_name, job in workflow["jobs"].items():
        steps = job.get("steps") or []
        uses_calico_config = any(
            str(step.get("uses", "")).startswith("helm/kind-action")
            and "kind-calico.yaml" in str((step.get("with") or {}).get("config", ""))
            for step in steps
        )
        if not uses_calico_config:
            continue
        assert any(_installs_calico(step) for step in steps), (
            f"{job_name} creates a kind cluster with the default CNI disabled "
            "but never installs Calico"
        )


def test_pre_commit_ruff_hooks_skip_generated_trees_and_keep_pyprojects_excludes() -> None:
    """pre-commit matches a hook's ``exclude`` with ``re.search``
    against repository-relative paths, so the old ``'/(\\.venv|cdk\\.out|...)/'``
    needed a slash before ``.venv`` and never matched a top-level path. The
    ruff hook's ``--exclude`` args replaced ``[tool.ruff] exclude`` instead of
    extending it (ruff-pre-commit's entries already pass ``--force-exclude``,
    so pyproject's list applies to the files pre-commit passes)."""
    config = yaml.safe_load(_read(".pre-commit-config.yaml"))
    hooks = {
        hook["id"]: hook
        for repo in config["repos"]
        if repo["repo"] == "https://github.com/astral-sh/ruff-pre-commit"
        for hook in repo["hooks"]
    }
    # ``ruff-check``, not ``ruff``: ruff-pre-commit keeps ``ruff`` only as a
    # legacy alias of the check hook.
    assert set(hooks) == {"ruff-format", "ruff-check"}
    for hook_id, hook in hooks.items():
        exclude = re.compile(hook["exclude"])
        for generated in (
            ".venv/lib/python3.14/site-packages/x.py",
            "cdk.out/asset.0123/handler.py",
            "lambda/helm-installer-build/handler.py",
            "lambda/kubectl-applier-simple-build/handler.py",
        ):
            assert exclude.search(generated), (hook_id, generated)
        for authored in ("lambda/helm-installer/handler.py", "gco/services/api.py", "app.py"):
            assert not exclude.search(authored), (hook_id, authored)
        assert not any(
            arg == "--exclude" or arg.startswith("--exclude=") for arg in hook.get("args", [])
        ), f"{hook_id}: a CLI --exclude replaces [tool.ruff] exclude"


def test_pre_commit_comments_name_real_ci_jobs() -> None:
    """The mypy hook's comment named lint:typecheck-stacks, a job that no
    longer exists; every CI job the config names must exist."""
    names = {
        job["name"] for job in yaml.safe_load(_read(".github/workflows/lint.yml"))["jobs"].values()
    }
    mentioned = set(re.findall(r"\b(lint:[a-z0-9:-]+) job\b", _read(".pre-commit-config.yaml")))
    assert mentioned, "the mypy hook's comment names the CI job that checks gco/stacks/"
    assert mentioned <= names, sorted(mentioned - names)


_LOCK_PIN_LINE = re.compile(r"([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s;\\]+)")


def _lock_pins() -> dict[str, str]:
    """``requirements-lock.txt`` as {canonical name: version}."""
    pins: dict[str, str] = {}
    for line in _read("requirements-lock.txt").splitlines():
        match = _LOCK_PIN_LINE.match(line)
        if match:
            pins[re.sub(r"[-_.]+", "-", match.group(1)).lower()] = match.group(2)
    return pins


def test_pre_commit_hooks_run_the_versions_ci_runs() -> None:
    """A hook on another version than CI's lints differently: the markdownlint
    hook sat at v0.24.0 while package.json (what `lint:markdownlint:md` installs)
    had moved to 0.24.2. Each hook repository is held to the one pin CI reads,
    and a new hook repository has to be given one here."""
    config = yaml.safe_load(_read(".pre-commit-config.yaml"))
    revs = {repo["repo"]: repo["rev"] for repo in config["repos"]}
    lock = _lock_pins()
    npm = json.loads(_read("package.json"))["devDependencies"]
    assert revs == {
        "https://github.com/astral-sh/ruff-pre-commit": f"v{lock['ruff']}",
        "https://github.com/pre-commit/mirrors-mypy": f"v{lock['mypy']}",
        "https://github.com/adrienverge/yamllint": f"v{lock['yamllint']}",
        "https://github.com/DavidAnson/markdownlint-cli2": f"v{npm['markdownlint-cli2']}",
    }


def test_pre_commit_mypy_stubs_are_pinned_to_the_lock() -> None:
    """Unpinned stubs resolve to whatever PyPI has when the hook environment is
    built, so two contributors could type-check against different stubs."""
    config = yaml.safe_load(_read(".pre-commit-config.yaml"))
    (hook,) = (
        hook
        for repo in config["repos"]
        if repo["repo"] == "https://github.com/pre-commit/mirrors-mypy"
        for hook in repo["hooks"]
    )
    lock = _lock_pins()
    dependencies = hook["additional_dependencies"]
    assert dependencies, "the mypy hook installs its stub packages"
    for dependency in dependencies:
        name, separator, version = dependency.partition("==")
        assert separator, f"{dependency}: pin it to its requirements-lock.txt version"
        canonical = re.sub(r"[-_.]+", "-", name).lower()
        assert lock.get(canonical) == version, (
            f"{dependency}: requirements-lock.txt pins {canonical}=={lock.get(canonical)}"
        )


def test_tests_readme_names_real_ci_jobs() -> None:
    """tests/README.md named lint:typecheck, lint:typecheck-stacks and
    lint:typecheck-lambda, integration:lambda, test:fresh-install and
    test:cdk-config-matrix, none of which exist. Every CI job it names in
    backticks must be a job some workflow defines."""
    names: set[str] = set()
    for workflow in sorted((ROOT / ".github/workflows").glob("*.yml")):
        jobs = yaml.safe_load(workflow.read_text(encoding="utf-8")).get("jobs") or {}
        for job in jobs.values():
            # Drop a matrix suffix: "unit:pytest:core (shard ${{ matrix.shard }}/5)".
            names.add(re.split(r" \(| \$\{\{", str(job.get("name", "")))[0])
    # The job-name categories (unit, integration, lint, ...), plus the GitLab-era "test".
    categories = {name.split(":")[0] for name in names if ":" in name} | {"test"}
    mentioned = {
        token
        for token in re.findall(
            r"`([a-z][a-z0-9-]*:[a-z0-9][a-z0-9:-]*)`", _read("tests/README.md")
        )
        if token.split(":")[0] in categories
    }
    assert {
        "lint:mypy:strict",
        "lint:mypy:stacks",
        "lint:mypy:lambda",
        "integration:lambda:imports",
    } <= mentioned
    assert mentioned <= names, sorted(mentioned - names)


def test_queue_processor_docs_name_the_floci_emulator_not_moto() -> None:
    """integration:docker:queue-processor consumes from the Floci service
    container; four job descriptions still said it ran against moto's SQS
    server."""
    workflow = yaml.safe_load(_read(".github/workflows/integration-tests.yml"))
    services = workflow["jobs"]["integration-docker-queue-processor"]["services"]
    assert services["floci"]["image"].startswith("floci/floci:")
    for relative in (
        ".github/CI.md",
        ".github/workflows/README.md",
        ".github/scripts/README.md",
        ".github/workflows/integration-tests.yml",
    ):
        assert not re.search(r"moto[- ]SQS", _read(relative), re.IGNORECASE), relative


def test_composite_action_descriptions_never_name_a_stale_pin() -> None:
    """A composite action's description named an older release of the action
    it wraps than the one its steps pin (build-push-action
    v7.3.0 against v7.4.0, setup-buildx-action v4.2.0 against v4.4.1,
    upload-artifact v7.0.1 against v7.0.2). A description may name the action
    without a version; a version it names must be the pinned one."""
    pinned_use = re.compile(r"uses:\s*([\w.-]+/[\w.-]+)@[0-9a-f]{40}\s+#\s*(v\d+(?:\.\d+)*)")
    checked = 0
    for action in sorted((ROOT / ".github/actions").glob("*/action.yml")):
        text = action.read_text(encoding="utf-8")
        description = yaml.safe_load(text)["description"]
        for repository, version in set(pinned_use.findall(text)):
            named = re.findall(rf"{re.escape(repository)}@(v\d+(?:\.\d+)*)", description)
            assert set(named) <= {version}, (
                f"{action.parent.name}: {repository} {named} != {version}"
            )
            checked += 1
    assert checked >= 3


def test_action_pins_quoted_in_the_docs_are_the_pins_ci_uses() -> None:
    """Usage snippets in the Markdown docs quoted action releases CI had moved
    on from (setup-node v7.0.0 against v7.2.0, setup-python v7.0.0 against
    v7.1.0, configure-aws-credentials v6.2.4 against v6.3.2 and kind-action
    v1.15.0 against v1.15.2), so a job copied from a README pinned an older
    release than the workflows run. Every ``uses: <action>@<sha>  # <version>``
    a tracked Markdown file quotes must be a pin a workflow or a composite
    action uses."""
    pinned_use = re.compile(r"uses:\s*([\w./-]+@[0-9a-f]{40})\s+#\s*(v\d+(?:\.\d+)*)")
    sources = [
        *sorted((ROOT / ".github/workflows").glob("*.yml")),
        *sorted((ROOT / ".github/actions").glob("*/action.yml")),
    ]
    current = {
        pin for source in sources for pin in pinned_use.findall(source.read_text(encoding="utf-8"))
    }
    assert len(current) >= 10, f"sanity floor: only found {sorted(current)}"
    tracked = subprocess.run(
        ["git", "ls-files", "-z", "--", "*.md"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split("\0")
    quoted = 0
    stale = []
    for relative in filter(None, tracked):
        path = ROOT / relative
        if not path.is_file():
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            for pin in pinned_use.findall(line):
                quoted += 1
                if pin not in current:
                    stale.append(f"{relative}:{number}: {pin[0]}  # {pin[1]}")
    assert quoted >= 5, f"sanity floor: only {quoted} pinned actions quoted in the docs"
    assert not stale, (
        "these docs quote an action pin no workflow uses; copy the current "
        "`uses:` line from .github/workflows/:\n  " + "\n  ".join(stale)
    )


def test_ci_md_names_every_permission_beyond_contents_read() -> None:
    """The permissions bullet in .github/CI.md listed some grants and not
    others (cve-scan's issues: write, pr-type-label's
    pull-requests: write and CodeQL's security-events: write were missing).
    Every grant beyond contents: read must be named with its workflow. The
    bullet is written one sentence per line, so it runs from its ``-`` line
    through the indented lines under it."""
    lines = _read(".github/CI.md").splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("- `permissions:`"))
    end = start + 1
    while end < len(lines) and lines[end].startswith("  "):
        end += 1
    bullet = "\n".join(lines[start:end])
    missing = []
    for workflow_path in sorted((ROOT / ".github/workflows").glob("*.yml")):
        workflow = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
        grants = [workflow.get("permissions") or {}]
        grants += [job.get("permissions") or {} for job in (workflow.get("jobs") or {}).values()]
        for grant in grants:
            for scope, level in grant.items():
                if (scope, level) == ("contents", "read") or level == "none":
                    continue
                if f"`{workflow_path.name}`" not in bullet or f"`{scope}: {level}`" not in bullet:
                    missing.append(f"{workflow_path.name}: {scope}: {level}")
    assert not missing, missing


_HELM_COMMAND = re.compile(
    r"(?:^|[\s;&|(])helm\s+(?:repo|template|install|upgrade|show|search|pull|dependency)\b",
    re.MULTILINE,
)


def test_jobs_that_run_helm_install_the_installer_pinned_helm_first() -> None:
    """``grafana-dashboards.yml`` rendered kube-prometheus-stack with
    whatever helm the runner image shipped, while every other job installs the
    authenticated Helm release lambda/helm-installer/Dockerfile pins. Any job
    step that runs helm must come after a step that downloads that release
    and checks its SHA-256."""
    offenders = []
    for path in sorted((ROOT / ".github/workflows").glob("*.yml")):
        workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
        for job_id, job in (workflow.get("jobs") or {}).items():
            installed = False
            for step in job.get("steps") or []:
                run = step.get("run") or ""
                if "get.helm.sh/helm-${HELM_VERSION}" in run and "sha256sum -c" in run:
                    installed = True
                elif "docker run" in run and "helm-installer:ci" in run:
                    continue  # the installer image's own, Dockerfile-pinned helm
                elif _HELM_COMMAND.search(run) and not installed:
                    offenders.append(f"{path.name}:{job_id}:{step.get('name')}")
    assert not offenders, offenders
    assert "extract_helm_installer_pins" in _read(".github/workflows/grafana-dashboards.yml")


def _all_steps(document: dict | None) -> list[dict]:
    """Every step of a workflow's jobs, or of a composite action."""
    if not isinstance(document, dict):
        return []
    steps = list((document.get("runs") or {}).get("steps") or [])
    for job in (document.get("jobs") or {}).values():
        steps.extend(job.get("steps") or [])
    return [step for step in steps if isinstance(step, dict)]


def test_ci_installs_uv_at_the_dockerfile_cli_pin() -> None:
    """Four jobs ran ``pip install uv`` (whatever PyPI served)
    while Dockerfile.cli pins UV_VERSION and the deps scan tracks that pin.
    Every uv install goes through use-pinned-uv.sh, which reads it."""
    installs = []
    for path in sorted((ROOT / ".github").rglob("*.yml")):
        for step in _all_steps(yaml.safe_load(path.read_text(encoding="utf-8"))):
            run = step.get("run") or ""
            assert not re.search(r"pip install\s+['\"]?uv\b", run), f"{path}: {run}"
            if "use-pinned-uv.sh" in run:
                installs.append(path.name)
    assert sorted(installs) == ["integration-tests.yml"] * 3 + ["unit-tests.yml"]
    assert re.search(r"^ARG UV_VERSION=\d+\.\d+\.\d+$", _read("Dockerfile.cli"), re.MULTILINE)


def test_pip_audit_is_pinned_and_audits_the_lock_once() -> None:
    """``pip-audit`` was installed unpinned and run twice over the
    same lock, each run resolving the lock into a fresh virtualenv. One
    --no-deps --disable-pip run over the fully pinned lock now writes the
    report and decides the job."""
    job = yaml.safe_load(_read(".github/workflows/security.yml"))["jobs"]["security-pip-audit-deps"]
    assert re.fullmatch(r"\d+\.\d+\.\d+", job["env"]["PIP_AUDIT_VERSION"])
    runs = "\n".join(step.get("run") or "" for step in job["steps"])
    assert 'pip install -c requirements-lock.txt "pip-audit==${PIP_AUDIT_VERSION}"' in runs
    audits = re.findall(r"^\s*pip-audit -r requirements-lock\.txt[^\n]*", runs, re.MULTILINE)
    assert len(audits) == 1, audits
    assert "--no-deps --disable-pip" in audits[0]
    assert "--output pip-audit-report.json" in runs
    assert "|| true" not in runs
    # Every requirement in the lock is an exact pin, which --no-deps needs.
    requirements = [
        line
        for line in _read("requirements-lock.txt").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    assert requirements
    assert all(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*==\S+", line) for line in requirements)


def test_cfn_lint_is_pinned_and_installed_against_the_lock() -> None:
    """``unit:cdk:partitions`` installs exactly ``CFN_LINT_VERSION``, its transitive
    dependencies constrained by the lock like pip-audit's, after the locked install.
    tests/test_partition_synthesis.py checks the installed version at run time."""
    job = yaml.safe_load(_read(".github/workflows/unit-tests.yml"))["jobs"]["unit-cdk-partitions"]
    assert re.fullmatch(r"\d+\.\d+\.\d+", job["env"]["CFN_LINT_VERSION"])
    runs = "\n".join(step.get("run") or "" for step in job["steps"])
    assert 'pip install -c requirements-lock.txt "cfn-lint==${CFN_LINT_VERSION}"' in runs
    assert runs.index("pip install -r requirements-lock.txt") < runs.index("cfn-lint==")


def test_cve_scan_job_installs_nothing_trivy_does_not_need() -> None:
    """The cve-scan job installed the project's security extra
    although it only runs Trivy, which reads requirements-lock.txt itself."""
    job = yaml.safe_load(_read(".github/workflows/cve-scan.yml"))["jobs"]["cve-scan"]
    for step in job["steps"]:
        assert "pip install" not in (step.get("run") or ""), step.get("name")
        assert not str(step.get("uses", "")).startswith("actions/setup-python@")


def test_every_kind_calico_install_runs_the_one_script() -> None:
    """The Calico install was copied into three kind jobs and
    the copies diverged (two lost the calico-node describe diagnostics and
    the retry log line). All three now run .github/scripts/install-calico.sh,
    which keeps the authenticated download, the retried rollout wait and the
    fullest diagnostics (tests/BATS/test_install_calico.bats runs it)."""
    workflow_text = _read(".github/workflows/integration-tests.yml")
    workflow = yaml.safe_load(workflow_text)
    steps = {
        job_id: step
        for job_id, job in workflow["jobs"].items()
        for step in job.get("steps") or []
        if step.get("name") == "Install Calico for NetworkPolicy enforcement"
    }
    assert set(steps) == {
        "integration-kind-cluster-e2e",
        "integration-kind-cost-pipeline",
        "integration-kind-examples-smoke",
    }
    for job_id, step in steps.items():
        assert step["run"].strip() == "bash .github/scripts/install-calico.sh", job_id
    # The pins stay the workflow-level env the script reads.
    assert re.fullmatch(r"v\d+\.\d+\.\d+", workflow["env"]["CALICO_VERSION"])
    assert re.fullmatch(r"[0-9a-f]{64}", workflow["env"]["CALICO_SHA256"])
    assert "projectcalico/calico/" not in workflow_text
    script = _read(".github/scripts/install-calico.sh")
    download = script[script.index("curl --fail") : script.index("sha256sum -c -")]
    for option in ("--connect-timeout 15", "--max-time 60", "--retry 3", "--retry-all-errors"):
        assert option in download, option
    assert "projectcalico/calico/${CALICO_VERSION}/manifests/calico.yaml" in download
    for diagnostic in (
        "get pods -o wide",
        "describe daemonset/calico-node",
        "describe pods -l k8s-app=calico-node",
        "get events --sort-by=.lastTimestamp",
    ):
        assert diagnostic in script, diagnostic
    assert 'echo "Retrying in ${delay}s..."' in script


def test_kind_queue_processor_job_renders_every_non_role_token() -> None:
    """The kind job renders post-helm-sqs-consumer.yaml into a plain Job.

    Every token it does not list becomes ``ci-stub``, which is right only for
    the role ARNs the Job drops. A new token the consumer reads as a number
    (``{{MP_YAML_MAX_DEPTH}}``) crashed the queue processor at import time
    with ``int('ci-stub')`` until it was listed here.
    """
    workflow = _read(".github/workflows/integration-tests.yml")
    start = workflow.index('> "${RUNNER_TEMP}/ci-queue-processor-job.yaml"')
    block = workflow[start : workflow.index("manifest = Path(", start)]
    listed = set(re.findall(r'"(\{\{[A-Z0-9_]+\}\})":', block))
    manifest = _read("lambda/kubectl-applier-simple/manifests/post-helm-sqs-consumer.yaml")
    tokens = set(re.findall(r"\{\{[A-Z0-9_]+\}\}", manifest))
    unlisted = {token for token in tokens - listed if not token.endswith("_ROLE_ARN}}")}
    assert not unlisted, f"list these tokens in the kind queue-processor render: {sorted(unlisted)}"
