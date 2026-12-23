"""Tests for ``.github/scripts/check_release_note_pins.py``: the release notes name every deployed pin a change moves.

Two hand-built trees stand for the newest release and the tree under check, each holding every
file the check reads a pin from; a test edits the second and the release notes of
docs/UPGRADING.md, then runs the check in process. The cases cover each kind of pin it reads,
how a value counts as named (a whole version, a moved digest by its first twelve digits, the
kube-proxy builds and the Valkey major with their word), added and removed pins, which group
ships the tree (Unreleased, or the group named for VERSION on a release's pull request), the
suggested Component updates rows, and every way a tree or its notes cannot be read.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from tests._ci_scripts import REPO_ROOT, load_ci_script

check = load_ci_script("check_release_note_pins")

DIGEST_A = "a" * 64
DIGEST_B = "b" * 64

#: The tree of the release compared with, file by file. The constants modules are
#: importable as well as readable, as the scan's extractors read them.
RELEASE = {
    "VERSION": "9.13.0\n",
    "gco/__init__.py": "",
    "gco/stacks/__init__.py": "",
    "gco/stacks/constants.py": """from collections.abc import Mapping
from types import MappingProxyType

EKS_ADDON_POD_IDENTITY_AGENT = "v1.5.0-eksbuild.3"
EKS_ADDON_METRICS_SERVER = "v0.9.1-eksbuild.2"
EKS_ADDON_EFS_CSI_DRIVER = "v3.6.0-eksbuild.1"
EKS_ADDON_CLOUDWATCH_OBSERVABILITY = "v8.0.1-eksbuild.1"
EKS_ADDON_FSX_CSI_DRIVER = "v1.11.0-eksbuild.1"
EKS_ADDON_VPC_CNI = "v1.23.3-eksbuild.2"
EKS_ADDON_COREDNS = "v1.14.7-eksbuild.35"
EKS_ADDON_KUBE_PROXY_BY_MINOR: Mapping[str, str] = MappingProxyType(
    {"1.36": "v1.36.0-eksbuild.65", "1.37": "v1.37.0-eksbuild.39"}
)
AURORA_POSTGRES_VERSION = "17.11"
VALKEY_MAJOR_ENGINE_VERSION = "9"
EMR_SERVERLESS_RELEASE_LABEL = "emr-spark-8.2.0"
LAMBDA_PYTHON_RUNTIME = "PYTHON_3_14"
LAMBDA_NODEJS_RUNTIME = "NODEJS_26_X"
""",
    "gco/stacks/regional_stack.py": "# the stack reads its pins from constants.py\n",
    "lambda/helm-installer/charts.yaml": """charts:
  keda:
    repo_url: https://kedacore.github.io/charts
    chart: keda
    version: 2.21.1
  argocd:
    repo_url: https://argoproj.github.io/argo-helm
    chart: argo-cd
    version: 10.20.2
    values:
      image:
        repository: ghcr.io/example/argocd
        tag: v3.6.6
  slinky-slurm:
    repo_url: oci://ghcr.io/slinkyproject/charts
    chart: slurm
    version: 1.3.0
    use_oci: true
    values:
      logfile:
        image:
          repository: public.ecr.aws/docker/library/alpine
          tag: 3.24.4
""",
    "gco/stacks/default_images.json": json.dumps(
        {
            "images": {
                "vllm": {"repository": "vllm/vllm-openai", "tag": "v0.34.0"},
                "mariadb": {
                    "repository": "public.ecr.aws/docker/library/mariadb",
                    "tag": "11.8.10",
                },
            }
        }
    ),
    "lambda/kubectl-applier-simple/manifests/29-slurm-accounting-db.yaml": (
        "containers:\n  - image: public.ecr.aws/docker/library/mariadb:11.8.10\n"
        "  - image: {{QUEUE_PROCESSOR_IMAGE}}\n"
    ),
    "lambda/kubectl-applier-simple/manifests/50-dcgm-exporter.yaml": (
        "containers:\n  - image: nvcr.io/nvidia/k8s/dcgm-exporter:4.10.0\n"
    ),
    "lambda/kubectl-applier-simple/manifests/post-helm-crossplane.yaml": (
        "apiVersion: pkg.crossplane.io/v1\nkind: Function\nmetadata:\n  name: function-go-templating\n"
        "spec:\n  package: >-\n    xpkg.crossplane.io/crossplane-contrib/function-go-templating:v0.13.3"
        f"@sha256:{DIGEST_A}\n"
    ),
    "gco/services/inference_monitor_deployments.py": (
        f'AWS_CLI_IMAGE = (\n    "public.ecr.aws/aws-cli/aws-cli:2.42.7@"\n    "sha256:{DIGEST_A}"\n)\n'
    ),
    "gco/services/inference_monitor_tls.py": (
        f'ENDPOINT_TLS_PROXY_IMAGE = "public.ecr.aws/docker/library/python:3.14.10-slim@sha256:{DIGEST_A}"\n'
    ),
    "gco/slurm_config.py": (
        'SLURM_IMAGE_TAG = "26.11.0-ubuntu26.04"\n'
        'SLURM_SIDECAR_IMAGE = {"repository": "public.ecr.aws/docker/library/alpine", "tag": "3.24.4"}\n'
    ),
    "gco/hyperpod_config.py": 'HEALTH_MONITORING_AGENT_TAG = "1.0.2710.0_1.0.501.0"\n',
    "gco/stacks/pcs_cluster.py": (
        'PCS_MOUNT_EFS_SCRIPT = "mount-efs-v1.0.0.sh"\n'
        'PCS_MOUNT_FSX_SCRIPT = "mount-fsx-lustre-v1.0.0.sh"\n'
        'PCS_CLOUDWATCH_LOGS_SCRIPT = "configure-cloudwatch-logs-v1.0.0.sh"\n'
    ),
    "gco/pcs_config.py": 'PCS_DEFAULTS = {"managed": {"slurm_version": "26.05"}}\n',
    "lambda/pcs-lookup/handler.py": (
        'DLAMI_SSM_PARAMETER = "/aws/service/pcs/ami/dlami-base-ubuntu2404/{architecture}/latest/ami-id"\n'
        'SAMPLE_NAME_PATTERN = "aws-pcs-sample_ami-al2023-{architecture}*"\n'
    ),
    "cdk.json": json.dumps(
        {
            "context": {
                "kubernetes_version": "1.37",
                "bedrock": {
                    "mission_default_model_id": "global.anthropic.claude-opus-5-5",
                    "capacity_advisor_default_model_id": "global.anthropic.claude-opus-5-5",
                    "claude_code_default_model_id": "global.anthropic.claude-opus-5-5",
                    "codex_default_model_id": "global.openai.gpt-6.2-sol",
                    "opencode_default_model_id": "global.moonshotai.kimi-k3",
                    "embedding_model_id": "amazon.titan-embed-text-v2:0",
                },
                "vector_store": {"embedding_model_id": "amazon.titan-embed-text-v2:0"},
            }
        }
    ),
}

#: A guide whose Unreleased group holds a Component updates table with the rows given.
NOTES = """# Upgrading

## Release notes for running deployments

How to read them.

### Unreleased

#### Component updates

Since the release after v9.13.0.

| Component | From | To | On the next deploy |
|---|---|---|---|
{rows}
### v9.13.0

#### A note the release shipped

Since v9.13.0.

{shipped}
"""


def write_tree(root: Path, files: dict[str, str]) -> Path:
    for relative, text in files.items():
        (root / relative).parent.mkdir(parents=True, exist_ok=True)
        (root / relative).write_text(text, encoding="utf-8")
    return root


def notes(*rows: str, shipped: str = "Text.") -> str:
    """A guide whose Unreleased table holds ``rows`` and whose v9.13.0 note holds ``shipped``."""
    return NOTES.replace("{rows}", "".join(f"{row}\n" for row in rows)).replace(
        "{shipped}", shipped
    )


def edit(root: Path, relative: str, old: str, new: str) -> None:
    path = root / relative
    text = path.read_text(encoding="utf-8")
    assert old in text, (relative, old)
    path.write_text(text.replace(old, new), encoding="utf-8")


@pytest.fixture(autouse=True)
def _only_the_trees_hold_gco(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The extractors import gco.stacks.constants from the tree they read.

    This process has the repository's own package importable, which would answer for a
    tree that lacks one; a package that refuses to import, ahead of it, leaves the tree
    as the only source.
    """
    shadow = write_tree(
        tmp_path / "pyshadow",
        {"gco/__init__.py": 'raise ImportError("gco is importable only from the tree")\n'},
    )
    monkeypatch.syspath_prepend(str(shadow))


@pytest.fixture
def release(tmp_path: Path) -> Path:
    return write_tree(tmp_path / "release", {**RELEASE, "docs/UPGRADING.md": notes()})


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    """The tree under check: the release's files, which a test then changes."""
    return write_tree(tmp_path / "tree", {**RELEASE, "docs/UPGRADING.md": notes()})


def run(
    release: Path, tree: Path, capsys: pytest.CaptureFixture[str], *extra: str
) -> tuple[int, str, str]:
    status = check.main(["--old-tree", str(release), "--new-tree", str(tree), *extra])
    captured = capsys.readouterr()
    return status, captured.out, captured.err


def set_notes(tree: Path, *rows: str, shipped: str = "Text.") -> None:
    (tree / "docs/UPGRADING.md").write_text(notes(*rows, shipped=shipped), encoding="utf-8")


def read(root: Path, strict: bool = True) -> dict[str, object]:
    """``key: values`` of the pins :func:`check.read_pins` reads from ``root``."""
    with check._inside(root):
        return {key: pin.values for key, pin in check.read_pins(strict).items()}


# ── what is read ──────────────────────────────────────────────────────────────


def test_every_kind_of_deployed_pin_is_read_with_the_scans_extractors(release: Path) -> None:
    pins = read(release)
    assert pins == {
        "chart:keda": ("2.21.1",),
        "chart:argocd": ("10.20.2",),
        "chart:slinky-slurm": ("1.3.0",),
        "addon:eks-pod-identity-agent": ("v1.5.0-eksbuild.3",),
        "addon:metrics-server": ("v0.9.1-eksbuild.2",),
        "addon:aws-efs-csi-driver": ("v3.6.0-eksbuild.1",),
        "addon:amazon-cloudwatch-observability": ("v8.0.1-eksbuild.1",),
        "addon:aws-fsx-csi-driver": ("v1.11.0-eksbuild.1",),
        "addon:vpc-cni": ("v1.23.3-eksbuild.2",),
        "addon:coredns": ("v1.14.7-eksbuild.35",),
        # kube-proxy is pinned per minor, never as the add-on of cdk.json's minor.
        "kube-proxy:1.36": ("v1.36.0-eksbuild.65",),
        "kube-proxy:1.37": ("v1.37.0-eksbuild.39",),
        # One pin per image, across the files that name it.
        "image:docker.io/vllm/vllm-openai": ("v0.34.0",),
        "image:public.ecr.aws/docker/library/mariadb": ("11.8.10",),
        "image:nvcr.io/nvidia/k8s/dcgm-exporter": ("4.10.0",),
        "image:ghcr.io/example/argocd": ("v3.6.6",),
        "image:public.ecr.aws/docker/library/alpine": ("3.24.4",),
        "digest:AWS_CLI_IMAGE": (f"2.42.7@sha256:{DIGEST_A}",),
        "digest:ENDPOINT_TLS_PROXY_IMAGE": (f"3.14.10-slim@sha256:{DIGEST_A}",),
        "crossplane:function-go-templating": (f"v0.13.3@sha256:{DIGEST_A}",),
        "const:SLURM_IMAGE_TAG": ("26.11.0-ubuntu26.04",),
        "const:HEALTH_MONITORING_AGENT_TAG": ("1.0.2710.0_1.0.501.0",),
        "const:AURORA_POSTGRES_VERSION": ("17.11",),
        "const:VALKEY_MAJOR_ENGINE_VERSION": ("9",),
        "const:EMR_SERVERLESS_RELEASE_LABEL": ("emr-spark-8.2.0",),
        "const:LAMBDA_PYTHON_RUNTIME": ("PYTHON_3_14",),
        "const:LAMBDA_NODEJS_RUNTIME": ("NODEJS_26_X",),
        "const:PCS_MOUNT_EFS_SCRIPT": ("mount-efs-v1.0.0.sh",),
        "const:PCS_MOUNT_FSX_SCRIPT": ("mount-fsx-lustre-v1.0.0.sh",),
        "const:PCS_CLOUDWATCH_LOGS_SCRIPT": ("configure-cloudwatch-logs-v1.0.0.sh",),
        "const:PCS_DEFAULTS": ("26.05",),
        "const:DLAMI_SSM_PARAMETER": ("dlami-base-ubuntu2404",),
        "const:SAMPLE_NAME_PATTERN": ("al2023",),
        "cdk:kubernetes_version": ("1.37",),
        "cdk:bedrock.mission_default_model_id": ("global.anthropic.claude-opus-5-5",),
        "cdk:bedrock.capacity_advisor_default_model_id": ("global.anthropic.claude-opus-5-5",),
        "cdk:bedrock.claude_code_default_model_id": ("global.anthropic.claude-opus-5-5",),
        "cdk:bedrock.codex_default_model_id": ("global.openai.gpt-6.2-sol",),
        "cdk:bedrock.opencode_default_model_id": ("global.moonshotai.kimi-k3",),
        "cdk:bedrock.embedding_model_id": ("amazon.titan-embed-text-v2:0",),
        "cdk:vector_store.embedding_model_id": ("amazon.titan-embed-text-v2:0",),
    }
    with check._inside(release):
        alpine = check.read_pins(True)["image:public.ecr.aws/docker/library/alpine"]
        mariadb = check.read_pins(True)["image:public.ecr.aws/docker/library/mariadb"]
    assert alpine.sources == ("gco/slurm_config.py", "lambda/helm-installer/charts.yaml")
    assert mariadb.sources == (
        "gco/stacks/default_images.json",
        "lambda/kubectl-applier-simple/manifests/29-slurm-accounting-db.yaml",
    )


def test_an_image_the_files_pin_at_different_tags_holds_each_and_the_shortest_spelling(
    release: Path,
) -> None:
    edit(
        release,
        "lambda/kubectl-applier-simple/manifests/50-dcgm-exporter.yaml",
        "nvcr.io/nvidia/k8s/dcgm-exporter:4.10.0",
        "docker.io/library/busybox:1.37.0\n  - image: busybox:1.38.0",
    )
    with check._inside(release):
        busybox = check.read_pins(True)["image:docker.io/library/busybox"]
    assert busybox.values == ("1.37.0", "1.38.0")
    assert busybox.component == "`busybox` image"
    assert busybox.shown(ticks=True) == "`1.37.0`, `1.38.0`"


# ── what counts as named ─────────────────────────────────────────────────────


def test_trees_that_pin_the_same_versions_pass_whatever_the_notes_say(
    release: Path, tree: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(release, tree, capsys) == (0, "No deployed pin changed since v9.13.0.\n", "")


def test_a_bump_the_unreleased_group_names_passes_and_one_it_misses_fails_with_its_line(
    release: Path, tree: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    edit(tree, "lambda/helm-installer/charts.yaml", "version: 2.21.1", "version: 2.21.2")
    edit(tree, "gco/stacks/default_images.json", "v0.34.0", "v0.35.0")
    set_notes(tree, "| `keda` chart | 2.21.1 | 2.21.2 | KEDA rolls once. |")
    status, out, err = run(release, tree, capsys)
    assert (status, out) == (1, "")
    assert err.splitlines()[:2] == [
        "::error::docs/UPGRADING.md does not name 1 of the 2 deployed pins changed since"
        " v9.13.0 in ### Unreleased:",
        "  `vllm/vllm-openai` image: v0.34.0 -> v0.35.0 (gco/stacks/default_images.json)",
    ]
    assert "--suggest prints them" in err
    # A note of its own names a value as well as a row does.
    set_notes(
        tree,
        "| `keda` chart | 2.21.1 | 2.21.2 | KEDA rolls once. |",
        shipped="The default vLLM image moves to `vllm/vllm-openai:v0.35.0`.",
    )
    assert run(release, tree, capsys)[0] == 1, "the shipped group does not ship this tree"
    text = (tree / "docs/UPGRADING.md").read_text(encoding="utf-8")
    text = text.replace(
        "### v9.13.0",
        "#### vLLM v0.35.0\n\nSince the release after v9.13.0.\n\nv0.35.0.\n\n### v9.13.0",
    )
    (tree / "docs/UPGRADING.md").write_text(text, encoding="utf-8")
    assert run(release, tree, capsys) == (
        0,
        "docs/UPGRADING.md names each of the 2 deployed pins changed since v9.13.0"
        " (### Unreleased).\n",
        "",
    )


def change(key: str, old: tuple[str, ...] | None, new: tuple[str, ...] | None, **extra: str):
    def pin(values: tuple[str, ...]) -> object:
        return check.Pin(
            key, f"`{key}`", values, ("file",), extra.get("name", key), extra.get("context", "")
        )

    return check.Change(pin(old) if old else None, pin(new) if new else None)


@pytest.mark.parametrize(
    ("line", "is_named"),
    [
        ("| `keda` chart | 2.21.1 | 2.21.2 |", True),
        ("moves to v2.21.2.", True),
        ("(2.21.2)", True),
        ("`2.21.2`, then", True),
        ("version 12.21.2", False),
        ("version 2.21.20", False),
        ("version 2.21.2.1", False),
        ("version 0.2.21.2", False),
        ("version 2.21.2-rc1", False),
        ("tag x2.21.2", False),
    ],
)
def test_a_value_is_named_as_a_whole_version_never_inside_a_longer_one(
    line: str, is_named: bool
) -> None:
    assert check.named([line], change("chart:keda", ("2.21.1",), ("2.21.2",))) is is_named


def test_a_leading_v_is_optional_on_both_sides() -> None:
    assert check.named(
        ["moves to 1.22.0"], change("chart:cert-manager", ("v1.21.3",), ("v1.22.0",))
    )
    assert check.named(["moves to v1.22.0"], change("chart:cert-manager", ("1.21.3",), ("1.22.0",)))


def test_a_model_id_inside_a_longer_one_does_not_name_it() -> None:
    moved = change(
        "cdk:bedrock.x", ("global.anthropic.claude-opus-4",), ("global.anthropic.claude-opus-5",)
    )
    assert not check.named(["`global.anthropic.claude-opus-5-6`"], moved)
    assert not check.named(["`global.anthropic.claude-opus-5.1`"], moved)
    assert not check.named(["`global.anthropic.claude-opus-5:0`"], moved)
    assert check.named(["`global.anthropic.claude-opus-5`."], moved)


def test_a_digest_that_moved_under_its_tag_is_named_by_its_first_twelve_digits() -> None:
    old, new = f"2.44.6@sha256:{DIGEST_A}", f"2.44.6@sha256:{DIGEST_B}"
    moved = change("digest:AWS_CLI_IMAGE", (old,), (new,))
    assert moved.wanted() == [(f"sha256:{'b' * 12}", True)]
    assert not check.named(["AWS CLI 2.44.6, refreshed"], moved)
    assert check.named([f"refreshed to `sha256:{'b' * 12}`"], moved)
    assert check.named([f"refreshed to `sha256:{DIGEST_B}`"], moved)
    # A new tag is named by the tag, whatever its digest.
    retagged = change("digest:AWS_CLI_IMAGE", (old,), (f"2.44.7@sha256:{DIGEST_B}",))
    assert retagged.wanted() == [("2.44.7", False)]
    assert check.named(["AWS CLI 2.44.7"], retagged)


def test_the_kube_proxy_builds_and_the_valkey_major_are_named_only_beside_their_word() -> None:
    valkey = change(
        "const:VALKEY_MAJOR_ENGINE_VERSION",
        ("9",),
        ("10",),
        context="Valkey",
        name="VALKEY_MAJOR_ENGINE_VERSION",
    )
    assert not check.named(["Waits 10 minutes.", "The Valkey cache restarts."], valkey)
    assert check.named(["The valkey major moves to 10."], valkey)
    proxy = change(
        "kube-proxy:1.37", ("v1.37.0-eksbuild.39",), ("v1.37.0-eksbuild.51",), context="kube-proxy"
    )
    assert not check.named(["`v1.37.0-eksbuild.51`"], proxy)
    assert check.named(["| `kube-proxy` EKS add-on | `v1.37.0-eksbuild.51` |"], proxy)


def test_only_the_values_an_image_adds_must_be_named() -> None:
    moved = change("image:busybox", ("1.37.0", "1.38.0"), ("1.38.0", "1.39.0"))
    assert moved.wanted() == [("1.39.0", False)]
    assert check.named(["busybox 1.39.0"], moved)


def test_an_added_pin_needs_its_value_and_a_removed_one_its_name(
    release: Path, tree: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    edit(release, "gco/hyperpod_config.py", "HEALTH_MONITORING_AGENT_TAG", "OTHER_NAME")
    (tree / "lambda/kubectl-applier-simple/manifests/50-dcgm-exporter.yaml").unlink()
    status, _, err = run(release, tree, capsys)
    assert status == 1
    assert err.splitlines()[1:3] == [
        "  SageMaker HyperPod health-monitoring agent (`HEALTH_MONITORING_AGENT_TAG`):"
        " (not in v9.13.0) -> 1.0.2710.0_1.0.501.0 (gco/hyperpod_config.py)",
        "  `nvcr.io/nvidia/k8s/dcgm-exporter` image: 4.10.0 -> (removed)"
        " (lambda/kubectl-applier-simple/manifests/50-dcgm-exporter.yaml)",
    ]
    set_notes(
        tree,
        "| HyperPod agent | — | `1.0.2710.0_1.0.501.0` | New. |",
        "| `nvcr.io/nvidia/k8s/dcgm-exporter` image | `4.10.0` | — | Gone. |",
    )
    assert run(release, tree, capsys)[0] == 0


# ── suggestions and groups ───────────────────────────────────────────────────


def test_the_suggested_rows_name_every_pin_they_are_printed_for(
    release: Path, tree: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    edit(tree, "lambda/helm-installer/charts.yaml", "version: 2.21.1", "version: 2.21.2")
    edit(
        tree,
        "gco/stacks/constants.py",
        '"1.37": "v1.37.0-eksbuild.39"',
        '"1.37": "v1.37.0-eksbuild.51"',
    )
    edit(
        tree,
        "gco/stacks/constants.py",
        'VALKEY_MAJOR_ENGINE_VERSION = "9"',
        'VALKEY_MAJOR_ENGINE_VERSION = "10"',
    )
    edit(tree, "gco/services/inference_monitor_deployments.py", DIGEST_A, DIGEST_B)
    edit(tree, "cdk.json", "claude-opus-5-5", "claude-opus-5-6")
    (tree / "lambda/kubectl-applier-simple/manifests/50-dcgm-exporter.yaml").unlink()
    edit(release, "gco/slurm_config.py", "SLURM_IMAGE_TAG", "SLURM_TAG")
    status, out, err = run(release, tree, capsys, "--suggest")
    assert status == 1
    rows = out.splitlines()
    assert len(rows) == 9 == len(err.splitlines()) - 3
    # A chart version is written as the table writes them, without backticks.
    assert "| `keda` chart | 2.21.1 | 2.21.2 | TODO: say what the next deploy does |" in rows
    assert (
        "| `public.ecr.aws/aws-cli/aws-cli` image (`AWS_CLI_IMAGE`) | `2.42.7@sha256:aaaaaaaaaaaa` |"
        " `2.42.7@sha256:bbbbbbbbbbbb` | TODO: say what the next deploy does |"
    ) in rows
    assert "| Slurm images (`SLURM_IMAGE_TAG`) | — | `26.11.0-ubuntu26.04` |" in out
    assert "| `nvcr.io/nvidia/k8s/dcgm-exporter` image | `4.10.0` | — |" in out
    # Pasted as printed, the rows name every pin but still hold the placeholder.
    set_notes(tree, *rows)
    status, out, err = run(release, tree, capsys, "--suggest")
    assert (status, out) == (1, "")
    assert err.splitlines()[0] == (
        "::error::docs/UPGRADING.md has 9 lines in ### Unreleased that still hold the"
        " placeholder of a --suggest row:"
    )
    set_notes(tree, *(row.replace(check.PLACEHOLDER, "Rolls once.") for row in rows))
    assert run(release, tree, capsys, "--suggest")[:2] == (
        0,
        (
            "docs/UPGRADING.md names each of the 9 deployed pins changed since v9.13.0"
            " (### Unreleased).\n"
        ),
    )


def test_a_placeholder_left_in_the_shipping_group_fails_beside_a_missed_pin(
    release: Path, tree: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    edit(tree, "lambda/helm-installer/charts.yaml", "version: 2.21.1", "version: 2.21.2")
    edit(tree, "gco/stacks/default_images.json", "v0.34.0", "v0.35.0")
    unfinished = f"| `keda` chart | 2.21.1 | 2.21.2 | {check.PLACEHOLDER} |"
    set_notes(tree, unfinished)
    status, out, err = run(release, tree, capsys)
    assert (status, out) == (1, "")
    lines = err.splitlines()
    assert lines[:2] == [
        "::error::docs/UPGRADING.md has 1 line in ### Unreleased that still holds the"
        " placeholder of a --suggest row:",
        f"  {unfinished}",
    ]
    assert lines[2].startswith(f"Replace each {check.PLACEHOLDER!r} with what the next deploy")
    assert lines[3] == (
        "::error::docs/UPGRADING.md does not name 1 of the 2 deployed pins changed since"
        " v9.13.0 in ### Unreleased:"
    )
    # A released group is past the check: only the group that ships this tree counts.
    set_notes(
        tree,
        "| `keda` chart | 2.21.1 | 2.21.2 | KEDA rolls once. |",
        "| `vllm/vllm-openai` image | v0.34.0 | v0.35.0 | Endpoints keep theirs. |",
        shipped=unfinished,
    )
    assert run(release, tree, capsys)[0] == 0


def test_on_the_release_pull_request_the_group_named_for_version_ships_the_tree(
    release: Path, tree: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    edit(tree, "lambda/helm-installer/charts.yaml", "version: 2.21.1", "version: 2.21.2")
    set_notes(tree, shipped="| `keda` chart | 2.21.1 | 2.21.2 | KEDA rolls once. |")
    # VERSION is the release's own: its group shipped with it.
    status, _, err = run(release, tree, capsys)
    assert status == 1
    assert "in ### Unreleased:" in err
    # The bump renamed the group: VERSION names the release being cut.
    (tree / "VERSION").write_text("9.14.0\n", encoding="utf-8")
    text = notes(shipped="| `keda` chart | 2.21.1 | 2.21.2 | KEDA rolls once. |")
    (tree / "docs/UPGRADING.md").write_text(
        text.split("### Unreleased")[0] + "### v9.14.0" + text.split("### v9.13.0")[1],
        encoding="utf-8",
    )
    assert run(release, tree, capsys) == (
        0,
        "docs/UPGRADING.md names each of the 1 deployed pin changed since v9.13.0 (### v9.14.0).\n",
        "",
    )


def test_without_an_unreleased_group_every_changed_pin_is_missing(
    release: Path, tree: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    edit(tree, "lambda/helm-installer/charts.yaml", "version: 2.21.1", "version: 2.21.2")
    text = notes(shipped="2.21.2")
    (tree / "docs/UPGRADING.md").write_text(
        text.split("### Unreleased")[0] + "### v9.13.0" + text.split("### v9.13.0")[1],
        encoding="utf-8",
    )
    status, _, err = run(release, tree, capsys)
    assert status == 1
    assert err.splitlines()[0] == (
        "::error::docs/UPGRADING.md has no ### Unreleased group to name these 1 deployed pin"
        " changed since v9.13.0:"
    )
    assert "in ### Unreleased: a row" in err


# ── what cannot be read ──────────────────────────────────────────────────────


def test_a_tree_older_than_the_release_it_is_compared_with_is_an_error(
    release: Path, tree: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (release / "VERSION").write_text("9.14.0\n", encoding="utf-8")
    assert run(release, tree, capsys) == (
        2,
        "",
        "::error::this tree's VERSION 9.13.0 is older than v9.14.0, the release it is"
        " compared with; merge that release first\n",
    )


@pytest.mark.parametrize(
    ("broken", "message"),
    [
        ({"VERSION": None}, "cannot read {tree}/VERSION: No such file or directory"),
        ({"VERSION": "9.13\n"}, "{tree}/VERSION holds '9.13', not MAJOR.MINOR.PATCH"),
        (
            {"docs/UPGRADING.md": None},
            "cannot read {tree}/docs/UPGRADING.md: No such file or directory",
        ),
        (
            {"docs/UPGRADING.md": "## Release notes for running deployments\n\n#### Stray\n"},
            "docs/UPGRADING.md: the note '#### Stray' comes before the first release group;"
            " put it under ### Unreleased or ### vX.Y.Z",
        ),
    ],
    ids=["no VERSION", "a short VERSION", "no notes", "a note outside a group"],
)
def test_an_unreadable_version_or_release_notes_is_an_error(
    release: Path,
    tree: Path,
    capsys: pytest.CaptureFixture[str],
    broken: dict[str, str | None],
    message: str,
) -> None:
    for relative, text in broken.items():
        if text is None:
            (tree / relative).unlink()
        else:
            (tree / relative).write_text(text, encoding="utf-8")
    expected = f"::error::{message.format(tree=tree.resolve())}\n"
    assert run(release, tree, capsys) == (2, "", expected)


@pytest.mark.parametrize(
    ("relative", "old", "new", "what"),
    [
        ("lambda/helm-installer/charts.yaml", "charts:", "other:", "the charts"),
        (
            "lambda/helm-installer/charts.yaml",
            "version: 2.21.1",
            "",
            "the version of the keda chart",
        ),
        ("gco/stacks/constants.py", "EKS_ADDON_", "OTHER_", "the EKS add-on builds"),
        (
            "gco/stacks/constants.py",
            "EKS_ADDON_KUBE_PROXY_BY_MINOR",
            "OTHER",
            "EKS_ADDON_KUBE_PROXY_BY_MINOR",
        ),
        ("gco/stacks/default_images.json", '"images"', '"other"', "the default images"),
        ("gco/slurm_config.py", '"tag": "3.24.4"', '"other": 1', "SLURM_SIDECAR_IMAGE's tag"),
        (
            "gco/services/inference_monitor_tls.py",
            f"@sha256:{DIGEST_A}",
            "",
            "ENDPOINT_TLS_PROXY_IMAGE pinned by tag and digest",
        ),
        (
            "lambda/kubectl-applier-simple/manifests/post-helm-crossplane.yaml",
            "function-go-templating:",
            "other:",
            "the function-go-templating package pinned by tag and digest",
        ),
        (
            "gco/hyperpod_config.py",
            "HEALTH_MONITORING_AGENT_TAG",
            "OTHER",
            "HEALTH_MONITORING_AGENT_TAG",
        ),
        ("lambda/pcs-lookup/handler.py", "sample_ami", "other", "SAMPLE_NAME_PATTERN"),
        ("cdk.json", "codex_default_model_id", "codex", "context.bedrock.codex_default_model_id"),
    ],
)
def test_a_pin_this_tree_has_the_file_for_but_cannot_read_is_an_error_naming_it(
    release: Path,
    tree: Path,
    capsys: pytest.CaptureFixture[str],
    relative: str,
    old: str,
    new: str,
    what: str,
) -> None:
    edit(tree, relative, old, new)
    status, out, err = run(release, tree, capsys)
    assert (status, out) == (2, "")
    assert err == (
        f"::error::could not read {what} from {relative}; if it moved or went, move"
        " check_release_note_pins.py with it\n"
    )
    # The release's tree is read leniently: there the same file holds a pin added since.
    edit(release, relative, old, new)
    with check._inside(release):
        check.read_pins(strict=False)


def test_a_file_a_tree_lacks_holds_no_pin_and_the_vector_store_model_is_optional(
    release: Path, tree: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    vector_store = ', "vector_store": {"embedding_model_id": "amazon.titan-embed-text-v2:0"}'
    for root in (release, tree):
        for relative in ("gco/pcs_config.py", "gco/slurm_config.py"):
            (root / relative).unlink()
        edit(root, "cdk.json", vector_store, "")
    assert run(release, tree, capsys)[0] == 0
    pins = read(tree)
    for key in (
        "cdk:vector_store.embedding_model_id",
        "const:PCS_DEFAULTS",
        "const:SLURM_IMAGE_TAG",
    ):
        assert key not in pins
    # The Slurm sidecar's image is still pinned by the chart values.
    assert pins["image:public.ecr.aws/docker/library/alpine"] == ("3.24.4",)
    (tree / "cdk.json").unlink()
    assert not [key for key in read(tree) if key.startswith("cdk:")]


# ── the command line and its CI step ─────────────────────────────────────────


def test_the_tree_under_check_defaults_to_the_working_directory(
    release: Path, tree: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tree)
    assert check.main(["--old-tree", str(release)]) == 0
    assert capsys.readouterr().out == "No deployed pin changed since v9.13.0.\n"


def test_the_script_runs_as_a_program_from_any_directory(
    release: Path, tree: Path, tmp_path: Path
) -> None:
    edit(tree, "lambda/helm-installer/charts.yaml", "version: 2.21.1", "version: 2.21.2")
    result = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / ".github/scripts/check_release_note_pins.py"),
            "--old-tree",
            str(release),
            "--new-tree",
            str(tree),
            "--suggest",
        ],
        cwd=tmp_path,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert (result.returncode, result.stdout) == (
        1,
        "| `keda` chart | 2.21.1 | 2.21.2 | TODO: say what the next deploy does |\n",
    ), result.stderr


def test_the_module_puts_the_repository_on_sys_path_to_import_the_notes_parser(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Run as a file, the script has only its own directory on sys.path.

    Under pytest the root is already there, so the module is executed again
    with the root removed.
    """
    monkeypatch.setattr(sys, "path", [entry for entry in sys.path if entry != str(REPO_ROOT)])
    spec = importlib.util.spec_from_file_location(
        "_check_release_note_pins_pathless",
        REPO_ROOT / ".github/scripts/check_release_note_pins.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Its dataclasses look their module up while the class is made.
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    assert str(REPO_ROOT) in sys.path
    assert module.upgrade_notes.SECTION == "## Release notes for running deployments"


def test_upgrade_compat_runs_the_check_right_after_it_checks_the_release_out() -> None:
    workflow = yaml.safe_load(
        (REPO_ROOT / ".github/workflows/unit-tests.yml").read_text(encoding="utf-8")
    )
    steps = workflow["jobs"]["unit-cli-upgrade-compat"]["steps"]
    names = [step.get("name", "") for step in steps]
    step = steps[names.index("Check out the newest release in a worktree") + 1]
    assert step["name"] == "The release notes name every deployed pin changed since that release"
    assert step["run"].split() == [
        "python3",
        ".github/scripts/check_release_note_pins.py",
        "--old-tree",
        '"${RUNNER_TEMP}/previous-release"',
        "--suggest",
    ]
