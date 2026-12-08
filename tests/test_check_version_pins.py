"""Tests for ``.github/scripts/check_version_pins.py``, the version-pin consistency check.

Some versions are written down in several files: ruff in ``pyproject.toml``,
the pre-commit hook and the CI step; the Node.js major in the Lambda runtime
constant, ``.nvmrc``, ``Dockerfile.dev`` and every ``package.json``; boto3
centrally and again per Lambda. The checker reads every copy and reports each
set that disagrees, naming the files and the values. ``lint:pins:consistency``
runs it on every pull request, and the monthly dependency scan renders its
``--format rows`` output as the Version Consistency table, so the rows asserted
here are the rows the report shows.

Each check runs against a small hand-built checkout whose copies all agree
(the only way to prove a clean result is a real verdict), then against the same
checkout with one copy moved. The last tests run against copies of the
committed files: the repository must be consistent, and moving any one real
copy must produce its finding, so a parser that stopped reading a file cannot
pass by finding nothing.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / ".github" / "scripts" / "check_version_pins.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_version_pins", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


pins = _load()

#: Obviously fabricated digests. Built at run time so that this file, which the
#: digest check scans in the real repository, holds no ``repo:tag@sha256:``
#: reference of its own.
DIGEST_A = "a" * 64
DIGEST_B = "b" * 64

TLS_MODULE = "gco/services/inference_monitor_tls.py"
SMOKE_JOB = "scripts/live_release_validation/manifests/slurm-smoke-job.yaml"


def _write(root: Path, relative: str, text: str) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _edit(root: Path, relative: str, old: str, new: str) -> None:
    path = root / relative
    text = path.read_text(encoding="utf-8")
    assert old in text, f"{relative} does not contain {old!r}"
    path.write_text(text.replace(old, new, 1), encoding="utf-8")


PYPROJECT = """\
[build-system]
requires = ["setuptools==84.0.0"]
build-backend = "setuptools.build_meta"

[project]
name = "fixture"
version = "0.0.0"
dependencies = [
    "boto3==1.40.0",
    "kubernetes==37.0.1",
    "pyyaml==6.0.3",
    "fastmcp[tasks]==4.1.4",
    "requests>=2",
]

[project.optional-dependencies]
lint = ["ruff==0.16.5", "yamllint==1.38.0"]
typecheck = ["mypy==2.4.1", "types-PyYAML==6.0.12.20261030", 7]
diagrams = ["ruff==0.16.5", "urllib3==2.8.0"]
"""

LOCK = """\
boto3==1.40.0
    # via fixture
cryptography==50.0.0
    # via fixture
kubernetes==37.0.1
mypy==2.4.1
pyyaml==6.0.3
ruff==0.16.5
urllib3==2.8.0
"""

PRECOMMIT = """\
repos:
  - repo: https://github.com/astral-sh/ruff-pre-commit
    rev: v0.16.5
    hooks:
      - id: ruff-format
  - repo: https://github.com/pre-commit/mirrors-mypy
    rev: v2.4.1
    hooks:
      - id: mypy
        additional_dependencies: [types-requests, types-PyYAML==6.0.12.20261030]
  - repo: https://github.com/adrienverge/yamllint
    rev: v1.38.0
    hooks:
      - id: yamllint
  - repo: https://github.com/DavidAnson/markdownlint-cli2
    rev: v0.24.2
    hooks:
      - id: markdownlint-cli2
  - repo: https://github.com/pre-commit/pre-commit-hooks
    rev: v6.0.0
    hooks:
      - id: trailing-whitespace
  - repo: local
    hooks:
      - id: check-something
        entry: true
        language: system
"""

LINT_WORKFLOW = """\
name: Lint
env:
  ACTIONLINT_VERSION: "1.7.12"
jobs:
  ruff:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/setup-python@0000000000000000000000000000000000000000
        with:
          python-version-file: ".python-version"
      - name: ruff format --check
        uses: astral-sh/ruff-action@0000000000000000000000000000000000000000
        with:
          version: "0.16.5"
      - uses: astral-sh/ruff-action@0000000000000000000000000000000000000000
        with:
          version: "v0.16.5"
"""


def _integration_workflow() -> str:
    return f"""\
name: Integration
env:
  KIND_VERSION: "v0.33.0"
  KIND_NODE_IMAGE: "kindest/node:v1.37.0@sha256:{DIGEST_A}"
  CALICO_VERSION: "v3.33.0"
  CALICO_SHA256: "cccc"
jobs:
  e2e:
    runs-on: ubuntu-latest
    env:
      METRICS_SERVER_VERSION: "v0.9.1"
    steps:
      - name: Create kind cluster
        uses: helm/kind-action@0000000000000000000000000000000000000000
        with:
          version: ${{{{ env.KIND_VERSION }}}}
          node_image: ${{{{ env.KIND_NODE_IMAGE }}}}
  smoke:
    runs-on: ubuntu-latest
    steps:
      - name: Install Helm
        env:
          RELEASE: ${{{{ github.sha }}}}
        run: echo
      - uses: helm/kind-action@0000000000000000000000000000000000000000
        with:
          version: ${{{{ env.KIND_VERSION }}}}
          node_image: ${{{{ env.KIND_NODE_IMAGE }}}}
"""


def build_checkout(root: Path) -> Path:
    """A small checkout in which every copy of every pin agrees."""
    _write(root, "pyproject.toml", PYPROJECT)
    _write(root, "requirements-lock.txt", LOCK)
    _write(root, ".pre-commit-config.yaml", PRECOMMIT)
    _write(root, ".python-version", "3.14\n")
    _write(root, ".nvmrc", "24\n")
    _write(
        root,
        "gco/stacks/constants.py",
        'LAMBDA_PYTHON_RUNTIME = "PYTHON_3_14"\nLAMBDA_NODEJS_RUNTIME: str = "NODEJS_24_X"\n',
    )
    _write(root, "cdk.json", json.dumps({"context": {"kubernetes_version": "1.37"}}))
    _write(
        root,
        "package.json",
        json.dumps(
            {
                "name": "tooling",
                "packageManager": "npm@12.0.2",
                "engines": {"node": "24.x"},
                "devDependencies": {"aws-cdk": "2.1140.0", "markdownlint-cli2": "0.24.2"},
            }
        ),
    )
    _write(
        root,
        "lambda/streaming/package.json",
        json.dumps(
            {
                "packageManager": "npm@12.0.2",
                "engines": {"node": ">=24 <25"},
                "dependencies": {"@aws-sdk/client-ssm": "3.1.0"},
            }
        ),
    )
    _write(
        root,
        "Dockerfile.dev",
        "FROM python:3.14.9-slim\n"
        "# ARG NODE_VERSION=v99 is a comment, not a pin\n"
        "ARG NODE_VERSION=v24.21.0\n"
        "ARG NPM_VERSION=12.0.2\n"
        "ARG CDK_VERSION=2.1140.0\n"
        "ARG KUBECTL_VERSION=v1.37.1  # matches the installer\n",
    )
    _write(
        root,
        "lambda/helm-installer/Dockerfile",
        "FROM public.ecr.aws/lambda/python:3.14\n"
        "RUN curl -fsSL https://get.helm.sh/helm-v4.2.4-linux-amd64.tar.gz -o /tmp/helm.tar.gz \\\n"
        f'    && echo "{DIGEST_A}  /tmp/helm.tar.gz" | sha256sum -c - \\\n'
        "    && curl -fsSL https://dl.k8s.io/release/v1.37.1/bin/linux/amd64/kubectl -o /tmp/kubectl \\\n"
        f'    && echo "{DIGEST_B}  /tmp/kubectl" | sha256sum -c -\n',
    )
    _write(root, "lambda/helm-installer/requirements.txt", "boto3==1.40.0\nPyYAML==6.0.3\n")
    _write(root, "lambda/tls/requirements.txt", "cryptography==50.0.0  # lock-only transitive\n")
    _write(root, "lambda/docs-only/requirements.txt", "# boto3 is in the Lambda runtime\n")
    _write(root, "lambda/solo/requirements.txt", "lambda-only-package==1.0.0\n")
    _write(root, ".github/workflows/lint.yml", LINT_WORKFLOW)
    _write(root, ".github/workflows/integration-tests.yml", _integration_workflow())
    _write(root, ".github/workflows/README.md", "python-version: 3.9 is prose, not a workflow\n")
    _write(
        root,
        ".github/actions/setup/action.yml",
        "name: setup\nruns:\n  using: composite\n  steps:\n"
        "    - uses: actions/setup-python@0000000000000000000000000000000000000000\n"
        "      with:\n        python-version-file: .python-version\n",
    )
    image = f"public.ecr.aws/docker/library/busybox:1.38.0@sha256:{DIGEST_A}"
    _write(root, "scripts/smoke.yaml", f"image: {image}\n")
    _write(root, "docs/notes.md", f"The smoke image is `{image}`.\n")
    _write(
        root,
        TLS_MODULE,
        "ENDPOINT_TLS_PROXY_IMAGE = (\n"
        '    "public.ecr.aws/docker/library/python:3.14.9-slim@"\n'
        f'    "sha256:{DIGEST_A}"\n'
        ")\n",
    )
    _write(
        root,
        SMOKE_JOB,
        "spec:\n  containers:\n    - name: probe\n"
        f"      image: docker.io/library/python:3.14.9-slim@sha256:{DIGEST_A}\n",
    )
    return root


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    return build_checkout(tmp_path / "checkout")


def rows(root: Path, check: Callable[..., list[object]] | None = None) -> list[str]:
    """The ``what|detail`` rows one check (or every check) reports for ``root``."""
    tree = pins.Checkout(root)
    findings = check(tree) if check else pins.collect_findings(tree)
    return [finding.as_row() for finding in findings]


# --- the consistent checkout --------------------------------------------------


def test_a_checkout_whose_copies_all_agree_has_no_findings(checkout: Path) -> None:
    assert rows(checkout) == []


def test_every_check_runs_in_the_documented_order() -> None:
    assert [check.__name__ for check in pins.CHECKS] == [
        "check_ruff",
        "check_precommit_hooks",
        "check_python_series",
        "check_node_major",
        "check_npm_version",
        "check_cdk_cli",
        "check_workflow_env_pins",
        "check_helm_kubectl",
        "check_kind_pins",
        "check_kubernetes_client",
        "check_build_system",
        "check_lambda_requirements",
        "check_tls_proxy_image",
        "check_image_digests",
    ]


# --- ruff and the other pre-commit hooks --------------------------------------


def test_ruff_names_every_copy_when_the_hook_moves_ahead(checkout: Path) -> None:
    _edit(checkout, ".pre-commit-config.yaml", "rev: v0.16.5", "rev: v0.17.0")
    assert rows(checkout, pins.check_ruff) == [
        "ruff (pyproject / pre-commit / lint action)|0.16.5 in pyproject.toml [lint], "
        "pyproject.toml [diagrams], .github/workflows/lint.yml (job ruff, ruff format --check), "
        ".github/workflows/lint.yml (job ruff, step 3); "
        "0.17.0 in .pre-commit-config.yaml (astral-sh/ruff-pre-commit rev)"
    ]


def test_ruff_reads_every_ruff_action_step(checkout: Path) -> None:
    _edit(checkout, ".github/workflows/lint.yml", 'version: "v0.16.5"', 'version: "0.16.4"')
    assert rows(checkout, pins.check_ruff) == [
        "ruff (pyproject / pre-commit / lint action)|0.16.5 in pyproject.toml [lint], "
        "pyproject.toml [diagrams], .pre-commit-config.yaml (astral-sh/ruff-pre-commit rev), "
        ".github/workflows/lint.yml (job ruff, ruff format --check); "
        "0.16.4 in .github/workflows/lint.yml (job ruff, step 3)"
    ]


def test_a_hook_pinned_by_commit_sha_is_not_compared(checkout: Path) -> None:
    _edit(checkout, ".pre-commit-config.yaml", "rev: v0.16.5", f"rev: {'ab12' * 10}")
    assert rows(checkout, pins.check_ruff) == []


def test_mypy_and_yamllint_hooks_follow_their_pyproject_pins(checkout: Path) -> None:
    _edit(checkout, ".pre-commit-config.yaml", "rev: v2.4.1", "rev: v2.5.0")
    _edit(checkout, ".pre-commit-config.yaml", "rev: v1.38.0", "rev: 1.37.1")
    assert rows(checkout, pins.check_precommit_hooks) == [
        "mypy (pyproject / pre-commit)|2.4.1 in pyproject.toml [typecheck]; "
        "2.5.0 in .pre-commit-config.yaml (pre-commit/mirrors-mypy rev)",
        "yamllint (pyproject / pre-commit)|1.38.0 in pyproject.toml [lint]; "
        "1.37.1 in .pre-commit-config.yaml (adrienverge/yamllint rev)",
    ]


def test_an_npm_hook_follows_the_package_json_pin(checkout: Path) -> None:
    _edit(checkout, ".pre-commit-config.yaml", "rev: v0.24.2", "rev: v0.24.0")
    assert rows(checkout, pins.check_precommit_hooks) == [
        "markdownlint-cli2 (package.json / pre-commit)|0.24.2 in package.json devDependencies; "
        "0.24.0 in .pre-commit-config.yaml (DavidAnson/markdownlint-cli2 rev)"
    ]


def test_an_exact_additional_dependency_follows_pyproject(checkout: Path) -> None:
    _edit(
        checkout, ".pre-commit-config.yaml", "types-PyYAML==6.0.12.20261030", "types-PyYAML==6.0.1"
    )
    assert rows(checkout, pins.check_precommit_hooks) == [
        "types-pyyaml (pyproject / pre-commit additional_dependencies)|"
        "6.0.12.20261030 in pyproject.toml [typecheck]; "
        "6.0.1 in .pre-commit-config.yaml (mypy additional_dependencies)"
    ]


def test_hooks_without_a_pinned_package_are_left_alone(checkout: Path) -> None:
    # A hook whose package nothing else pins, a rev that is a branch, a
    # malformed hooks list and a non-string dependency are all skipped.
    _edit(checkout, ".pre-commit-config.yaml", "rev: v1.38.0", "rev: main")
    _write(
        checkout,
        ".pre-commit-config.yaml",
        (checkout / ".pre-commit-config.yaml").read_text(encoding="utf-8")
        + "  - repo: https://github.com/example/odd\n    rev: v1.0.0\n    hooks: oops\n"
        + "  - not-a-mapping\n"
        + "  - repo: https://github.com/example/other\n    rev: v1.0.0\n"
        + "    hooks:\n      - not-a-mapping\n      - id: x\n        additional_dependencies: [7]\n",
    )
    assert rows(checkout, pins.check_precommit_hooks) == []


def test_a_missing_or_malformed_precommit_config_compares_nothing(checkout: Path) -> None:
    (checkout / ".pre-commit-config.yaml").unlink()
    assert rows(checkout, pins.check_ruff) == []
    _write(checkout, ".pre-commit-config.yaml", "repos: [unclosed\n")
    assert rows(checkout, pins.check_precommit_hooks) == []
    _write(checkout, ".pre-commit-config.yaml", "repos: none\n")
    assert pins.Checkout(checkout).precommit_repos() == []


@pytest.mark.parametrize(
    ("repository", "package"),
    [
        ("https://github.com/astral-sh/ruff-pre-commit", "ruff"),
        ("https://github.com/pre-commit/mirrors-mypy", "mypy"),
        ("https://github.com/adrienverge/yamllint.git", "yamllint"),
        ("https://github.com/DavidAnson/markdownlint-cli2/", "markdownlint-cli2"),
        ("local", "local"),
    ],
)
def test_hook_package_is_the_repository_name_without_mirror_affixes(
    repository: str, package: str
) -> None:
    assert pins._hook_package(repository) == package


@pytest.mark.parametrize(
    ("rev", "expected"),
    [
        ("v0.17.3", "0.17.3"),
        ("1.38.0", "1.38.0"),
        ("v1.0.0-rc.1", "1.0.0-rc.1"),
        ("main", None),
        ("0123456789abcdef0123456789abcdef01234567", None),
        ("1234567", None),
        (None, None),
    ],
)
def test_hook_rev_reads_versions_and_skips_shas_and_branches(
    rev: str | None, expected: str | None
) -> None:
    assert pins._hook_rev({"rev": rev}) == expected


# --- the Python series --------------------------------------------------------


def test_python_series_reports_a_stray_literal_and_the_runtime(checkout: Path) -> None:
    _write(
        checkout,
        ".github/workflows/stray.yml",
        "jobs:\n  a:\n    steps:\n      - uses: actions/setup-python@x\n"
        '        with:\n          python-version: "3.13"\n'
        "    strategy:\n      matrix:\n        python-version: ['3.14', '${{ matrix.x }}', 3.15]\n",
    )
    assert rows(checkout, pins.check_python_series) == [
        "python-version (CI vs runtime)|3.14 in .python-version, "
        ".github/workflows/stray.yml python-version, gco/stacks/constants.py LAMBDA_PYTHON_RUNTIME; "
        "3.13 in .github/workflows/stray.yml python-version; "
        "3.15 in .github/workflows/stray.yml python-version"
    ]


def test_python_series_compares_the_version_file_with_the_runtime(checkout: Path) -> None:
    _write(checkout, ".python-version", "3.13.2\n")
    assert rows(checkout, pins.check_python_series) == [
        "python-version (CI vs runtime)|3.13 in .python-version; "
        "3.14 in gco/stacks/constants.py LAMBDA_PYTHON_RUNTIME"
    ]


def test_python_series_shows_a_runtime_constant_of_another_shape(checkout: Path) -> None:
    _edit(checkout, "gco/stacks/constants.py", '"PYTHON_3_14"', '"PYTHON_LATEST"')
    assert rows(checkout, pins.check_python_series) == [
        "python-version (CI vs runtime)|3.14 in .python-version; "
        "PYTHON_LATEST in gco/stacks/constants.py LAMBDA_PYTHON_RUNTIME"
    ]


def test_python_series_needs_a_ci_pin_and_tolerates_a_missing_runtime(checkout: Path) -> None:
    (checkout / "gco/stacks/constants.py").unlink()
    assert rows(checkout, pins.check_python_series) == []
    (checkout / ".python-version").unlink()
    assert rows(checkout, pins.check_python_series) == []


def test_a_composite_action_literal_counts_as_a_ci_pin(checkout: Path) -> None:
    _write(
        checkout,
        ".github/actions/other/action.yaml",
        "runs:\n  steps:\n    - with:\n        python-version: 3.10\n",
    )
    # YAML reads an unquoted 3.10 as the float 3.1, which is exactly the bug a
    # literal invites, so it is reported as the value the tool would get.
    assert rows(checkout, pins.check_python_series) == [
        "python-version (CI vs runtime)|3.14 in .python-version, "
        "gco/stacks/constants.py LAMBDA_PYTHON_RUNTIME; "
        "3.1 in .github/actions/other/action.yaml python-version"
    ]


def test_a_python_version_literal_that_names_no_series_is_shown_as_written(
    checkout: Path,
) -> None:
    _write(
        checkout,
        ".github/workflows/odd.yml",
        "jobs:\n  a:\n    steps:\n      - with:\n          python-version: pypy3\n",
    )
    assert rows(checkout, pins.check_python_series) == [
        "python-version (CI vs runtime)|3.14 in .python-version, "
        "gco/stacks/constants.py LAMBDA_PYTHON_RUNTIME; "
        "pypy3 in .github/workflows/odd.yml python-version"
    ]


# --- Node.js, npm and the CDK CLI ---------------------------------------------


def test_node_major_names_the_disagreeing_and_the_missing_copies(checkout: Path) -> None:
    (checkout / ".nvmrc").unlink()
    _edit(checkout, "Dockerfile.dev", "ARG NODE_VERSION=v24.21.0", "ARG NODE_VERSION=v22.0.0")
    assert rows(checkout, pins.check_node_major) == [
        "Node.js major (runtime / packages / dev container)|"
        "24 in gco/stacks/constants.py LAMBDA_NODEJS_RUNTIME, package.json engines.node, "
        "lambda/streaming/package.json engines.node; 22 in Dockerfile.dev ARG NODE_VERSION; "
        "missing from .nvmrc"
    ]


def test_node_major_reads_literal_workflow_pins_and_odd_shapes(checkout: Path) -> None:
    _write(checkout, ".nvmrc", "lts/iron\n")
    _edit(checkout, "gco/stacks/constants.py", '"NODEJS_24_X"', '"NODEJS_LATEST"')
    _write(
        checkout,
        ".github/workflows/node.yml",
        "jobs:\n  a:\n    steps:\n      - with:\n          node-version: 22\n",
    )
    assert rows(checkout, pins.check_node_major) == [
        "Node.js major (runtime / packages / dev container)|"
        "NODEJS_LATEST in gco/stacks/constants.py LAMBDA_NODEJS_RUNTIME; "
        "lts/iron in .nvmrc; 24 in Dockerfile.dev ARG NODE_VERSION, package.json engines.node, "
        "lambda/streaming/package.json engines.node; 22 in .github/workflows/node.yml node-version"
    ]


def test_a_package_without_engines_or_valid_json_is_missing_its_node_pin(checkout: Path) -> None:
    _write(checkout, "lambda/streaming/package.json", "{not json")
    _write(checkout, "tools/package.json", json.dumps({"packageManager": "npm@12.0.2"}))
    (checkout / "gco/stacks/constants.py").unlink()
    (checkout / "Dockerfile.dev").unlink()
    assert rows(checkout, pins.check_node_major) == [
        "Node.js major (runtime / packages / dev container)|"
        "24 in .nvmrc, package.json engines.node; missing from "
        "gco/stacks/constants.py LAMBDA_NODEJS_RUNTIME, Dockerfile.dev ARG NODE_VERSION, "
        "lambda/streaming/package.json engines.node, tools/package.json engines.node"
    ]


def test_npm_names_every_package_manager_and_the_dev_container(checkout: Path) -> None:
    _edit(checkout, "package.json", '"npm@12.0.2"', '"npm@11.0.0"')
    _edit(checkout, "lambda/streaming/package.json", '"npm@12.0.2"', '"pnpm@9.0.0"')
    assert rows(checkout, pins.check_npm_version) == [
        "npm (packageManager / dev container)|11.0.0 in package.json packageManager; "
        "12.0.2 in Dockerfile.dev ARG NPM_VERSION; "
        "missing from lambda/streaming/package.json packageManager"
    ]


def test_npm_reports_a_dev_container_without_its_pin(checkout: Path) -> None:
    _edit(checkout, "Dockerfile.dev", "ARG NPM_VERSION=12.0.2\n", "")
    assert rows(checkout, pins.check_npm_version) == [
        "npm (packageManager / dev container)|12.0.2 in package.json packageManager, "
        "lambda/streaming/package.json packageManager; missing from Dockerfile.dev ARG NPM_VERSION"
    ]


def test_the_cdk_cli_names_one_release_in_package_json_and_the_dev_container(
    checkout: Path,
) -> None:
    _edit(checkout, "Dockerfile.dev", "CDK_VERSION=2.1140.0", "CDK_VERSION=2.1130.0")
    assert rows(checkout, pins.check_cdk_cli) == [
        "AWS CDK CLI (package / dev container)|2.1140.0 in package.json devDependencies.aws-cdk; "
        "2.1130.0 in Dockerfile.dev ARG CDK_VERSION"
    ]
    _edit(checkout, "Dockerfile.dev", "ARG CDK_VERSION=2.1130.0\n", "")
    assert rows(checkout, pins.check_cdk_cli) == [
        "AWS CDK CLI (package / dev container)|2.1140.0 in package.json devDependencies.aws-cdk; "
        "missing from Dockerfile.dev ARG CDK_VERSION"
    ]


def test_a_ranged_cdk_cli_is_missing_its_exact_pin(checkout: Path) -> None:
    _edit(checkout, "package.json", '"aws-cdk": "2.1140.0"', '"aws-cdk": "^2"')
    assert rows(checkout, pins.check_cdk_cli) == [
        "AWS CDK CLI (package / dev container)|2.1140.0 in Dockerfile.dev ARG CDK_VERSION; "
        "missing from package.json devDependencies.aws-cdk"
    ]


# --- workflow env pins, Helm and kubectl, kind ------------------------------------


STRAY_WORKFLOW = """\
jobs:
  stray:
    env:
      CALICO_VERSION: "v3.29.0"
      HELM_VERSION: "v4.0.0"
      KUBECTL_SHA256: "dddd"
      BUILD_FLAG: true
    steps:
      - name: Install
        env:
          CALICO_VERSION: "v3.33.0"
          KUBECONFORM_VERSION: ${{ inputs.version }}
        run: echo
      - not-a-step
  not-a-job: 7
"""


def test_an_env_pin_declared_twice_with_two_values_is_reported(checkout: Path) -> None:
    _write(checkout, ".github/workflows/stray.yml", STRAY_WORKFLOW)
    assert rows(checkout, pins.check_workflow_env_pins) == [
        "CALICO_VERSION (across workflows)|v3.33.0 in .github/workflows/integration-tests.yml, "
        ".github/workflows/stray.yml (job stray, step Install); "
        "v3.29.0 in .github/workflows/stray.yml (job stray)"
    ]


def test_literal_helm_and_kubectl_copies_point_back_at_the_installer(checkout: Path) -> None:
    _write(checkout, ".github/workflows/stray.yml", STRAY_WORKFLOW)
    assert rows(checkout, pins.check_helm_kubectl) == [
        "HELM_VERSION (literal workflow copy reintroduced)|v4.0.0 in .github/workflows/stray.yml "
        "(job stray); derive it from lambda/helm-installer/Dockerfile pins v4.2.4",
        "KUBECTL_SHA256 (literal workflow copy reintroduced)|dddd in .github/workflows/stray.yml "
        f"(job stray); derive it from lambda/helm-installer/Dockerfile pins {DIGEST_B}",
    ]
    (checkout / "lambda/helm-installer/Dockerfile").unlink()
    assert rows(checkout, pins.check_helm_kubectl) == [
        "HELM_VERSION (literal workflow copy reintroduced)|v4.0.0 in .github/workflows/stray.yml "
        "(job stray); derive it from lambda/helm-installer/Dockerfile",
        "KUBECTL_SHA256 (literal workflow copy reintroduced)|dddd in .github/workflows/stray.yml "
        "(job stray); derive it from lambda/helm-installer/Dockerfile",
    ]


def test_the_dev_container_kubectl_follows_the_installer(checkout: Path) -> None:
    _edit(checkout, "Dockerfile.dev", "KUBECTL_VERSION=v1.37.1", "KUBECTL_VERSION=v1.37.9")
    assert rows(checkout, pins.check_helm_kubectl) == [
        "KUBECTL_VERSION (helm-installer Dockerfile / Dockerfile.dev)|"
        "v1.37.1 in lambda/helm-installer/Dockerfile; v1.37.9 in Dockerfile.dev ARG KUBECTL_VERSION"
    ]
    _edit(checkout, "Dockerfile.dev", "ARG KUBECTL_VERSION=v1.37.9", "")
    assert rows(checkout, pins.check_helm_kubectl) == []


def test_kind_steps_must_share_one_binary_and_one_node_image(checkout: Path) -> None:
    _write(
        checkout,
        ".github/workflows/kind.yml",
        "env:\n  KIND_VERSION: v0.32.0\njobs:\n  late:\n    env:\n      NODE: kindest/node:v1.35.0\n"
        "    steps:\n      - uses: helm/kind-action@x\n        with:\n"
        "          version: ${{ env.KIND_VERSION }}\n          node_image: ${{ env.NODE }}\n"
        "      - uses: helm/kind-action@x\n        with:\n          version: ${{ env.UNSET }}\n"
        "      - uses: actions/checkout@x\n",
    )
    assert rows(checkout, pins.check_kind_pins) == [
        "kind (across kind-action steps)|v0.33.0 in .github/workflows/integration-tests.yml "
        "(job e2e), .github/workflows/integration-tests.yml (job smoke); "
        "v0.32.0 in .github/workflows/kind.yml (job late)",
        "kind-node (across kind-action steps)|kindest/node:v1.37.0@sha256:"
        f"{DIGEST_A} in .github/workflows/integration-tests.yml (job e2e), "
        ".github/workflows/integration-tests.yml (job smoke); "
        "kindest/node:v1.35.0 in .github/workflows/kind.yml (job late)",
        "kind node image (kind.yml)|kindest/node:v1.35.0 is not pinned by digest; use the "
        "kindest/node:<tag>@sha256:<digest> reference from the kind release notes",
    ]


def test_a_node_image_pinned_by_tag_alone_is_reported_once(checkout: Path) -> None:
    _edit(
        checkout,
        ".github/workflows/integration-tests.yml",
        f'"kindest/node:v1.37.0@sha256:{DIGEST_A}"',
        '"kindest/node:v1.37.0"',
    )
    assert rows(checkout, pins.check_kind_pins) == [
        "kind node image (integration-tests.yml)|kindest/node:v1.37.0 is not pinned by digest; "
        "use the kindest/node:<tag>@sha256:<digest> reference from the kind release notes"
    ]


def test_a_literal_kind_input_and_a_step_env_reference_resolve(checkout: Path) -> None:
    _write(
        checkout,
        ".github/workflows/kind.yml",
        "jobs:\n  one:\n    steps:\n      - uses: helm/kind-action@x\n        env:\n"
        "          VERSION_FROM_STEP: v0.33.0\n        with:\n"
        "          version: ${{ env.VERSION_FROM_STEP }}\n"
        f'          node_image: "kindest/node:v1.37.0@sha256:{DIGEST_A}"\n',
    )
    assert rows(checkout, pins.check_kind_pins) == []


@pytest.mark.parametrize(
    ("reference", "pinned"),
    [
        (f"kindest/node:v1.37.0@sha256:{DIGEST_A}", True),
        (f"localhost:5000/kindest/node:v1.37.0@sha256:{DIGEST_A}", True),
        ("kindest/node:v1.37.0", False),
        (f"kindest/node@sha256:{DIGEST_A}", False),
        ("kindest/node:v1.37.0@sha256:abc", False),
    ],
)
def test_is_pinned_by_digest_accepts_only_tag_and_digest(reference: str, pinned: bool) -> None:
    assert pins.is_pinned_by_digest(reference) is pinned


# --- the kubernetes client and the build backend ------------------------------


@pytest.mark.parametrize(
    ("client", "cluster", "expected", "blocking"),
    [
        ("37.0.1", "1.37", None, True),
        (
            "36.0.3",
            "1.37",
            "kubernetes==36.0.3 is one minor behind EKS 1.37; "
            "pin kubernetes==37.x once a stable release is on PyPI",
            False,
        ),
        (
            "38.0.0",
            "1.37",
            "kubernetes==38.0.0 is ahead of EKS 1.37; the client must not lead the cluster",
            True,
        ),
        (
            "34.1.0",
            "1.37.2",
            "kubernetes==34.1.0 is 3 minors behind EKS 1.37.2; "
            "outside the one-minor skew the guard test allows",
            True,
        ),
    ],
)
def test_the_kubernetes_client_may_trail_the_cluster_by_one_minor_only(
    checkout: Path, client: str, cluster: str, expected: str | None, blocking: bool
) -> None:
    _edit(checkout, "pyproject.toml", '"kubernetes==37.0.1"', f'"kubernetes=={client}"')
    _write(checkout, "cdk.json", json.dumps({"context": {"kubernetes_version": cluster}}))
    findings = pins.check_kubernetes_client(pins.Checkout(checkout))
    if expected is None:
        assert findings == []
    else:
        assert [(f.what, f.detail, f.blocking) for f in findings] == [
            ("kubernetes Python client (pyproject.toml / cdk.json)", expected, blocking)
        ]


def test_the_kubernetes_client_check_needs_both_pins(checkout: Path) -> None:
    _write(checkout, "cdk.json", json.dumps({"context": {"kubernetes_version": "latest"}}))
    assert rows(checkout, pins.check_kubernetes_client) == []
    _write(checkout, "cdk.json", json.dumps({"context": {"kubernetes_version": "1.36"}}))
    _edit(checkout, "pyproject.toml", '"kubernetes==37.0.1"', '"kubernetes>=36"')
    assert rows(checkout, pins.check_kubernetes_client) == []


def test_build_system_requires_must_be_exact(checkout: Path) -> None:
    _edit(
        checkout,
        "pyproject.toml",
        'requires = ["setuptools==84.0.0"]',
        'requires = ["setuptools>=84", "wheel==0.45.1", " ", 3]',
    )
    assert rows(checkout, pins.check_build_system) == [
        "build-system requires (pyproject.toml)|'setuptools>=84' must be an exact ==X.Y.Z pin"
    ]


def test_an_empty_or_unparseable_build_system_is_a_finding(checkout: Path) -> None:
    _edit(checkout, "pyproject.toml", 'requires = ["setuptools==84.0.0"]', "requires = []")
    assert rows(checkout, pins.check_build_system) == [
        "build-system requires (pyproject.toml)|missing or unparseable"
    ]
    _write(checkout, "pyproject.toml", "[project\n")
    assert rows(checkout, pins.check_build_system) == [
        "build-system requires (pyproject.toml)|missing or unparseable"
    ]


# --- Lambda requirements --------------------------------------------------------


def test_a_lambda_pin_behind_pyproject_names_the_file_and_both_versions(checkout: Path) -> None:
    _write(checkout, "lambda/helm-installer/requirements.txt", "boto3==1.39.0\npyyaml==6.0.3\n")
    _write(
        checkout, "lambda/tls/requirements.txt", "cryptography == 49.0.0 \\\n    --hash=sha256:00\n"
    )
    _write(
        checkout, "lambda/extra/requirements.txt", "urllib3[socks]==2.7.0 ; python_version > '3'\n"
    )
    _write(checkout, "lambda/direct/requirements.txt", "fastmcp==4.1.3\n")
    assert rows(checkout, pins.check_lambda_requirements) == [
        "Lambda runtime pins|lambda/direct/requirements.txt: fastmcp==4.1.3 must match "
        "pyproject.toml 4.1.4",
        "Lambda runtime pins|lambda/extra/requirements.txt: urllib3==2.7.0 must match "
        "pyproject.toml optional groups 2.8.0",
        "Lambda runtime pins|lambda/helm-installer/requirements.txt: boto3==1.39.0 must match "
        "pyproject.toml 1.40.0",
        "Lambda runtime pins|lambda/tls/requirements.txt: cryptography==49.0.0 must match "
        "requirements-lock.txt 50.0.0",
    ]


def test_staging_bundles_and_nested_files_are_not_lambda_sources(checkout: Path) -> None:
    _write(checkout, "lambda/helm-installer-build/requirements.txt", "boto3==1.0.0\n")
    _write(checkout, "lambda/helm-installer/vendor/requirements.txt", "boto3==1.0.0\n")
    _write(checkout, "other/requirements.txt", "boto3==1.0.0\n")
    assert rows(checkout, pins.check_lambda_requirements) == []


def test_an_unreadable_pyproject_or_requirements_file_is_a_finding(checkout: Path) -> None:
    (checkout / "lambda/solo/requirements.txt").write_bytes(b"\xff\xfe not utf-8")
    assert rows(checkout, pins.check_lambda_requirements) == [
        "Lambda runtime pins|lambda/solo/requirements.txt: unreadable, cannot verify Lambda pins"
    ]
    (checkout / "pyproject.toml").unlink()
    assert rows(checkout, pins.check_lambda_requirements) == [
        "Lambda runtime pins|pyproject.toml: missing or unparseable, cannot verify Lambda pins"
    ]


def test_a_missing_lock_still_checks_the_pyproject_pins(checkout: Path) -> None:
    (checkout / "requirements-lock.txt").unlink()
    _write(checkout, "lambda/secret/requirements.txt", "boto3==1.0.0\n")
    assert rows(checkout, pins.check_lambda_requirements) == [
        "Lambda runtime pins|lambda/secret/requirements.txt: boto3==1.0.0 must match "
        "pyproject.toml 1.40.0"
    ]


def test_a_pyproject_without_a_project_table_has_no_central_pins(checkout: Path) -> None:
    _write(checkout, "pyproject.toml", "[tool.x]\ny = 1\n")
    _write(checkout, "requirements-lock.txt", "")
    assert rows(checkout, pins.check_lambda_requirements) == []
    assert pins.Checkout(checkout).python_pins() == {}


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("boto3==1.0\n", [("boto3", "1.0")]),
        ("Py_YAML == 6.0 # comment\n", [("py-yaml", "6.0")]),
        ("a==1 \\\n  --hash=sha256:ff \\\n  --hash=sha256:ee\n", [("a", "1")]),
        ("-r other.txt\n--index-url https://x\n-c lock.txt\n", []),
        ("b>=1\nc==1,<2\nd===1\ne @ https://x/e.whl#egg=e\n", []),
        ("f[x,y]==2.0; python_version < '4'\n", [("f", "2.0")]),
        ("# only a comment\n\n", []),
    ],
)
def test_requirement_pins_reads_exact_pins_in_every_file_shape(
    text: str, expected: list[tuple[str, str]]
) -> None:
    assert pins.requirement_pins(text) == expected


# --- the TLS sidecar's image ----------------------------------------------------

TLS_WHAT = "ENDPOINT_TLS_PROXY_IMAGE (TLS sidecar / smoke manifests)"
TLS_SOURCE = f"{TLS_MODULE} ENDPOINT_TLS_PROXY_IMAGE"


def test_a_smoke_copy_on_another_digest_names_both_builds(checkout: Path) -> None:
    _edit(checkout, SMOKE_JOB, f"sha256:{DIGEST_A}", f"sha256:{DIGEST_B}")
    assert rows(checkout, pins.check_tls_proxy_image) == [
        f"{TLS_WHAT}|python:3.14.9-slim@sha256:{DIGEST_A} in {TLS_SOURCE}; "
        f"python:3.14.9-slim@sha256:{DIGEST_B} in {SMOKE_JOB}"
    ]


def test_a_smoke_copy_on_another_tag_is_reported(checkout: Path) -> None:
    _edit(checkout, SMOKE_JOB, "python:3.14.9-slim@", "python:3.14.10-slim@")
    assert rows(checkout, pins.check_tls_proxy_image) == [
        f"{TLS_WHAT}|python:3.14.9-slim@sha256:{DIGEST_A} in {TLS_SOURCE}; "
        f"python:3.14.10-slim@sha256:{DIGEST_A} in {SMOKE_JOB}"
    ]


def test_a_sidecar_pinned_by_tag_alone_differs_from_its_copy(checkout: Path) -> None:
    _write(
        checkout,
        TLS_MODULE,
        'ENDPOINT_TLS_PROXY_IMAGE: str = "public.ecr.aws/docker/library/python:3.14.9-slim"\n',
    )
    assert rows(checkout, pins.check_tls_proxy_image) == [
        f"{TLS_WHAT}|python:3.14.9-slim in {TLS_SOURCE}; "
        f"python:3.14.9-slim@sha256:{DIGEST_A} in {SMOKE_JOB}"
    ]


def test_every_spelling_of_the_image_in_a_smoke_manifest_is_a_copy(checkout: Path) -> None:
    manifests = "scripts/live_release_validation/manifests"
    _write(
        checkout,
        f"{manifests}/more.yml",
        "containers:\n"
        f'  - image: "public.ecr.aws/docker/library/python:3.14.9-slim@sha256:{DIGEST_A}"\n'
        f"  - image: 'library/python:3.14.9-slim@sha256:{DIGEST_A}'  # quoted\n"
        f"  - image: docker.io/python:3.14.9-slim@sha256:{DIGEST_B}\n"
        # Other images, and another registry's python, are not copies.
        f"  - image: docker.io/library/busybox:1.38.0@sha256:{DIGEST_B}\n"
        f"  - image: ghcr.io/example/python:3.14.9-slim@sha256:{DIGEST_B}\n",
    )
    # Only manifests are read.
    _write(checkout, f"{manifests}/README.md", f"image: docker.io/python:9.9.9@sha256:{DIGEST_B}\n")
    _write(checkout, "scripts/other.yaml", f"image: docker.io/python:9.9.9@sha256:{DIGEST_B}\n")
    assert rows(checkout, pins.check_tls_proxy_image) == [
        f"{TLS_WHAT}|python:3.14.9-slim@sha256:{DIGEST_A} in {TLS_SOURCE}, "
        f"{manifests}/more.yml, {SMOKE_JOB}; python:3.14.9-slim@sha256:{DIGEST_B} in "
        f"{manifests}/more.yml"
    ]


def test_a_sidecar_without_a_smoke_copy_is_missing_one(checkout: Path) -> None:
    _write(checkout, SMOKE_JOB, f"image: docker.io/library/busybox:1.38.0@sha256:{DIGEST_A}\n")
    assert rows(checkout, pins.check_tls_proxy_image) == [
        f"{TLS_WHAT}|python:3.14.9-slim@sha256:{DIGEST_A} in {TLS_SOURCE}; "
        "missing from scripts/live_release_validation/manifests (no python image)"
    ]


@pytest.mark.parametrize(
    "module",
    [
        None,
        'ENDPOINT_TLS_PROXY_IMAGE = os.environ["ENDPOINT_TLS_PROXY_IMAGE"]\n',
        'ENDPOINT_TLS_PROXY_IMAGE = "python"\n',
    ],
)
def test_a_sidecar_pin_that_cannot_be_read_is_a_finding(checkout: Path, module: str | None) -> None:
    if module is None:
        (checkout / TLS_MODULE).unlink()
    else:
        _write(checkout, TLS_MODULE, module)
    assert rows(checkout, pins.check_tls_proxy_image) == [f"{TLS_WHAT}|missing from {TLS_SOURCE}"]


@pytest.mark.parametrize(
    ("repository", "name"),
    [
        ("python", "python"),
        ("library/python", "python"),
        ("docker.io/python", "python"),
        ("docker.io/library/python", "python"),
        ("public.ecr.aws/docker/library/python", "python"),
        ("docker.io/pytorch/pytorch", "pytorch/pytorch"),
        ("pytorch/pytorch", "pytorch/pytorch"),
        ("public.ecr.aws/aws-cli/aws-cli", "public.ecr.aws/aws-cli/aws-cli"),
        ("localhost:5000/library/python", "localhost:5000/library/python"),
    ],
)
def test_image_name_is_the_docker_hub_name(repository: str, name: str) -> None:
    assert pins.image_name(repository) == name


def test_python_constant_joins_adjacent_literals_in_parentheses(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "module.py",
        'ONE: str = "a"\nTWO = (\n    "b"\n    "c"\n)\nTHREE = ("d" "e")\n'
        'FOUR = (\n    "f"  # a comment is not a literal\n)\nFIVE = call("x")\n',
    )
    tree = pins.Checkout(tmp_path)
    assert [tree.python_constant("module.py", name) for name in ("ONE", "TWO", "THREE")] == [
        "a",
        "bc",
        "de",
    ]
    assert tree.python_constant("module.py", "FOUR") is None
    assert tree.python_constant("module.py", "FIVE") is None


# --- image digests --------------------------------------------------------------


def test_two_digests_under_one_tag_name_both_files(checkout: Path) -> None:
    _write(
        checkout,
        "tests/fixtures/second.py",
        f'IMAGE = "public.ecr.aws/docker/library/busybox:1.38.0@sha256:{DIGEST_B}"\n',
    )
    assert rows(checkout, pins.check_image_digests) == [
        "Image digest copies|public.ecr.aws/docker/library/busybox: tag 1.38.0 has 2 digests: "
        "aaaaaaaa\u2026 in docs/notes.md, scripts/smoke.yaml, "
        "bbbbbbbb\u2026 in tests/fixtures/second.py"
    ]


def test_a_reference_split_across_string_literals_still_counts(checkout: Path) -> None:
    _write(
        checkout,
        "gco/split.py",
        'IMAGE = (\n    "public.ecr.aws/docker/library/busybox:1.38.0@"\n'
        f'    "sha256:{DIGEST_B}"\n)\n'
        'OTHER = ("ghcr.io/example/app:1.0.0"\n'
        f'         "@sha256:{DIGEST_B}")\n',
    )
    _write(checkout, "gco/other.py", f'APP = "ghcr.io/example/app:1.0.0@sha256:{DIGEST_A}"\n')
    assert rows(checkout, pins.check_image_digests) == [
        "Image digest copies|ghcr.io/example/app: tag 1.0.0 has 2 digests: "
        "aaaaaaaa\u2026 in gco/other.py, bbbbbbbb\u2026 in gco/split.py",
        "Image digest copies|public.ecr.aws/docker/library/busybox: tag 1.38.0 has 2 digests: "
        "aaaaaaaa\u2026 in docs/notes.md, scripts/smoke.yaml, bbbbbbbb\u2026 in gco/split.py",
    ]


def test_urls_generated_trees_and_unscanned_files_are_not_image_pins(checkout: Path) -> None:
    other = f"public.ecr.aws/docker/library/busybox:1.38.0@sha256:{DIGEST_B}"
    _write(checkout, "docs/urls.md", f"https://{other}\nsee //{other}\n")
    _write(checkout, "diagrams/code/flow.html", other)
    _write(checkout, "diagrams/code/flow.md", other)
    _write(checkout, "node_modules/x/README.md", other)
    _write(checkout, ".venv-tools/x.py", other)
    _write(checkout, "lambda/x-build/handler.py", other)
    _write(checkout, "notes.json", other)
    (checkout / "docs/binary.md").write_bytes(b"\xff\xfe")
    assert rows(checkout, pins.check_image_digests) == []
    _write(checkout, "service_images/Dockerfile.api", f"FROM {other}\n")
    assert len(rows(checkout, pins.check_image_digests)) == 1


# --- shared helpers -------------------------------------------------------------


def test_describe_groups_copies_by_value_and_lists_missing_sources() -> None:
    copies = [pins.Copy("a", "1"), pins.Copy("b", "2"), pins.Copy("a", "1"), pins.Copy("c", "1")]
    assert pins.describe(copies, ["d", "e"]) == "1 in a, c; 2 in b; missing from d, e"
    assert pins.compare("x", [pins.Copy("a", "1"), pins.Copy("b", "1")]) == []
    assert pins.compare("x", [], ["a"]) == [pins.Finding("x", "missing from a")]


def test_a_row_cannot_break_the_report_table() -> None:
    finding = pins.Finding("odd | name", "a|b\nc  d")
    assert finding.as_row() == "odd / name|a/b c d"


@pytest.mark.parametrize(
    ("spec", "expected"),
    [
        ("boto3==1.0", ("boto3", "1.0")),
        ("Foo.Bar_baz==2", ("foo-bar-baz", "2")),
        ("x[y]==1; python_version>'3'", ("x", "1")),
        ("x>=1", None),
        ("x==", None),
    ],
)
def test_exact_pin(spec: str, expected: tuple[str, str] | None) -> None:
    assert pins.exact_pin(spec) == expected


def test_checkout_caches_reads_and_tolerates_bad_documents(tmp_path: Path) -> None:
    _write(tmp_path, "bad.json", "{")
    _write(tmp_path, "bad.yaml", "a: [")
    _write(tmp_path, "bad.toml", "[x")
    _write(tmp_path, "good.yaml", "a: 1\n")
    tree = pins.Checkout(tmp_path)
    assert tree.json("bad.json") is None
    assert tree.yaml("bad.yaml") is None
    assert tree.toml("bad.toml") is None
    assert tree.json("missing.json") is None
    assert tree.yaml("good.yaml") == {"a": 1}
    _write(tmp_path, "good.yaml", "a: 2\n")
    assert tree.yaml("good.yaml") == {"a": 1}, "documents are read once per run"
    assert tree.text("dir") is None
    assert tree.python_constant("missing.py", "X") is None
    assert tree.dockerfile_arg("missing", "X") is None


def test_files_skip_tool_caches_build_output_and_other_checkouts(tmp_path: Path) -> None:
    for relative in (
        "keep/a.py",
        ".git/config",
        ".worktrees/other/package.json",
        "cdk.out/asset/package.json",
        ".venv314/lib/x.py",
        "lambda/helm-installer-build/requirements.txt",
        "node_modules/pkg/package.json",
        "top.txt",
    ):
        _write(tmp_path, relative, "")
    assert pins.Checkout(tmp_path).files() == ["keep/a.py", "top.txt"]


def test_workflows_read_only_yaml_documents_directly_in_the_directory(checkout: Path) -> None:
    _write(checkout, ".github/workflows/nested/x.yml", "jobs: {}\n")
    _write(checkout, ".github/workflows/list.yml", "- not a mapping\n")
    _write(checkout, ".github/workflows/also.yaml", "jobs: {}\n")
    _write(checkout, ".github/actions/broken/action.yml", "- not a mapping\n")
    tree = pins.Checkout(checkout)
    assert [path for path, _ in tree.workflows()] == [
        ".github/workflows/also.yaml",
        ".github/workflows/integration-tests.yml",
        ".github/workflows/lint.yml",
    ]
    assert [path for path, _ in tree.ci_documents()][-1] == ".github/actions/setup/action.yml"


# --- the command line -------------------------------------------------------------


def test_main_passes_a_consistent_checkout(
    checkout: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert pins.main(["--root", str(checkout)]) == 0
    assert capsys.readouterr().out == "Every copy of every version pin agrees.\n"


def test_main_fails_on_drift_and_names_the_fix(
    checkout: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _edit(checkout, ".nvmrc", "24", "22")
    _edit(checkout, "pyproject.toml", '"kubernetes==37.0.1"', '"kubernetes==36.0.1"')
    assert pins.main(["--root", str(checkout)]) == 1
    assert capsys.readouterr().out.splitlines() == [
        "1 version pin(s) disagree with their copies:",
        "  - Node.js major (runtime / packages / dev container): 24 in gco/stacks/constants.py "
        "LAMBDA_NODEJS_RUNTIME, Dockerfile.dev ARG NODE_VERSION, package.json engines.node, "
        "lambda/streaming/package.json engines.node; 22 in .nvmrc",
        "Move every copy listed to one value, then re-run "
        "python3 .github/scripts/check_version_pins.py.",
        "  note: kubernetes Python client (pyproject.toml / cdk.json): kubernetes==36.0.1 is one "
        "minor behind EKS 1.37; pin kubernetes==37.x once a stable release is on PyPI",
    ]


def test_a_reminder_alone_passes(checkout: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _edit(checkout, "pyproject.toml", '"kubernetes==37.0.1"', '"kubernetes==36.0.1"')
    assert pins.main(["--root", str(checkout)]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "Every copy of every version pin agrees."


def test_rows_print_every_finding_and_exit_zero(
    checkout: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _edit(checkout, ".nvmrc", "24", "22")
    _edit(checkout, "pyproject.toml", '"kubernetes==37.0.1"', '"kubernetes==36.0.1"')
    assert pins.main(["--root", str(checkout), "--format", "rows"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert [row.split("|", 1)[0] for row in out] == [
        "Node.js major (runtime / packages / dev container)",
        "kubernetes Python client (pyproject.toml / cdk.json)",
    ]


def test_a_root_that_is_not_a_directory_is_a_usage_error(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as exit_info:
        pins.main(["--root", str(tmp_path / "missing")])
    assert exit_info.value.code == 2


def test_the_script_parses_as_the_oldest_python_the_scan_runs_on() -> None:
    """The scan runs this with whatever python3 is on PATH, whose floor is 3.11 (tomllib)."""
    ast.parse(SCRIPT.read_text(encoding="utf-8"), feature_version=(3, 11))


def test_the_script_runs_as_a_program(checkout: Path) -> None:
    completed = subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(checkout), "--format", "rows"],
        check=True,
        capture_output=True,
        text=True,
    )
    assert completed.stdout == ""


# --- the committed repository -------------------------------------------------------


#: Every file the checker reads, copied out of the repository so a test can move
#: one real copy without touching the checkout.
_COPIED = (
    "pyproject.toml",
    "requirements-lock.txt",
    ".pre-commit-config.yaml",
    ".python-version",
    ".nvmrc",
    "package.json",
    "lambda/inference-streaming-proxy/package.json",
    "Dockerfile.dev",
    "gco/stacks/constants.py",
    "cdk.json",
    "lambda/helm-installer/Dockerfile",
    TLS_MODULE,
)


@pytest.fixture
def repository_copy(tmp_path: Path) -> Path:
    root = tmp_path / "repository"
    sources = list(_COPIED)
    sources += [
        p.relative_to(REPO_ROOT).as_posix() for p in REPO_ROOT.glob("lambda/*/requirements.txt")
    ]
    sources += [
        p.relative_to(REPO_ROOT).as_posix() for p in REPO_ROOT.glob(".github/workflows/*.yml")
    ]
    sources += [
        p.relative_to(REPO_ROOT).as_posix() for p in REPO_ROOT.glob(".github/actions/*/action.yml")
    ]
    sources += [
        p.relative_to(REPO_ROOT).as_posix()
        for p in REPO_ROOT.glob("scripts/live_release_validation/manifests/*.yaml")
    ]
    for relative in sources:
        if "-build/" in relative:
            continue
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPO_ROOT / relative, target)
    return root


def test_the_committed_repository_is_consistent() -> None:
    findings = pins.collect_findings(pins.Checkout(REPO_ROOT))
    assert [finding.as_row() for finding in findings if finding.blocking] == []


def test_the_copied_files_are_the_whole_input(repository_copy: Path) -> None:
    assert [row for row in rows(repository_copy) if not row.startswith("kubernetes")] == []


def _move(root: Path, relative: str, pattern: str, replacement: str) -> None:
    """Rewrite the first match of ``pattern`` in a real file, failing if there is none."""
    path = root / relative
    text = path.read_text(encoding="utf-8")
    moved, count = re.subn(pattern, replacement, text, count=1, flags=re.MULTILINE)
    assert count == 1, f"{relative} no longer matches {pattern!r}; update this test"
    path.write_text(moved, encoding="utf-8")


@pytest.mark.parametrize(
    ("relative", "pattern", "replacement", "what"),
    [
        ("pyproject.toml", r"ruff==[\d.]+", "ruff==0.0.1", "ruff ("),
        (
            ".pre-commit-config.yaml",
            r"(ruff-pre-commit\n\s+rev: )v[\d.]+",
            r"\g<1>v0.0.1",
            "ruff (",
        ),
        (".github/workflows/lint.yml", r'(version: )"[\d.]+"', r'\g<1>"0.0.1"', "ruff ("),
        (".pre-commit-config.yaml", r"(mirrors-mypy\n\s+rev: )v[\d.]+", r"\g<1>v0.0.1", "mypy ("),
        (".pre-commit-config.yaml", r"(yamllint\n\s+rev: )v[\d.]+", r"\g<1>v0.0.1", "yamllint ("),
        (
            "package.json",
            r'("markdownlint-cli2": )"[\d.]+"',
            r'\g<1>"0.0.1"',
            "markdownlint-cli2 (",
        ),
        (".python-version", r"^3\.\d+", "3.0", "python-version ("),
        ("gco/stacks/constants.py", r'"PYTHON_\d+_\d+"', '"PYTHON_3_0"', "python-version ("),
        ("gco/stacks/constants.py", r'"NODEJS_\d+_X"', '"NODEJS_0_X"', "Node.js major ("),
        (".nvmrc", r"^\d+", "0", "Node.js major ("),
        ("Dockerfile.dev", r"^ARG NODE_VERSION=v\d+", "ARG NODE_VERSION=v0", "Node.js major ("),
        ("package.json", r'("node": )"[^"]+"', r'\g<1>"0.x"', "Node.js major ("),
        (
            "lambda/inference-streaming-proxy/package.json",
            r'("node": )"[^"]+"',
            r'\g<1>"0.x"',
            "Node.js major (",
        ),
        ("package.json", r'"npm@[\d.]+"', '"npm@0.0.1"', "npm ("),
        ("lambda/inference-streaming-proxy/package.json", r'"npm@[\d.]+"', '"npm@0.0.1"', "npm ("),
        ("Dockerfile.dev", r"^ARG NPM_VERSION=[\d.]+", "ARG NPM_VERSION=0.0.1", "npm ("),
        ("Dockerfile.dev", r"^ARG CDK_VERSION=[\d.]+", "ARG CDK_VERSION=0.0.1", "AWS CDK CLI ("),
        ("package.json", r'("aws-cdk": )"[\d.]+"', r'\g<1>"0.0.1"', "AWS CDK CLI ("),
        (
            "Dockerfile.dev",
            r"^ARG KUBECTL_VERSION=v[\d.]+",
            "ARG KUBECTL_VERSION=v0.0.1",
            "KUBECTL_VERSION (",
        ),
        (
            "lambda/helm-installer/Dockerfile",
            r"(dl\.k8s\.io/release/)v[\d.]+",
            r"\g<1>v0.0.1",
            "KUBECTL_VERSION (",
        ),
        (
            "pyproject.toml",
            r'(requires = \[")setuptools==[\d.]+',
            r"\g<1>setuptools>=1",
            "build-system requires (",
        ),
        (
            "lambda/api-gateway-proxy/requirements.txt",
            r"boto3==[\d.]+",
            "boto3==0.0.1",
            "Lambda runtime pins",
        ),
        (
            "lambda/tls-certificate-manager/requirements.txt",
            r"cryptography==[\d.]+",
            "cryptography==0.0.1",
            "Lambda runtime pins",
        ),
        (
            ".github/workflows/integration-tests.yml",
            r'(KIND_NODE_IMAGE: "kindest/node:v[\d.]+)@sha256:[0-9a-f]{64}',
            r"\g<1>",
            "kind node image (integration-tests.yml)",
        ),
        (TLS_MODULE, r'("sha256:)[0-9a-f]{64}', r"\g<1>" + "0" * 64, "ENDPOINT_TLS_PROXY_IMAGE ("),
        (
            SMOKE_JOB,
            r"(image: docker\.io/library/python:[^@\s]+@sha256:)[0-9a-f]{64}",
            r"\g<1>" + "0" * 64,
            "ENDPOINT_TLS_PROXY_IMAGE (",
        ),
        (
            SMOKE_JOB,
            r"(image: docker\.io/library/python:)\d+\.\d+\.\d+",
            r"\g<1>3.0.0",
            "ENDPOINT_TLS_PROXY_IMAGE (",
        ),
    ],
)
def test_moving_any_real_copy_is_reported(
    repository_copy: Path, relative: str, pattern: str, replacement: str, what: str
) -> None:
    _move(repository_copy, relative, pattern, replacement)
    assert any(row.startswith(what) for row in rows(repository_copy)), rows(repository_copy)


def test_a_stray_workflow_copy_of_a_real_env_pin_is_reported(repository_copy: Path) -> None:
    workflow = (repository_copy / ".github/workflows/integration-tests.yml").read_text(
        encoding="utf-8"
    )
    kind = re.search(r'^\s+KIND_VERSION: "([^"]+)"', workflow, re.MULTILINE)
    assert kind, "integration-tests.yml no longer declares KIND_VERSION"
    _write(
        repository_copy,
        ".github/workflows/stray.yml",
        "env:\n  CALICO_VERSION: v0.0.1\n  HELM_VERSION: v0.0.1\njobs:\n  a:\n    steps:\n"
        "      - uses: helm/kind-action@x\n        with:\n          version: v0.0.1\n",
    )
    reported = [row.split("|", 1)[0] for row in rows(repository_copy)]
    assert "CALICO_VERSION (across workflows)" in reported
    assert "HELM_VERSION (literal workflow copy reintroduced)" in reported
    assert "kind (across kind-action steps)" in reported


def test_a_second_digest_for_a_real_pinned_image_is_reported(repository_copy: Path) -> None:
    workflow = (repository_copy / ".github/workflows/lint.yml").read_text(encoding="utf-8")
    image = re.search(r'HADOLINT_IMAGE: "([^"@]+)@sha256:[0-9a-f]{64}"', workflow)
    assert image, "lint.yml no longer pins the hadolint image by digest"
    _write(repository_copy, "docs/stale.md", f"`{image.group(1)}@sha256:{'0' * 64}`\n")
    assert any(row.startswith("Image digest copies|") for row in rows(repository_copy))
