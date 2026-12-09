"""Validate Kubernetes manifests with kubeconform (schema, not just YAML syntax).

Confirms that every hand-authored manifest this repo ships — the
kubectl-applier's own manifests and the `examples/` gallery — is not just
parseable YAML but a *schema-valid* Kubernetes (or supported CRD) resource.
`kubeconform` (https://github.com/yannh/kubeconform) does the actual schema
check; this script exists to bridge four gaps kubeconform can't close on its
own:

  Template placeholders: `lambda/kubectl-applier-simple/manifests/*.yaml`
    contains `{{PLACEHOLDER}}` tokens the kubectl-applier Lambda substitutes
    at deploy time (see `handler.py` / `gco/stacks/regional/manifests.py`). Raw, these
    aren't valid YAML in several spots (bare scalars, a block-list
    placeholder), so kubeconform can't even parse the file. This script
    renders every placeholder to a schema-shaped stub first — enough to make
    the YAML parse and the field types check out, not a claim about the real
    runtime value.

  Non-Kubernetes files under `examples/`: that directory also ships a DAG
    orchestration file (`pipeline-dag.yaml`, a GCO-specific format, not a K8s
    manifest) and JSON metric/state fixtures used by other examples. Those
    are excluded by construction (only `*.yaml`/`*.yml` under `examples/` are
    scanned, and `pipeline-dag.yaml` is skipped by name).

  Defaulted required fields: a CRD can mark a field required and also give
    it a default. The API server fills the default in before it validates,
    so a manifest may leave the field out, but kubeconform validates the
    document as written and reports the field missing. For the fields in
    `_API_SERVER_DEFAULTS` (kro's `ResourceGraphDefinition`
    `spec.schema.scope`), the rendered copy gets the value the API server
    would fill in.

  EKS Auto Mode's NodePool budget reasons: Auto Mode serves its own
    `karpenter.sh/v1` NodePool CRD, which names the node-repair disruption
    budget reason `NodeNotHealthy`; upstream Karpenter, whose schema the
    catalog carries, names it `Unhealthy`. The manifests use the Auto Mode
    name and the rendered copy gets the upstream one
    (`apply_auto_mode_budget_reasons()`).

Schema resolution: kubeconform's bundled catalog only covers upstream
Kubernetes, and is resolved at the cluster's minor (`-kubernetes-version
<cdk.json kubernetes_version>.0`, see `kubernetes_schema_version()`) rather
than kubeconform's floating `master` default, so a field the deployed API
server does not know yet fails here. CRDs this repo depends on (Karpenter `NodePool`, the AWS Load
Balancer Controller Gateway API configuration CRDs, Kueue, KEDA) are resolved
via the community datreeio/CRDs-catalog, read at the commit `CRD_CATALOG_COMMIT`
pins, as a second `-schema-location`. Two CRDs used in
`examples/` aren't in that catalog yet (KubeRay's `RayCluster`, Volcano's
`Job`) — those are validated for YAML-shape only (via the structural check)
and explicitly `-skip`ped in the schema pass so kubeconform doesn't report a
false "no schema found" error for them. Every schema is downloaded over HTTPS
from GitHub's raw content host, and kubeconform's own retries are brief, so a
run whose only failures are schema downloads is repeated after a pause
(`SCHEMA_DOWNLOAD_RETRY_DELAYS`), with the schemas already fetched kept in a
`-cache` directory for the run; downloads that still fail exit 2, as a network
failure rather than a manifest problem.

Usage::

    # Validate both directories with the real kubeconform binary (the CI gate):
    python3 .github/scripts/validate_k8s_manifests.py

    # Validate a specific directory, file, or quoted glob. --path is repeatable:
    python3 .github/scripts/validate_k8s_manifests.py --path examples/simple-job.yaml
    python3 .github/scripts/validate_k8s_manifests.py --path 'examples/**/*.yaml'

    # Point at a different kubeconform binary:
    python3 .github/scripts/validate_k8s_manifests.py --kubeconform-binary /usr/local/bin/kubeconform

Exit codes::

    0  every scanned manifest is schema-valid (or intentionally skipped)
    1  one or more manifests failed validation
    2  unexpected I/O / argument error (kubeconform missing, directory absent),
       or schema downloads that still fail after SCHEMA_DOWNLOAD_RETRY_DELAYS

The module is importable from the test suite — call ``render_placeholders()``,
``apply_api_server_defaults()``, ``apply_auto_mode_budget_reasons()``,
``collect_target_files()``, or
``iter_target_files()`` directly to exercise the logic without invoking the
binary.
"""

from __future__ import annotations

import argparse
import glob
import json
import re
import shutil
import subprocess  # used only to invoke the pinned `kubeconform` binary with fixed argv
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import yaml

_REPO_ROOT = Path(__file__).resolve().parents[2]

# Directories this script scans by default. Each entry is a directory
# relative to the repo root; every ``*.yaml``/``*.yml`` file directly inside
# it is a candidate (no recursion: nested directories are listed explicitly).
DEFAULT_TARGET_DIRS = (
    "lambda/kubectl-applier-simple/manifests",
    "examples",
    # The Git path examples/argocd-gitops-job.yaml syncs: never submitted
    # through GCO, so this schema check is its only pre-cluster validation.
    "examples/gitops/hello-job",
)

# Files that are YAML but not Kubernetes manifests, so they're excluded by
# name rather than left for kubeconform to fail on a missing 'kind'/'apiVersion'.
#   - pipeline-dag.yaml: a GCO DAG-orchestration definition (see `gco dag`,
#     tests/test_mission_validation.py-style docs). Its own structure is
#     checked separately in CI (integration:k8s:manifest-schema's "Validate
#     DAG pipeline definitions" step) — validating it against the K8s schema
#     would always fail because it deliberately has no 'kind'.
NON_MANIFEST_FILENAMES = frozenset({"pipeline-dag.yaml"})

# GVK-qualified (not bare-Kind) skips for CRDs used in examples/ that the
# datreeio/CRDs-catalog fallback doesn't (yet) carry a schema for. GVK
# qualification matters here specifically because Volcano's Job kind
# collides with the built-in batch/v1 Job — a bare `-skip Job` would also
# skip every ordinary Job manifest in the repo.
SCHEMA_UNAVAILABLE_SKIPS = (
    "ray.io/v1/RayCluster",  # KubeRay — not in datreeio/CRDs-catalog
    "batch.volcano.sh/v1alpha1/Job",  # Volcano — not in datreeio/CRDs-catalog
    # Kubeflow Trainer v2 — not in datreeio/CRDs-catalog. The shipped
    # torch-distributed runtime is validated more strongly than a catalog
    # lookup could: validate_helm_charts.py's trainer runtime lockstep
    # re-renders the pinned kubeflow-trainer chart online and requires the
    # manifest to reproduce it spec-for-spec; the TrainJob example's shape
    # is exercised by the submission pipeline's decomposition tests and the
    # live example run.
    "trainer.kubeflow.org/v1alpha1/TrainJob",
    "trainer.kubeflow.org/v1alpha1/ClusterTrainingRuntime",
    # AWS LBC gateway CRDs at their v1 storage version (v3.5.0+) — the
    # datreeio catalog only carries the deprecated v1beta1 schemas. These two
    # resources are instead schema-validated against the exact pinned CRD
    # bundle by validate_helm_charts.py's gateway-lockstep check, which is
    # stronger than the catalog lookup this skip bypasses.
    "gateway.k8s.aws/v1/LoadBalancerConfiguration",
    "gateway.k8s.aws/v1/TargetGroupConfiguration",
    # Slinky slurm-operator Token (post-helm-slurm-api-access.yaml) — the
    # catalog carries no slinky.slurm.net schemas. The manifest's spec keys
    # are pinned against the v1.2.3 CRD by tests/test_kubectl_applier.py
    # (TestSlurmApiAccessManifest), and the live Slurm validation action
    # applies it to a real API server serving that CRD.
    "slinky.slurm.net/v1beta1/Token",
    # The example-defined BatchJob APIs. No catalog can carry them: their
    # schemas are the companion examples themselves (the Crossplane XRD in
    # crossplane-batch-api.yaml, the kro RGD in kro-batch-api.yaml), which ARE
    # schema-validated here, and the example harness applies each instance to a
    # real API server serving that schema.
    "examples.gco.io/v1alpha1/BatchJob",
    "kro.run/v1alpha1/BatchJob",
)

# Required fields a CRD also defaults, keyed by (apiVersion, kind): the path to
# each field and the value the API server fills in. A structural schema's
# defaults are applied before the object is validated, so a manifest may leave
# such a field out, but kubeconform validates the document as written and would
# report it missing. apply_api_server_defaults() adds the default to the
# rendered copy only. A value the manifest sets is kept, and a missing parent
# object is left for kubeconform to report.
#
#   kro.run/v1alpha1 ResourceGraphDefinition spec.schema.scope: kro v0.9.0
#   added it (Namespaced or Cluster, default Namespaced, immutable once set),
#   and the datreeio catalog has marked it required since its kro v0.9.4
#   refresh (2026-10-18). examples/kro-batch-api.yaml leaves it out on
#   purpose: a kro older than v0.9.0 does not know the field, and kubectl's
#   strict field validation would then reject the whole definition.
_API_SERVER_DEFAULTS: dict[tuple[str, str], tuple[tuple[tuple[str, ...], str], ...]] = {
    ("kro.run/v1alpha1", "ResourceGraphDefinition"): ((("spec", "schema", "scope"), "Namespaced"),),
}

# EKS Auto Mode serves its own karpenter.sh/v1 NodePool CRD. Its disruption
# budget reasons differ from upstream Karpenter's, whose schema the catalog
# carries, in one name: node repair is NodeNotHealthy on Auto Mode and Unhealthy
# upstream. A live Auto Mode cluster's CRD allows exactly
# AUTO_MODE_BUDGET_REASONS. The manifests use the Auto Mode name, which the
# clusters GCO deploys to accept, and apply_auto_mode_budget_reasons() gives the
# rendered copy the upstream name for it. tests/test_k8s_manifest_validation.py
# holds every shipped NodePool to AUTO_MODE_BUDGET_REASONS, so the upstream-only
# name, which kubeconform would pass, fails there instead.
AUTO_MODE_BUDGET_REASONS = frozenset({"Underutilized", "Empty", "Drifted", "NodeNotHealthy"})
_UPSTREAM_BUDGET_REASONS = {"NodeNotHealthy": "Unhealthy"}

# kubeconform's own default schema catalog (upstream Kubernetes resources).
DEFAULT_SCHEMA_LOCATION = "default"

# The upstream schemas are validated at the cluster's minor, not kubeconform's
# floating ``master`` default: ``-kubernetes-version`` is derived from
# ``context.kubernetes_version`` in cdk.json (the single source for the EKS
# minor) with patch ``0``. Built-in resource schemas do not change within a
# minor, every ``vX.Y.0`` is in the catalog kubeconform fetches from
# (yannh/kubernetes-json-schema) long before EKS ships that minor, and no
# patch bump elsewhere in the repo can race the catalog. So a manifest that
# uses a field the cluster's API server does not yet know fails here instead
# of at deploy time, and nothing changes in this script when the minor moves.
CDK_JSON_PATH = _REPO_ROOT / "cdk.json"
_KUBERNETES_MINOR_RE = re.compile(r"^(\d+)\.(\d+)$")


def kubernetes_schema_version(cdk_json: Path = CDK_JSON_PATH) -> str:
    """Return the ``X.Y.0`` kubeconform ``-kubernetes-version`` for the cluster minor.

    Raises ``ValueError`` when cdk.json has no usable
    ``context.kubernetes_version`` (the gate must not silently fall back to
    ``master``).
    """
    try:
        context = json.loads(cdk_json.read_text(encoding="utf-8")).get("context", {})
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read {cdk_json}: {exc}") from exc
    minor = context.get("kubernetes_version")
    if not isinstance(minor, str) or not _KUBERNETES_MINOR_RE.fullmatch(minor.strip()):
        raise ValueError(
            f"{cdk_json}: context.kubernetes_version must be a 'major.minor' string "
            f"(for example '1.37'), got {minor!r}"
        )
    return f"{minor.strip()}.0"


# Community-maintained CRD catalog covering Karpenter, EKS Auto Mode, Kueue,
# KEDA, and hundreds of other CRDs — see https://github.com/datreeio/CRDs-catalog.
# kubeconform tries -schema-location entries in order and stops at the first
# match, so this is consulted only when a Kind isn't a built-in K8s resource.
#
# The catalog is read at one commit of its main branch, never at main itself,
# so a schema upstream adds, tightens or drops changes this gate's verdict
# only when the pin moves. Its last release is v0.0.12 (2023-07), older than
# schemas this repository needs, so a main commit is the pin. The monthly
# dependency scan (CI tooling) reports when main moves past it; to move it, set
# CRD_CATALOG_COMMIT to main's head and run this script.
CRD_CATALOG_REPOSITORY = "datreeio/CRDs-catalog"
CRD_CATALOG_COMMIT = "b50f3fbc45169a14b6d2d3f767b32fd96ef4a3fa"
CRD_CATALOG_SCHEMA_LOCATION = (
    f"https://raw.githubusercontent.com/{CRD_CATALOG_REPOSITORY}/{CRD_CATALOG_COMMIT}/"
    "{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json"
)

# kubeconform fetches each schema over HTTPS and gives up after three quick
# attempts, so a raw.githubusercontent.com outage of a minute or two failed the
# job with "failed downloading schema at ..." on a manifest it never read. When
# every failure of a run is a schema download (a message starting with one of
# SCHEMA_DOWNLOAD_ERRORS), main() waits each of SCHEMA_DOWNLOAD_RETRY_DELAYS
# seconds in turn and runs kubeconform again. The run's -cache directory keeps
# the schemas already fetched, so a retry downloads only the ones that failed.
# Any other failure is reported at once: repeating a run cannot fix a manifest.
SCHEMA_DOWNLOAD_ERRORS = ("failed downloading schema at ", "error while downloading schema at ")
SCHEMA_DOWNLOAD_RETRY_DELAYS = (15, 45)
# The pause between attempts, under a name of its own: the tests replace it
# rather than time.sleep, which subprocess also calls while it waits.
_sleep = time.sleep

_PLACEHOLDER_RE = re.compile(r"\{\{[A-Za-z_]+\}\}")

# A handful of placeholders sit in *structural* or *typed* positions where a
# generic string stub would either break YAML parsing or fail the schema's
# type check. Each needs a stub shaped like the real substitution.
#
#   {{VPC_ENDPOINT_CIDR_BLOCKS}} expands to one or more `- ipBlock: {cidr: ...}`
#   list entries (see gco/stacks/regional/manifests.py / the NetworkPolicy
#   `to:` block in 03-network-policies.yaml) — the placeholder sits at the
#   start of a YAML sequence, so it needs a real sequence item, not a string.
#
#   {{ARGOCD_SOURCE_REPOS}} / {{ARGOCD_GITOPS_SYNC_POLICY}} are rendered by
#   gco/argocd_config.py::compute_argocd_replacements as single-line JSON (a
#   YAML flow sequence / mapping) — the AppProject ``sourceRepos`` list in
#   post-helm-argocd-access.yaml and the root Application ``syncPolicy`` object
#   in post-helm-argocd-gitops.yaml — so their stubs must be JSON of the same
#   shape, not a string.
_STRUCTURAL_STUBS: dict[str, str] = {
    "{{VPC_ENDPOINT_CIDR_BLOCKS}}": '- ipBlock:\n            cidr: "10.0.0.0/16"',
    # The PCS controller's range in post-helm-pcs-network.yaml's ipBlock.
    "{{PCS_RESTAPI_CIDR}}": "10.0.0.0/16",
    "{{ARGOCD_SOURCE_REPOS}}": '["https://github.com/example/*"]',
    "{{ARGOCD_GITOPS_SYNC_POLICY}}": '{"automated": {"selfHeal": true, "prune": false}}',
    # The platform ALB health check in post-helm-gateway.yaml: bare integers
    # the TargetGroupConfiguration CRD bounds (interval 5-300, timeout 2-120,
    # thresholds 2-10), so they render to the shipped defaults of
    # gco/gateway_health_check_config.py rather than the generic integer 1.
    "{{GATEWAY_HEALTH_CHECK_INTERVAL_SECONDS}}": "15",
    "{{GATEWAY_HEALTH_CHECK_TIMEOUT_SECONDS}}": "5",
    "{{GATEWAY_HEALTHY_THRESHOLD_COUNT}}": "2",
    "{{GATEWAY_UNHEALTHY_THRESHOLD_COUNT}}": "2",
    # The keep-warm GPU pool's consolidateAfter (47-nodepool-gpu-keep-warm.yaml):
    # the NodePool schema's duration pattern refuses the generic stub, so it
    # renders to the shipped default window of gco/keep_warm.py.
    "{{GPU_KEEP_WARM_WINDOW}}": "10m",
}

# Placeholders that sit in a bare (unquoted) numeric scalar position — e.g.
# `pollingInterval: {{QP_POLLING_INTERVAL}}` in post-helm-sqs-consumer.yaml.
# These must render to a bare integer, not a quoted string, or the field
# fails the schema's `type: integer` check.
_INTEGER_PLACEHOLDER_TOKENS: frozenset[str] = frozenset(
    {
        "{{INFERENCE_PROXY_TLS_CPU_TARGET_UTILIZATION}}",
        "{{INFERENCE_PROXY_MIN_REPLICAS}}",
        "{{INFERENCE_PROXY_MAX_REPLICAS}}",
        "{{MP_REPLICAS}}",
        "{{MP_HPA_MAX_REPLICAS}}",
        "{{MP_HPA_CPU_TARGET_UTILIZATION}}",
        "{{QP_POLLING_INTERVAL}}",
        "{{QP_SUCCESSFUL_JOBS_HISTORY}}",
        "{{QP_FAILED_JOBS_HISTORY}}",
        "{{QP_MAX_CONCURRENT_JOBS}}",
    }
)

# Placeholders that sit in Kubernetes *quantity* positions (e.g. the Kueue
# ClusterQueue `nominalQuota` fields in post-helm-kueue-default-queues.yaml,
# which reuse the namespace-quota tokens). CRD catalog schemas enforce the
# quantity regex, which the generic stub fails; a literal 1 is valid whether
# the position is quoted or bare.
_QUANTITY_PLACEHOLDER_TOKENS: frozenset[str] = frozenset(
    {
        "{{INFERENCE_PROXY_TLS_CPU_REQUEST}}",
        "{{MP_CPU_LIMIT}}",
        "{{MP_MEMORY_LIMIT}}",
        "{{QUOTA_MAX_CPU}}",
        "{{QUOTA_MAX_MEMORY}}",
        "{{QUOTA_MAX_GPU}}",
        # The default ClusterQueue's vpc.amazonaws.com/efa quota
        # (gco.resource_governance.kueue_efa_quota).
        "{{QUOTA_MAX_EFA}}",
        # The default ClusterQueue's eks.amazonaws.com/nitro-sandbox quota,
        # one slot per pod (the namespace pod quota).
        "{{QUOTA_MAX_PODS}}",
        # The HyperPod ClusterQueue's nominal quotas
        # (post-helm-kueue-hyperpod-queue.yaml), from cdk.json hyperpod.queue.
        "{{HYPERPOD_QUEUE_MAX_CPU}}",
        "{{HYPERPOD_QUEUE_MAX_MEMORY}}",
        "{{HYPERPOD_QUEUE_MAX_GPU}}",
        "{{HYPERPOD_QUEUE_MAX_EFA}}",
        # The Slurm accounting database's volumeClaimTemplate size
        # (29-slurm-accounting-db.yaml).
        "{{SLURM_ACCOUNTING_DB_STORAGE_SIZE}}",
    }
)

# Every other placeholder (quoted string values, and the couple of bare
# `image: {{...}}` lines) renders fine as a generic string stub — YAML
# treats an unquoted bare word as a string scalar automatically.
_GENERIC_STUB = "placeholder-value"

# The Local Zone template (48-nodepool-local-zones.yaml) holds only its gated
# {{LOCAL_ZONE_NODE_POOLS}} placeholder, which the regional stack replaces with
# each zone's NodeClass and NodePools. It renders here to the documents of one
# sample zone, from the same renderer, so kubeconform checks what deploys;
# tests/test_local_zones.py keeps the sample equal to tests/_local_zone_manifests.py.
LOCAL_ZONE_TEMPLATE_PLACEHOLDER = "{{LOCAL_ZONE_NODE_POOLS}}"
LOCAL_ZONE_SAMPLE = {
    "zone": "us-west-2-lax-1a",
    "role": "gco-auto-mode-node-role",
    "subnet_id": "subnet-0123456789abcdef0",
    "security_group_id": "sg-0123456789abcdef0",
}


def render_local_zone_sample() -> str:
    """The rendered documents of :data:`LOCAL_ZONE_SAMPLE` (gco/local_zones.py)."""
    # The job installs the project (pip install -e .) before running this.
    from gco.local_zones import LocalZoneNodeClass, render_local_zone_manifests

    return render_local_zone_manifests([LocalZoneNodeClass(**LOCAL_ZONE_SAMPLE)])


def render_placeholders(text: str) -> str:
    """Replace every ``{{PLACEHOLDER}}`` token with a schema-shaped stub.

    This is a validation-time rendering only — it exists to make templated
    manifests parseable and schema-checkable, not to model what the
    kubectl-applier Lambda actually substitutes at deploy time. See the
    module docstring for why each stub category exists.
    """
    if LOCAL_ZONE_TEMPLATE_PLACEHOLDER in text:
        text = text.replace(LOCAL_ZONE_TEMPLATE_PLACEHOLDER, render_local_zone_sample())
    for token, stub in _STRUCTURAL_STUBS.items():
        text = text.replace(token, stub)
    for token in _INTEGER_PLACEHOLDER_TOKENS | _QUANTITY_PLACEHOLDER_TOKENS:
        text = text.replace(token, "1")
    return _PLACEHOLDER_RE.sub(_GENERIC_STUB, text)


def apply_api_server_defaults(text: str) -> str:
    """Add the defaults the API server would fill in (see ``_API_SERVER_DEFAULTS``).

    Text in which no document needs a default is returned unchanged, so every
    other file reaches kubeconform exactly as rendered. Text that is not valid
    YAML is also returned unchanged, for kubeconform to report.
    """
    if not any(kind in text for _api_version, kind in _API_SERVER_DEFAULTS):
        return text
    try:
        documents = list(yaml.safe_load_all(text))
    except yaml.YAMLError:
        return text
    changed = False
    for document in documents:
        if not isinstance(document, dict):
            continue
        api_version, kind = document.get("apiVersion"), document.get("kind")
        if not isinstance(api_version, str) or not isinstance(kind, str):
            continue
        for path, value in _API_SERVER_DEFAULTS.get((api_version, kind), ()):
            parent: Any = document
            for key in path[:-1]:
                parent = parent.get(key) if isinstance(parent, dict) else None
            if isinstance(parent, dict) and path[-1] not in parent:
                parent[path[-1]] = value
                changed = True
    if not changed:
        return text
    dumped: str = yaml.safe_dump_all(
        [document for document in documents if document is not None], sort_keys=False
    )
    return dumped


def _nodepool_budgets(document: Any) -> list[Any]:
    """A ``karpenter.sh/v1`` NodePool's disruption budgets; ``[]`` for anything else."""
    if not isinstance(document, dict) or (document.get("apiVersion"), document.get("kind")) != (
        "karpenter.sh/v1",
        "NodePool",
    ):
        return []
    spec = document.get("spec")
    disruption = spec.get("disruption") if isinstance(spec, dict) else None
    budgets = disruption.get("budgets") if isinstance(disruption, dict) else None
    return budgets if isinstance(budgets, list) else []


def apply_auto_mode_budget_reasons(text: str) -> str:
    """Give NodePool budget reasons upstream Karpenter's names (see ``AUTO_MODE_BUDGET_REASONS``).

    Only the ``reasons`` lists of a ``karpenter.sh/v1`` NodePool's
    ``spec.disruption.budgets`` change. Text in which none changes is returned
    unchanged, as is text that is not valid YAML, for kubeconform to report.
    """
    if not any(name in text for name in _UPSTREAM_BUDGET_REASONS):
        return text
    try:
        documents = list(yaml.safe_load_all(text))
    except yaml.YAMLError:
        return text
    changed = False
    for document in documents:
        for budget in _nodepool_budgets(document):
            reasons = budget.get("reasons") if isinstance(budget, dict) else None
            if not isinstance(reasons, list):
                continue
            upstream = [
                _UPSTREAM_BUDGET_REASONS.get(reason, reason) if isinstance(reason, str) else reason
                for reason in reasons
            ]
            if upstream != reasons:
                budget["reasons"] = upstream
                changed = True
    if not changed:
        return text
    dumped: str = yaml.safe_dump_all(
        [document for document in documents if document is not None], sort_keys=False
    )
    return dumped


def _manifest_files_in_directory(directory: Path) -> list[Path]:
    """Return supported direct-child manifests from one directory."""
    files: list[Path] = []
    for pattern in ("*.yaml", "*.yml"):
        for path in sorted(directory.glob(pattern)):
            if path.name not in NON_MANIFEST_FILENAMES:
                files.append(path.resolve())
    return files


def collect_target_files(targets: tuple[str, ...]) -> tuple[list[Path], list[str]]:
    """Resolve every explicit directory, file, or glob independently.

    Valid files are returned even when another input is invalid so callers can
    still validate and report them. Errors preserve one entry per bad explicit
    input. Directories retain the historical direct-child-only behavior; quoted
    globs can opt into recursion with ``**``.
    """
    files: list[Path] = []
    errors: list[str] = []
    seen: set[Path] = set()

    def add(path: Path) -> None:
        resolved = path.resolve()
        if resolved not in seen:
            seen.add(resolved)
            files.append(resolved)

    for raw_target in targets:
        expanded = Path(raw_target).expanduser()
        resolved_input = expanded if expanded.is_absolute() else _REPO_ROOT / expanded

        if glob.has_magic(str(expanded)):
            matches = [
                Path(match) for match in sorted(glob.glob(str(resolved_input), recursive=True))
            ]
            matched_manifests: list[Path] = []
            for match in matches:
                if match.is_dir():
                    matched_manifests.extend(_manifest_files_in_directory(match))
                elif (
                    match.is_file()
                    and match.suffix in (".yaml", ".yml")
                    and match.name not in NON_MANIFEST_FILENAMES
                ):
                    matched_manifests.append(match.resolve())
            if not matched_manifests:
                errors.append(f"{raw_target}: glob matched no Kubernetes YAML manifests")
                continue
            for path in matched_manifests:
                add(path)
            continue

        if not resolved_input.exists():
            errors.append(f"{raw_target}: path does not exist")
            continue
        if resolved_input.is_dir():
            directory_files = _manifest_files_in_directory(resolved_input)
            if not directory_files:
                errors.append(f"{raw_target}: directory contains no Kubernetes YAML manifests")
                continue
            for path in directory_files:
                add(path)
            continue
        if resolved_input.is_file():
            if resolved_input.suffix not in (".yaml", ".yml"):
                errors.append(f"{raw_target}: explicit file is not .yaml or .yml")
            elif resolved_input.name in NON_MANIFEST_FILENAMES:
                errors.append(f"{raw_target}: explicit file is not a Kubernetes manifest")
            else:
                add(resolved_input)
            continue
        errors.append(f"{raw_target}: unsupported input type")

    return files, errors


def iter_target_files(target_dirs: tuple[str, ...] = DEFAULT_TARGET_DIRS) -> list[Path]:
    """Compatibility wrapper returning valid manifest files only.

    Use :func:`collect_target_files` when input errors must be surfaced.
    """
    files, _errors = collect_target_files(target_dirs)
    return files


def _rendered_relative_path(path: Path) -> Path:
    """Return a collision-safe relative location for a rendered source file."""
    resolved = path.resolve()
    try:
        return resolved.relative_to(_REPO_ROOT.resolve())
    except ValueError:
        # Explicit absolute paths outside the repository are still supported.
        # Preserve their path below a marker rather than flattening basenames.
        return Path("_external", *resolved.parts[1:])


def render_tree(files: list[Path], dest: Path) -> list[Path]:
    """Render files beneath ``dest`` while preserving source-relative paths.

    Repository files retain their repository-relative path, preventing files
    with the same basename in different inputs from overwriting one another.
    Returns the rendered paths for callers/tests that need the mapping.
    """
    rendered_paths: list[Path] = []
    dest.mkdir(parents=True, exist_ok=True)
    for path in files:
        text = path.read_text(encoding="utf-8")
        rendered = render_placeholders(text) if "{{" in text else text
        rendered = apply_auto_mode_budget_reasons(apply_api_server_defaults(rendered))
        rendered_path = dest / _rendered_relative_path(path)
        rendered_path.parent.mkdir(parents=True, exist_ok=True)
        rendered_path.write_text(rendered, encoding="utf-8")
        rendered_paths.append(rendered_path)
    return rendered_paths


def run_kubeconform(
    directory: Path,
    *,
    kubeconform_binary: str = "kubeconform",
    strict: bool = True,
    extra_schema_locations: tuple[str, ...] = (CRD_CATALOG_SCHEMA_LOCATION,),
    skip_gvks: tuple[str, ...] = SCHEMA_UNAVAILABLE_SKIPS,
    kubernetes_version: str | None = None,
    schema_cache: Path | None = None,
) -> tuple[int, object]:
    """Run kubeconform against every manifest in ``directory``, JSON output.

    ``kubernetes_version`` is the ``-kubernetes-version`` the upstream schemas
    are resolved at; ``None`` derives it from cdk.json via
    :func:`kubernetes_schema_version`. ``schema_cache`` is a directory, outside
    ``directory``, where kubeconform keeps the schemas it downloads
    (``-cache``), so a second run reads them from disk.

    Returns ``(returncode, parsed_json)``. ``parsed_json`` is ``{}`` if
    kubeconform produced no parseable JSON (e.g. the binary is missing —
    callers should check that separately via ``shutil.which`` before calling).
    """
    if kubernetes_version is None:
        kubernetes_version = kubernetes_schema_version()
    cmd = [
        kubeconform_binary,
        "-output",
        "json",
        "-summary",
        "-verbose",
        "-kubernetes-version",
        kubernetes_version,
        "-schema-location",
        DEFAULT_SCHEMA_LOCATION,
    ]
    for location in extra_schema_locations:
        cmd.extend(["-schema-location", location])
    if skip_gvks:
        cmd.extend(["-skip", ",".join(skip_gvks)])
    if strict:
        cmd.append("-strict")
    if schema_cache is not None:
        cmd.extend(["-cache", str(schema_cache)])
    cmd.append(str(directory))

    proc = subprocess.run(  # nosemgrep: dangerous-subprocess-use-audit - fixed argv, no shell=True
        cmd,
        capture_output=True,
        text=True,
        check=False,
        timeout=180,
    )
    try:
        parsed = json.loads(proc.stdout) if proc.stdout.strip() else {}
    except json.JSONDecodeError:
        parsed = {}
    return proc.returncode, parsed


_KUBECONFORM_STATUS_TO_SUMMARY = {
    "statusValid": "valid",
    "statusInvalid": "invalid",
    "statusError": "errors",
    "statusSkipped": "skipped",
}
_KUBECONFORM_RESOURCE_FIELDS = frozenset({"filename", "kind", "name", "version", "status", "msg"})
_KUBECONFORM_BLANK_RESOURCE_FIELDS = ("kind", "name", "version", "status", "msg")


def _is_kubeconform_separator_record(resource: object) -> bool:
    """Recognize kubeconform v0.8.0's record for a leading YAML separator.

    The pinned binary emits one record with a filename but empty semantic
    fields when a file starts with ``---``. Match that exact shape so a
    partially populated record or a future unknown field still fails closed.
    """
    return (
        isinstance(resource, dict)
        and set(resource) == _KUBECONFORM_RESOURCE_FIELDS
        and isinstance(resource["filename"], str)
        and bool(resource["filename"])
        and all(resource[field] == "" for field in _KUBECONFORM_BLANK_RESOURCE_FIELDS)
    )


def validate_kubeconform_output(
    result: object,
    *,
    expected_filenames: set[str],
) -> list[str]:
    """Validate kubeconform's JSON envelope and per-file resource accounting.

    A zero process exit code is not sufficient: blank, malformed, truncated,
    or structurally incomplete JSON must fail closed rather than reporting
    ``OK: 0 manifest(s)``. Multi-document inputs may produce many resource
    records, so completeness is based on exact rendered filenames instead of
    comparing aggregate record and file counts.
    """
    if not isinstance(result, dict):
        return ["top-level JSON value is not an object"]

    errors: list[str] = []
    raw_resources = result.get("resources")
    if not isinstance(raw_resources, list):
        return ["'resources' is missing or is not an array"]
    resources = [
        resource for resource in raw_resources if not _is_kubeconform_separator_record(resource)
    ]
    if not resources:
        errors.append("'resources' is empty")

    expected = {str(Path(filename).resolve(strict=False)) for filename in expected_filenames}
    observed: set[str] = set()
    actual_counts = dict.fromkeys(_KUBECONFORM_STATUS_TO_SUMMARY.values(), 0)
    for index, resource in enumerate(resources):
        if not isinstance(resource, dict):
            errors.append(f"resources[{index}] is not an object")
            continue

        filename = resource.get("filename")
        if not isinstance(filename, str) or not filename:
            errors.append(f"resources[{index}].filename is missing or is not a non-empty string")
        else:
            observed.add(str(Path(filename).resolve(strict=False)))

        status = resource.get("status")
        summary_field = (
            _KUBECONFORM_STATUS_TO_SUMMARY.get(status) if isinstance(status, str) else None
        )
        if summary_field is None:
            errors.append(f"resources[{index}] has unknown status {status!r}")
            continue
        actual_counts[summary_field] += 1

    missing = sorted(expected - observed)
    if missing:
        errors.append("no resource result was returned for input file(s): " + ", ".join(missing))
    unexpected = sorted(observed - expected)
    if unexpected:
        errors.append(
            "resource results were returned for unexpected file(s): " + ", ".join(unexpected)
        )

    summary = result.get("summary")
    if not isinstance(summary, dict):
        errors.append("'summary' is missing or is not an object")
        return errors

    for field, actual_count in actual_counts.items():
        reported_count = summary.get(field)
        if (
            isinstance(reported_count, bool)
            or not isinstance(reported_count, int)
            or reported_count < 0
        ):
            errors.append(f"summary.{field} is missing or is not a non-negative integer")
        elif reported_count != actual_count:
            errors.append(
                f"summary.{field} reports {reported_count}, but resources contain {actual_count}"
            )

    return errors


def only_schema_downloads_failed(result: object) -> bool:
    """Whether every failure kubeconform reported is a schema download.

    ``False`` when nothing failed, when any failure is something else, and for
    output that is not a kubeconform result: only a download is worth trying
    again (``SCHEMA_DOWNLOAD_ERRORS``).
    """
    resources = result.get("resources") if isinstance(result, dict) else None
    failed = [
        resource
        for resource in (resources if isinstance(resources, list) else [])
        if isinstance(resource, dict) and resource.get("status") in ("statusInvalid", "statusError")
    ]
    return bool(failed) and all(
        resource.get("status") == "statusError"
        and str(resource.get("msg") or "").startswith(SCHEMA_DOWNLOAD_ERRORS)
        for resource in failed
    )


def run_kubeconform_retrying_downloads(
    directory: Path,
    *,
    schema_cache: Path,
    retry_delays: tuple[int, ...],
    **options: Any,
) -> tuple[int, object]:
    """:func:`run_kubeconform`, run again after each delay while only schema downloads fail.

    Returns the last run's ``(returncode, parsed_json)``.
    """
    rc, result = run_kubeconform(directory, schema_cache=schema_cache, **options)
    for attempt, delay in enumerate(retry_delays, start=2):
        if not only_schema_downloads_failed(result):
            break
        print(
            f"kubeconform could not download every schema; retrying in {delay}s "
            f"(attempt {attempt} of {len(retry_delays) + 1}).",
            file=sys.stderr,
        )
        _sleep(delay)
        rc, result = run_kubeconform(directory, schema_cache=schema_cache, **options)
    return rc, result


def format_failures(result: dict[str, Any]) -> list[str]:
    """Turn kubeconform's per-resource JSON records into readable error lines.

    Only ``statusInvalid`` and ``statusError`` are failures — ``statusValid``
    and ``statusSkipped`` (the two explicitly ``-skip``ped CRDs) are fine.
    """
    lines: list[str] = []
    for resource in result.get("resources", []):
        status = resource.get("status")
        if status not in ("statusInvalid", "statusError"):
            continue
        filename = resource.get("filename", "<unknown file>")
        kind = resource.get("kind") or "<unparsed>"
        name = resource.get("name") or ""
        label = f"{kind} {name}".strip()
        msg = resource.get("msg", "")
        lines.append(f"{filename}: {label}: {msg}")
    return lines


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument(
        "--path",
        action="append",
        dest="paths",
        help=(
            "Directory, YAML file, or glob to validate (relative to repo root or absolute). "
            "Repeatable; quote glob patterns so Python expands them. Defaults to both "
            "lambda/kubectl-applier-simple/manifests and examples."
        ),
    )
    parser.add_argument(
        "--kubeconform-binary",
        default="kubeconform",
        help="kubeconform executable to use (default: 'kubeconform' on PATH).",
    )
    parser.add_argument(
        "--no-strict",
        action="store_true",
        help="Disable kubeconform's -strict mode (allow unknown/additional properties).",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Print a per-resource OK line in addition to failures.",
    )
    return parser


def _print_input_errors(errors: list[str]) -> None:
    if not errors:
        return
    print(f"ERROR: {len(errors)} manifest input problem(s) found:", file=sys.stderr)
    for error in errors:
        print(f"  - {error}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    targets = tuple(args.paths) if args.paths else DEFAULT_TARGET_DIRS
    files, input_errors = collect_target_files(targets)

    if shutil.which(args.kubeconform_binary) is None:
        _print_input_errors(input_errors)
        print(
            f"ERROR: '{args.kubeconform_binary}' not found on PATH. "
            "Install it (see Dockerfile.cli / docs/MAINTENANCE.md) or pass "
            "--kubeconform-binary.",
            file=sys.stderr,
        )
        return 2

    if not files:
        _print_input_errors(input_errors)
        if not input_errors:
            print(f"ERROR: no *.yaml/*.yml files found for {targets}", file=sys.stderr)
        return 2

    try:
        kubernetes_version = kubernetes_schema_version()
    except ValueError as exc:
        _print_input_errors(input_errors)
        print(f"ERROR: cannot derive the Kubernetes schema version: {exc}", file=sys.stderr)
        return 2

    with (
        tempfile.TemporaryDirectory(prefix="gco-k8s-validate-") as tmp,
        tempfile.TemporaryDirectory(prefix="gco-k8s-schemas-") as cache,
    ):
        rendered_dir = Path(tmp)
        rendered_paths = render_tree(files, rendered_dir)
        expected_filenames = {str(path) for path in rendered_paths}
        rc, result = run_kubeconform_retrying_downloads(
            rendered_dir,
            schema_cache=Path(cache),
            retry_delays=SCHEMA_DOWNLOAD_RETRY_DELAYS,
            kubeconform_binary=args.kubeconform_binary,
            strict=not args.no_strict,
            kubernetes_version=kubernetes_version,
        )

    output_errors = validate_kubeconform_output(
        result,
        expected_filenames=expected_filenames,
    )
    result_dict = result if isinstance(result, dict) else {}

    if args.verbose and not output_errors:
        for resource in result_dict.get("resources", []):
            if resource.get("status") == "statusValid":
                kind = resource.get("kind") or ""
                name = resource.get("name") or ""
                print(f"ok    {resource.get('filename')}: {kind} {name}".rstrip())

    failures = format_failures(result_dict) if not output_errors else []
    downloads_failed = not output_errors and only_schema_downloads_failed(result_dict)
    summary = result_dict.get("summary", {})
    if downloads_failed:
        print()
        print(
            f"ERROR: kubeconform could not download {len(failures)} schema(s) in "
            f"{len(SCHEMA_DOWNLOAD_RETRY_DELAYS) + 1} attempts:"
        )
        for line in failures:
            print(f"  - {line}")
        print()
        print(
            "No manifest was found invalid. Check that raw.githubusercontent.com "
            "is reachable, then run the validation again."
        )
    elif failures:
        print()
        print(f"ERROR: {len(failures)} Kubernetes manifest validation problem(s) found:")
        for line in failures:
            print(f"  - {line}")
        print()
        print(
            "Fix the manifest (or, if this is a new CRD with no upstream schema "
            "yet, add it to SCHEMA_UNAVAILABLE_SKIPS in "
            "validate_k8s_manifests.py with a comment explaining why; if the "
            "catalog marks a field required that the API server defaults, add "
            "it to _API_SERVER_DEFAULTS instead)."
        )
    _print_input_errors(input_errors)
    runtime_failure = bool(output_errors) or downloads_failed or (rc != 0 and not failures)
    if output_errors:
        print("ERROR: kubeconform returned unusable JSON output:", file=sys.stderr)
        for error in output_errors:
            print(f"  - {error}", file=sys.stderr)
    elif rc != 0 and not failures:
        # A non-zero process result without resource validation failures is an
        # invocation/runtime error, even if a partial JSON document was emitted.
        print("ERROR: kubeconform exited non-zero without validation failures.", file=sys.stderr)

    # Input/runtime errors take precedence, but valid supplied files were still
    # rendered and validated above so one missing path cannot mask their report.
    if input_errors or runtime_failure:
        return 2
    if failures:
        return 1

    print(
        f"OK: {summary.get('valid', 0)} manifest(s) are schema-valid against Kubernetes "
        f"{kubernetes_version} ({summary.get('skipped', 0)} intentionally skipped: GVKs "
        "with no catalog schema, listed in SCHEMA_UNAVAILABLE_SKIPS)."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
