"""
Lambda handler for applying Kubernetes manifests to EKS clusters.

This Lambda function is triggered by CloudFormation Custom Resources during
stack deployment. It applies Kubernetes manifests (namespaces, deployments,
services, RBAC, Karpenter NodePools, etc.) to the EKS cluster.

Key Features:
- Pure Python implementation (no Docker/kubectl binary required)
- Generates EKS authentication tokens using STS presigned URLs
- Supports create/update operations with idempotent behavior
- Handles placeholder replacement for dynamic values (image URIs, etc.)
- Two-pass deployment: main pass then post-Helm pass for CRD-dependent resources

Manifest Naming Convention:
    NN-name.yaml        Applied in the main pass (before Helm)
    post-helm-*.yaml    Applied in the post-Helm pass (after Helm installs CRDs)

    Files with unreplaced {{PLACEHOLDER}} values are automatically skipped,
    enabling optional features (FSx, Valkey, queue processor).

Environment Variables:
    CLUSTER_NAME: Name of the EKS cluster
    REGION: AWS region where the cluster is deployed

CloudFormation Properties:
    ClusterName: EKS cluster name
    Region: AWS region
    ImageReplacements: Dict of placeholder -> value mappings
    SkipDeletionOnStackDelete: If "true", don't delete resources on stack deletion
    PostHelm: "true" to apply only post-helm-* manifests (after Helm installs CRDs)
"""

import base64
import copy
import json
import logging
import os
import re
import time
from datetime import UTC
from typing import Any

import boto3
import urllib3
import yaml
from eks_bearer_token import eks_bearer_token
from kubernetes import client, dynamic
from kubernetes.client.exceptions import ApiException
from kubernetes.dynamic.exceptions import NotFoundError, ResourceNotFoundError

# <pyflowchart-code-diagram> BEGIN - auto-inserted, do not edit
# Flowchart(s) generated from this file:
#   * ``lambda_handler`` -> ``diagrams/code_diagrams/lambda/kubectl-applier-simple/handler.lambda_handler.html``
#     (PNG: ``diagrams/code_diagrams/lambda/kubectl-applier-simple/handler.lambda_handler.png``)
# After changing one of these functions, run ``python diagrams/generate.py --code-only``.
# <pyflowchart-code-diagram> END


# Configure logging for CloudWatch
# In Lambda, the root logger is already configured, so we need to set the level explicitly
logger = logging.getLogger()
logger.setLevel(logging.INFO)

# Lazy-initialized AWS clients
_eks_client = None

# CloudFormation response status constants
SUCCESS = "SUCCESS"
FAILED = "FAILED"

# Feature-gate placeholders follow an UPPER_SNAKE token convention
# ({{CLUSTER_OBSERVABILITY_ENABLED}}, {{FSX_FILE_SYSTEM_ID}}, {{VALKEY_ENDPOINT}},
# ...). A manifest that still contains one *after* substitution belongs to a
# feature that is turned off, so the file is skipped. The character class is
# deliberately restricted to A-Z/0-9/_ so the check never matches lower- or
# mixed-case double-brace tokens that are legitimate *content* in an applied
# manifest — e.g. Grafana dashboard legend fields ({{gpu}}, {{service}},
# {{Hostname}}) in the observability dashboard ConfigMaps, which must survive
# substitution untouched and be applied verbatim.
_UNRESOLVED_PLACEHOLDER_RE = re.compile(r"\{\{[A-Z0-9_]+\}\}")
_HPA_REPLICA_OWNERSHIP_ANNOTATION = "gco.aws/hpa-controls-replicas"
_POST_HELM_PREFIX = "post-helm-"
_CLUSTER_SCOPE = "<cluster>"
_MAX_PLANNING_FAILURES = 20
_MAX_VALIDATION_FAILURES = 20
_GATEWAY_DELETE_WAIT_SECONDS = 270
_GATEWAY_DELETE_POLL_SECONDS = 5

# Gateway API resources are installed after the pinned CRD bootstrap. Keep the
# exact group/version/plural/scope mapping in one place so apply and teardown
# cannot drift onto different objects.
_GATEWAY_CUSTOM_OBJECTS: dict[str, tuple[str, str, str, bool]] = {
    "GatewayClass": ("gateway.networking.k8s.io", "v1", "gatewayclasses", True),
    "Gateway": ("gateway.networking.k8s.io", "v1", "gateways", False),
    "HTTPRoute": ("gateway.networking.k8s.io", "v1", "httproutes", False),
    "LoadBalancerConfiguration": (
        "gateway.k8s.aws",
        "v1",
        "loadbalancerconfigurations",
        False,
    ),
    "TargetGroupConfiguration": (
        "gateway.k8s.aws",
        "v1",
        "targetgroupconfigurations",
        False,
    ),
}

# Kueue queue-topology resources applied by post-helm-kueue-default-queues.yaml.
# Kept separate from _GATEWAY_CUSTOM_OBJECTS because gateway kinds get the
# ALB-finalizer teardown treatment while these are ordinary CRs; the same
# group/version/plural/scope discipline applies so apply and pruning cannot
# drift onto different objects. tests/test_kubectl_applier.py pins this map
# against the manifests directory exactly like the gateway map.
_QUEUEING_CUSTOM_OBJECTS: dict[str, tuple[str, str, str, bool]] = {
    "ResourceFlavor": ("kueue.x-k8s.io", "v1beta2", "resourceflavors", True),
    "ClusterQueue": ("kueue.x-k8s.io", "v1beta2", "clusterqueues", True),
    "LocalQueue": ("kueue.x-k8s.io", "v1beta2", "localqueues", False),
}

# cert-manager resources behind GCO's internal PKI
# (post-helm-api-workload-certificates.yaml): the cluster-scoped bootstrap and
# CA ClusterIssuers, and the namespaced Certificates they sign (the CA itself
# and every in-cluster TLS leaf). cert-manager's chart installs the CRDs, so
# these are POST-HELM kinds; the file sorts before the Gateway resources.
# Issuer stays supported for namespaced issuers even though GCO ships none.
_CERT_MANAGER_CUSTOM_OBJECTS: dict[str, tuple[str, str, str, bool]] = {
    "ClusterIssuer": ("cert-manager.io", "v1", "clusterissuers", True),
    "Issuer": ("cert-manager.io", "v1", "issuers", False),
    "Certificate": ("cert-manager.io", "v1", "certificates", False),
}

# Argo CD objects GCO owns for the self-managed Argo CD (helm.argocd): the
# fenced AppProject (post-helm-argocd-access.yaml) and the optional root
# Application (post-helm-argocd-gitops.yaml). The argo-cd chart installs their
# CRDs, so they belong to the POST-HELM pass. Ordinary namespaced CRs in the
# ``argocd`` namespace; readiness is exact existence only — a tenant
# repository that fails to sync must never fail a GCO deployment (``gco gitops
# status`` and the Argo CD UI surface sync/health instead).
_ARGOCD_CUSTOM_OBJECTS: dict[str, tuple[str, str, str, bool]] = {
    "AppProject": ("argoproj.io", "v1alpha1", "appprojects", False),
    "Application": ("argoproj.io", "v1alpha1", "applications", False),
}
# The Crossplane composition function GCO installs for the self-managed
# Crossplane (helm.crossplane; post-helm-crossplane.yaml). Cluster-scoped; the
# chart installs its CRD, so it is a POST-HELM kind. Readiness is exact
# existence only — the package pull is Crossplane's to report.
_CROSSPLANE_CUSTOM_OBJECTS: dict[str, tuple[str, str, str, bool]] = {
    "Function": ("pkg.crossplane.io", "v1", "functions", True),
}
# The trust-manager Bundle that publishes the internal CA certificate to
# MLflow's clients in gco-jobs (post-helm-mlflow-tls.yaml). Cluster-scoped; the
# trust-manager chart installs its CRD, so it is a POST-HELM kind. Readiness
# is a Synced condition for the current generation: trust-manager has written
# the target ConfigMap from the current spec and source.
_TRUST_MANAGER_CUSTOM_OBJECTS: dict[str, tuple[str, str, str, bool]] = {
    "Bundle": ("trust.cert-manager.io", "v1alpha1", "bundles", True),
}

# Prometheus Operator kinds (monitoring.coreos.com) the applier creates or
# patches through the custom-objects API, with their resource plurals.
_MONITORING_CUSTOM_OBJECT_PLURALS: dict[str, str] = {
    "ServiceMonitor": "servicemonitors",
    "PodMonitor": "podmonitors",
    "PrometheusRule": "prometheusrules",
    # v1alpha1: the API version comes from the manifest's apiVersion, so the
    # static-target scrape of the AWS PCS controller
    # (post-helm-pcs-observability.yaml) shares this path.
    "ScrapeConfig": "scrapeconfigs",
}

# A Secret annotated with this marker names (comma-separated) the data keys
# the applier fills with a fresh random value when it CREATES the Secret. An
# existing Secret is never overwritten: the generated values are credentials
# other objects already hold (a database's password), so a later apply only
# adds keys the Secret is missing. The manifest itself carries no data for
# those keys, so no credential ever appears in the repository, the Step
# Functions input or the applier's logs. Used for the Slurm accounting
# database (29-slurm-accounting-db.yaml).
_GENERATE_SECRET_KEYS_ANNOTATION = "gco.io/generate-keys"  # nosec B105  # annotation key
_GENERATED_SECRET_BYTES = 32

# Services annotated with this marker are validated for exact existence only;
# a ready EndpointSlice endpoint is not required. Reserved for Services whose
# backends schedule exclusively onto accelerator nodes that a fresh cluster
# does not have yet (for example the DCGM exporter DaemonSet).
_ALLOW_EMPTY_ENDPOINTS_ANNOTATION = "gco.io/allow-empty-endpoints"

# This is the authoritative set of kinds the applier knows how to create or
# patch. Planning rejects anything else before the first Kubernetes mutation,
# which prevents a newly added raw manifest from being silently ignored.
_SUPPORTED_MANIFEST_KINDS = frozenset(
    {
        "APIService",
        "AppProject",
        "Application",
        "Bundle",
        "Certificate",
        "ClusterIssuer",
        "ClusterRole",
        "ClusterRoleBinding",
        "ClusterTrainingRuntime",
        "ConfigMap",
        "CronJob",
        "CustomResourceDefinition",
        "DaemonSet",
        "Deployment",
        "DeviceClass",
        "EC2NodeClass",
        "Function",
        "Gateway",
        "GatewayClass",
        "HTTPRoute",
        "HorizontalPodAutoscaler",
        "Issuer",
        "Job",
        "Lease",
        "LimitRange",
        "LoadBalancerConfiguration",
        "Namespace",
        "NetworkPolicy",
        "NodeClass",
        "NodePool",
        "PersistentVolume",
        "PersistentVolumeClaim",
        "Pod",
        "ClusterQueue",
        "LocalQueue",
        "PodDisruptionBudget",
        "PodMonitor",
        "PriorityClass",
        "PrometheusRule",
        "ResourceFlavor",
        "ResourceQuota",
        "Role",
        "RoleBinding",
        "ScaledJob",
        "ScaledObject",
        "ScrapeConfig",
        "Secret",
        "Service",
        "ServiceAccount",
        "ServiceMonitor",
        "StatefulSet",
        "StorageClass",
        "TargetGroupConfiguration",
        "Token",
        "ValidatingAdmissionPolicy",
        "ValidatingAdmissionPolicyBinding",
    }
)
_CLUSTER_SCOPED_KINDS = frozenset(
    {
        "APIService",
        "Bundle",
        "ClusterIssuer",
        "ClusterQueue",
        "ClusterRole",
        "ClusterRoleBinding",
        "ClusterTrainingRuntime",
        "CustomResourceDefinition",
        "DeviceClass",
        "EC2NodeClass",
        "Function",
        "GatewayClass",
        "Namespace",
        "NodeClass",
        "NodePool",
        "PersistentVolume",
        "PriorityClass",
        "ResourceFlavor",
        "StorageClass",
        "ValidatingAdmissionPolicy",
        "ValidatingAdmissionPolicyBinding",
    }
)
_IDENTITY_FIELDS = ("apiVersion", "kind", "namespace", "name", "sourceFile", "phase")


def _public_manifest_identity(resource: dict[str, Any]) -> dict[str, str]:
    """Return the serializable, normalized identity for a planned resource."""
    return {field: resource[field] for field in _IDENTITY_FIELDS}


def _planning_error_message(errors: list[str], failure_count: int) -> str:
    """Build a bounded planning failure with enough source context to act on."""
    hidden = failure_count - len(errors)
    suffix = f"; ... {hidden} additional error(s)" if hidden else ""
    return "Manifest planning failed: " + "; ".join(errors) + suffix


# ---------------------------------------------------------------------------
# Cross-phase ServiceAccount/token-projection consistency guard.
#
# The 2026-08 SQS submission-path outage: hardening a ServiceAccount with
# ``automountServiceAccountToken: false`` (base phase) and projecting the
# compensating kubernetes-audience token onto its workload (post-Helm phase)
# are one logical change split across two apply invocations. A redeploy that
# ran only the base pass left the live queue-processor pod with no way to
# authenticate to the Kubernetes API, crash-looping before its first SQS
# receive. The two files cannot apply in one transaction (the ScaledJob needs
# KEDA CRDs that do not exist in the base phase), so the planner enforces the
# pairing instead — and because BOTH phases are always planned before either
# is applied, a violation fails the base pass too.

# Standard in-cluster credential mount point the kubernetes client reads.
_KUBE_SERVICEACCOUNT_MOUNT = "/var/run/secrets/kubernetes.io/serviceaccount"

# Where each workload kind keeps its pod spec.
_POD_SPEC_PATHS: dict[str, tuple[str, ...]] = {
    "Pod": ("spec",),
    "Deployment": ("spec", "template", "spec"),
    "StatefulSet": ("spec", "template", "spec"),
    "DaemonSet": ("spec", "template", "spec"),
    "Job": ("spec", "template", "spec"),
    "CronJob": ("spec", "jobTemplate", "spec", "template", "spec"),
    "ScaledJob": ("spec", "jobTargetRef", "template", "spec"),
}


def _planned_pod_spec(document: dict[str, Any]) -> dict[str, Any] | None:
    """Return the pod spec embedded in a planned workload document, if any."""
    path = _POD_SPEC_PATHS.get(str(document.get("kind")))
    if path is None:
        return None
    node: Any = document
    for key in path:
        if not isinstance(node, dict):
            return None
        node = node.get(key)
    return node if isinstance(node, dict) else None


def _pod_spec_projects_service_account_token(pod_spec: dict[str, Any]) -> bool:
    """True when a projected serviceAccountToken is mounted at the standard path."""
    token_volumes: set[str] = set()
    for volume in pod_spec.get("volumes") or []:
        if not isinstance(volume, dict):
            continue
        projected = volume.get("projected")
        if not isinstance(projected, dict):
            continue
        sources = projected.get("sources") or []
        has_token_source = any(
            isinstance(source, dict) and "serviceAccountToken" in source for source in sources
        )
        if has_token_source and isinstance(volume.get("name"), str):
            token_volumes.add(volume["name"])
    if not token_volumes:
        return False
    for containers_key in ("containers", "initContainers", "ephemeralContainers"):
        containers = pod_spec.get(containers_key) or []
        if not isinstance(containers, list):
            continue
        for container in containers:
            if not isinstance(container, dict):
                continue
            for mount in container.get("volumeMounts") or []:
                if (
                    isinstance(mount, dict)
                    and mount.get("mountPath") == _KUBE_SERVICEACCOUNT_MOUNT
                    and mount.get("name") in token_volumes
                ):
                    return True
    return False


def _automount_disabled_service_accounts(
    planned: list[dict[str, Any]],
) -> dict[tuple[str, str], str]:
    """Planned ServiceAccounts with automount disabled, keyed by (namespace, name)."""
    disabled: dict[tuple[str, str], str] = {}
    for item in planned:
        if item["kind"] != "ServiceAccount":
            continue
        if item["document"].get("automountServiceAccountToken") is False:
            disabled[(item["namespace"], item["name"])] = item["sourceFile"]
    return disabled


def _rbac_bound_service_accounts(planned: list[dict[str, Any]]) -> set[tuple[str, str]]:
    """ServiceAccounts referenced as subjects by planned (Cluster)RoleBindings.

    An RBAC binding is the planned inventory's own declaration that the
    ServiceAccount is expected to call the Kubernetes API. Accounts with
    automount disabled and NO binding (workload identities that only hold
    AWS credentials, e.g. the inference proxy) are deliberately exempt from
    the token-projection invariant.
    """
    bound: set[tuple[str, str]] = set()
    for item in planned:
        if item["kind"] not in ("RoleBinding", "ClusterRoleBinding"):
            continue
        default_namespace = item["namespace"] if item["kind"] == "RoleBinding" else None
        for subject in item["document"].get("subjects") or []:
            if not isinstance(subject, dict) or subject.get("kind") != "ServiceAccount":
                continue
            name = subject.get("name")
            namespace = subject.get("namespace") or default_namespace
            if isinstance(name, str) and isinstance(namespace, str):
                bound.add((namespace, name))
    return bound


def _service_account_token_projection_errors(
    phases: dict[str, list[dict[str, Any]]],
) -> list[str]:
    """Cross-phase invariant: hardened, API-bound SAs need a projected token.

    For every planned ServiceAccount (either phase) that sets
    ``automountServiceAccountToken: false`` AND is bound to the Kubernetes
    API by a planned RoleBinding/ClusterRoleBinding, every planned workload
    whose pod spec runs as that account must mount a projected
    serviceAccountToken at ``/var/run/secrets/kubernetes.io/serviceaccount``.
    """
    planned = phases["base"] + phases["post-helm"]
    disabled = _automount_disabled_service_accounts(planned)
    if not disabled:
        return []
    bound = _rbac_bound_service_accounts(planned)
    guarded = {identity: source for identity, source in disabled.items() if identity in bound}
    if not guarded:
        return []

    errors: list[str] = []
    for item in planned:
        pod_spec = _planned_pod_spec(item["document"])
        if pod_spec is None:
            continue
        service_account = pod_spec.get("serviceAccountName")
        if not isinstance(service_account, str) or not service_account:
            continue
        source_file = guarded.get((item["namespace"], service_account))
        if source_file is None:
            continue
        if _pod_spec_projects_service_account_token(pod_spec):
            continue
        errors.append(
            f"{item['sourceFile']}: {item['kind']}/{item['namespace']}/{item['name']} runs as "
            f"ServiceAccount {service_account!r} ({source_file}), which sets "
            "automountServiceAccountToken: false and is RBAC-bound to the Kubernetes API, "
            f"but mounts no projected serviceAccountToken at {_KUBE_SERVICEACCOUNT_MOUNT} - "
            "the pod would have no credentials. Project the token (see the "
            "kubernetes-api-token volume in post-helm-sqs-consumer.yaml) or ship both "
            "halves of the hardening in one release"
        )
    return errors


def _log_service_account_automount_flip(
    v1: Any,
    document: dict[str, Any],
    namespace: str,
    name: str,
    plan: dict[str, Any],
) -> None:
    """Name the workloads affected when automount is being flipped to false.

    Clusters created by an older release are supported: their live
    ServiceAccount may still automount tokens while the incoming manifest
    disables it. This apply is the exact moment previously-running pods
    lose ambient credentials, so log every planned workload that references
    the account and whether each already carries the compensating projected
    token — the diagnostic that would have named the queue processor on the
    redeploy that caused the SQS outage. Best-effort: any read failure
    skips the diagnostic, never the apply.
    """
    if document.get("automountServiceAccountToken") is not False:
        return
    try:
        live = v1.read_namespaced_service_account(name, namespace)
    except ApiException as e:
        if e.status != 404:
            logger.debug(
                "Automount-flip check could not read live ServiceAccount %s/%s: %s",
                namespace,
                name,
                e,
            )
        return
    except Exception as e:  # pragma: no cover - defensive; diagnostics never block
        logger.debug("Automount-flip check failed for ServiceAccount %s/%s: %s", namespace, name, e)
        return
    if getattr(live, "automount_service_account_token", None) is False:
        return  # Already hardened on the live cluster; nothing is flipping.

    references: list[str] = []
    for item in plan["phases"]["base"] + plan["phases"]["post-helm"]:
        pod_spec = _planned_pod_spec(item["document"])
        if (
            pod_spec is None
            or item["namespace"] != namespace
            or pod_spec.get("serviceAccountName") != name
        ):
            continue
        projected = _pod_spec_projects_service_account_token(pod_spec)
        references.append(
            f"{item['phase']}:{item['sourceFile']} {item['kind']}/{item['name']} "
            f"projected-token={'present' if projected else 'MISSING'}"
        )
    logger.warning(
        "ServiceAccount %s/%s: automountServiceAccountToken is being flipped to false on a "
        "live cluster; planned workloads running as it: %s",
        namespace,
        name,
        "; ".join(references) or "<none>",
    )


def plan_manifests(
    manifests_dir: str,
    replacements: object,
) -> dict[str, Any]:
    """Plan the complete raw-manifest inventory without mutating the cluster.

    Files are scanned in lexical order. Replacements are literal string
    replacements, then an unresolved UPPER_SNAKE placeholder gates the entire
    file out. Every remaining nonempty YAML document must have an exact,
    supported identity and be unique across both apply phases.

    ``replacements`` is the ``ImageReplacements`` value exactly as it
    arrived in the CloudFormation / Step Functions event, so it is typed
    ``object`` and validated here: anything but a string-to-string mapping
    is reported as a planning failure rather than trusted.
    """
    phases: dict[str, list[dict[str, Any]]] = {"base": [], "post-helm": []}
    skipped: dict[str, list[str]] = {"base": [], "post-helm": []}
    feature_gates: dict[str, set[str]] = {"base": set(), "post-helm": set()}
    errors: list[str] = []
    failure_count = 0
    seen: dict[tuple[str, str, str, str], str] = {}

    def add_error(message: str) -> None:
        nonlocal failure_count
        failure_count += 1
        if len(errors) < _MAX_PLANNING_FAILURES:
            errors.append(message[:500])

    replacement_items: list[tuple[str, str]] = []
    if not isinstance(replacements, dict):
        add_error("ImageReplacements must be a string-to-string mapping")
    else:
        for key, value in replacements.items():
            if not isinstance(key, str) or not key:
                add_error("ImageReplacements contains an empty or non-string key")
                continue
            if not isinstance(value, str):
                add_error(f"ImageReplacements value for {key!r} is not a string")
                continue
            replacement_items.append((key, value))

    if failure_count:
        raise ValueError(_planning_error_message(errors, failure_count))

    for filename in sorted(os.listdir(manifests_dir)):
        if not filename.endswith((".yaml", ".yml")):
            continue

        phase = "post-helm" if filename.startswith(_POST_HELM_PREFIX) else "base"
        if phase == "post-helm":
            skipped["base"].append(f"{filename}:deferred-to-post-helm")

        filepath = os.path.join(manifests_dir, filename)
        try:
            with open(filepath, encoding="utf-8") as manifest_file:
                content = manifest_file.read()
        except OSError as exc:
            add_error(f"{filename}: unable to read manifest: {exc}")
            continue

        for key, value in replacement_items:
            content = content.replace(key, value)

        unresolved = sorted(set(_UNRESOLVED_PLACEHOLDER_RE.findall(content)))
        if unresolved:
            skipped[phase].append(f"{filename}:unreplaced-placeholders")
            feature_gates[phase].update(unresolved)
            logger.info(
                "Planning excludes %s - unresolved feature placeholder(s): %s",
                filename,
                ", ".join(unresolved),
            )
            continue

        try:
            documents = list(yaml.safe_load_all(content))
        except yaml.YAMLError as exc:
            add_error(f"{filename}: invalid YAML: {exc}")
            continue

        for document_index, document in enumerate(documents, start=1):
            if document is None:
                continue
            location = f"{filename} document {document_index}"
            if not isinstance(document, dict):
                add_error(f"{location}: document must be a mapping")
                continue

            api_version = document.get("apiVersion")
            kind = document.get("kind")
            metadata = document.get("metadata")
            if not isinstance(api_version, str) or not api_version.strip():
                add_error(f"{location}: apiVersion must be a nonempty string")
                continue
            if not isinstance(kind, str) or not kind.strip():
                add_error(f"{location}: kind must be a nonempty string")
                continue
            api_version = api_version.strip()
            kind = kind.strip()
            if kind not in _SUPPORTED_MANIFEST_KINDS:
                add_error(f"{location}: unsupported kind {kind!r}")
                continue
            if not isinstance(metadata, dict):
                add_error(f"{location}: metadata must be a mapping")
                continue

            name = metadata.get("name")
            if not isinstance(name, str) or not name.strip():
                add_error(f"{location}: metadata.name must be a nonempty string")
                continue
            name = name.strip()

            if kind in _CLUSTER_SCOPED_KINDS:
                namespace = _CLUSTER_SCOPE
            else:
                namespace_value = metadata.get("namespace", "default")
                if not isinstance(namespace_value, str) or not namespace_value.strip():
                    add_error(
                        f"{location}: metadata.namespace must be a nonempty string when present"
                    )
                    continue
                namespace = namespace_value.strip()

            duplicate_key = (api_version, kind, namespace, name)
            previous = seen.get(duplicate_key)
            if previous is not None:
                add_error(
                    f"{location}: duplicate {api_version}/{kind}/{namespace}/{name}; "
                    f"first declared in {previous}"
                )
                continue
            seen[duplicate_key] = location

            phases[phase].append(
                {
                    "apiVersion": api_version,
                    "kind": kind,
                    "namespace": namespace,
                    "name": name,
                    "sourceFile": filename,
                    "phase": phase,
                    "document": document,
                }
            )

    # Cross-phase consistency: a hardened ServiceAccount and the token
    # projection that compensates for it must ship together. Runs over BOTH
    # planned phases, so the base pass fails before its first Kubernetes
    # mutation even when the violation lives in a post-Helm file.
    for message in _service_account_token_projection_errors(phases):
        add_error(message)

    if failure_count:
        raise ValueError(_planning_error_message(errors, failure_count))

    return {
        "phases": phases,
        "skipped": skipped,
        "featureGates": {
            phase: sorted(placeholders) for phase, placeholders in feature_gates.items()
        },
    }


def _hpa_owns_replicas(document: dict[str, Any]) -> bool:
    """Whether a Deployment manifest hands its replica count to an HPA."""
    metadata = document.get("metadata")
    annotations = metadata.get("annotations") if isinstance(metadata, dict) else None
    return (
        isinstance(annotations, dict)
        and annotations.get(_HPA_REPLICA_OWNERSHIP_ANNOTATION) == "true"
    )


def _generated_secret_keys(document: dict[str, Any]) -> list[str]:
    """The data keys a Secret manifest asks the applier to generate, if any.

    Read from the ``gco.io/generate-keys`` annotation (comma-separated). A
    manifest that lists a key AND ships a value for it is contradictory and
    fails planning-time-equivalent here, before any Kubernetes call.
    """
    metadata = document.get("metadata")
    annotations = metadata.get("annotations") if isinstance(metadata, dict) else None
    raw = (
        annotations.get(_GENERATE_SECRET_KEYS_ANNOTATION) if isinstance(annotations, dict) else None
    )
    if not isinstance(raw, str) or not raw.strip():
        return []
    keys = [part.strip() for part in raw.split(",") if part.strip()]
    shipped: set[str] = set()
    for field in ("data", "stringData"):
        values = document.get(field)
        if isinstance(values, dict):
            shipped.update(str(key) for key in values)
    conflicting = sorted(set(keys) & shipped)
    if conflicting:
        name = metadata.get("name") if isinstance(metadata, dict) else None
        raise ValueError(
            f"Secret {name!r} lists generated key(s) {conflicting} in "
            f"{_GENERATE_SECRET_KEYS_ANNOTATION} but also ships a value for them"
        )
    return keys


def _apply_generated_secret(
    v1: Any,
    document: dict[str, Any],
    namespace: str,
    name: str,
    generated_keys: list[str],
) -> None:
    """Create a Secret with fresh random values for its generated keys.

    When the Secret already exists only the generated keys it lacks are
    added, never replacing a value: the consumers (the Slurm accounting
    database and slurmdbd) hold the current one, and rotating it is an
    operator action, not a side effect of a redeploy. Values are URL-safe
    random strings of ``_GENERATED_SECRET_BYTES`` bytes of entropy and are
    never logged.
    """
    import secrets

    try:
        existing = v1.read_namespaced_secret(name, namespace)
    except ApiException as e:
        if e.status != 404:
            raise
        existing = None

    # The three log lines below carry a targeted `nosemgrep`: the
    # logger-credential-disclosure rule matches the word "Secret" in the
    # message, but only the Secret's namespace/name and a key *count* are
    # logged. The generated values go straight into the API call and are
    # never bound to a name this function could log.
    if existing is None:
        body = copy.deepcopy(document)
        string_data = body.setdefault("stringData", {})
        for key in generated_keys:
            string_data[key] = secrets.token_urlsafe(_GENERATED_SECRET_BYTES)
        v1.create_namespaced_secret(namespace, body=body)
        # nosemgrep: python-logger-credential-disclosure
        logger.info(
            "Generated %d key(s) for new Secret %s/%s", len(generated_keys), namespace, name
        )
        return

    present = set((getattr(existing, "data", None) or {}).keys())
    missing = [key for key in generated_keys if key not in present]
    if not missing:
        # nosemgrep: python-logger-credential-disclosure
        logger.info(
            "Secret %s/%s already carries its generated keys; left unchanged", namespace, name
        )
        return
    patch = {"stringData": {key: secrets.token_urlsafe(_GENERATED_SECRET_BYTES) for key in missing}}
    v1.patch_namespaced_secret(name, namespace, body=patch)
    # nosemgrep: python-logger-credential-disclosure
    logger.info("Added %d missing generated key(s) to Secret %s/%s", len(missing), namespace, name)


def _deployment_patch_body(document: dict[str, Any]) -> dict[str, Any]:
    """Copy a Deployment update without replicas when its HPA owns scale."""
    patch_body = copy.deepcopy(document)
    if not _hpa_owns_replicas(patch_body):
        return patch_body

    spec = patch_body.get("spec")
    if isinstance(spec, dict):
        spec.pop("replicas", None)
    return patch_body


def _private_key_never_rotates(document: dict[str, Any]) -> bool:
    """Whether a cert-manager Certificate keeps one private key for its whole life."""
    spec = document.get("spec")
    private_key = spec.get("privateKey") if isinstance(spec, dict) else None
    return isinstance(private_key, dict) and private_key.get("rotationPolicy") == "Never"


def _certificate_patch_body(document: dict[str, Any], live: object) -> dict[str, Any]:
    """Copy a never-rotating Certificate's update without a change of key algorithm or size.

    cert-manager cannot give such a Certificate a different key. It records
    CannotRegenerateKey, waits for user intervention and leaves the
    Certificate not Ready, which the validation pass then reports as a failed
    apply. The Certificate this guards is the CA, cert-manager/gco-internal-ca.
    A different CA key would also orphan every leaf the old key signed: each
    client trusts the ``ca.crt`` of its own leaf Secret, and cert-manager
    re-issues a leaf only when the leaf itself changes.

    The patch therefore carries the algorithm and size the live object has, and
    leaves out the one it does not have, so the merge keeps what is there. A
    cluster this release creates gets the manifest's key. An older cluster
    keeps its CA until ``gco upgrade`` builds a new cluster.
    """
    patch_body = copy.deepcopy(document)
    private_key = patch_body["spec"]["privateKey"]
    live_spec = live.get("spec") if isinstance(live, dict) else None
    live_key = live_spec.get("privateKey") if isinstance(live_spec, dict) else None
    if not isinstance(live_key, dict):
        live_key = {}
    wanted = {field: private_key.get(field) for field in ("algorithm", "size")}
    kept = {field: live_key.get(field) for field in wanted}
    for field, value in kept.items():
        if value is None:
            private_key.pop(field, None)
        else:
            private_key[field] = value
    if kept != wanted:
        metadata = document.get("metadata", {})
        logger.info(
            "Certificate %s/%s keeps its %s key; the manifest's %s is for a new cluster",
            metadata.get("namespace"),
            metadata.get("name"),
            kept,
            wanted,
        )
    return patch_body


def _api_error_detail(exc: ApiException) -> str:
    """Return the API server's own message for a failed call, as a log suffix.

    ``ApiException.reason`` is only the HTTP phrase ("Unprocessable Entity");
    the field-level cause ("spec.template.spec.containers[0].livenessProbe
    .tcpSocket: Forbidden: may not specify more than 1 handler type") is the
    ``message`` of the Status object in the response body. Without it a
    rejected manifest is a dead end in the convergence log. Returns "" when
    the body is absent or not a Status document.
    """
    body = getattr(exc, "body", None)
    if not body:
        return ""
    try:
        status = json.loads(body)
    except TypeError, ValueError:
        return ""
    message = status.get("message") if isinstance(status, dict) else None
    return f": {message}" if message else ""


def _patch_or_replace(
    api: Any,
    resource: str,
    name: str,
    namespace: str,
    document: dict[str, Any],
    *,
    patch_body: dict[str, Any] | None = None,
    keep_live_replicas: bool = False,
) -> None:
    """Strategic-merge-patch an existing object, replacing it when the merge is invalid.

    A strategic merge keeps every live field the manifest no longer sets. For
    fields that are mutually exclusive that produces an object the API server
    rejects with 422, so an older install can never be patched forward:

    - a container probe that moved from ``httpGet`` to ``exec`` (or, for the
      Slurm accounting MariaDB StatefulSet, from ``exec`` to ``tcpSocket``)
      ends up with both handlers ("may not specify more than 1 handler type");
    - a PodDisruptionBudget that moved from ``minAvailable`` to
      ``maxUnavailable`` ends up with both.

    On 422 the manifest is the whole desired state, so this replaces the object
    with it at the live ``resourceVersion`` (an optimistic-concurrency update,
    not a delete). An HPA-owned Deployment keeps its live replica count. A
    StatefulSet replace is still bound by the API server's immutability rules
    (``selector``, ``serviceName``, ``volumeClaimTemplates`` ...): a manifest
    that changes one of those fails loudly here, as it should.

    ``resource`` is the client method suffix, e.g. ``namespaced_deployment``
    for ``patch_/read_/replace_namespaced_deployment``.
    """
    try:
        getattr(api, f"patch_{resource}")(
            name, namespace, body=document if patch_body is None else patch_body
        )
        return
    except ApiException as exc:
        if exc.status != 422:
            raise
        patch_error = exc

    live = getattr(api, f"read_{resource}")(name, namespace)
    body = copy.deepcopy(document)
    metadata = body.setdefault("metadata", {})
    metadata["resourceVersion"] = live.metadata.resource_version
    if keep_live_replicas:
        live_replicas = getattr(getattr(live, "spec", None), "replicas", None)
        spec = body.setdefault("spec", {})
        if live_replicas is None:
            spec.pop("replicas", None)
        else:
            spec["replicas"] = live_replicas
    logger.warning(
        "Strategic merge of %s %s/%s was rejected (%s); replacing it with the manifest",
        resource,
        namespace,
        name,
        patch_error.reason,
    )
    getattr(api, f"replace_{resource}")(name, namespace, body=body)


# Exact resources owned by optional features. Keys include the apply phase so
# disabling one feature cannot delete similarly named or unrelated resources.
# Tuples are (apiVersion, kind, namespace-or-None, name); order is deliberate
# for dependent resources such as FSx claims before volumes before the class.
# post-helm-slurm-observability.yaml carries both the Slurm and the
# observability gate, so it applies only when both are on and is pruned when
# either is turned off: the same identities appear under both inventory keys.
_SLURM_OBSERVABILITY_RESOURCES: tuple[tuple[str, str, str | None, str], ...] = (
    ("v1", "ConfigMap", "monitoring", "gco-dashboard-slurm"),
    ("monitoring.coreos.com/v1", "PrometheusRule", "monitoring", "gco-slurm-alerts"),
)
# Likewise for the AWS PCS controller scrape (post-helm-pcs-observability.yaml):
# gated on the managed cluster's metrics toggle and on observability.
_PCS_OBSERVABILITY_RESOURCES: tuple[tuple[str, str, str | None, str], ...] = (
    ("monitoring.coreos.com/v1alpha1", "ScrapeConfig", "monitoring", "gco-pcs-slurm-controller"),
    ("v1", "ConfigMap", "monitoring", "gco-dashboard-pcs"),
    ("monitoring.coreos.com/v1", "PrometheusRule", "monitoring", "gco-pcs-alerts"),
)

# SageMaker HyperPod's Kueue topology (post-helm-kueue-hyperpod-queue.yaml):
# gated on {{KUEUE_ENABLED}} and {{HYPERPOD_ENABLED}} both, so it sits under
# both prune keys. Queue objects first (a LocalQueue references its
# ClusterQueue, which references the flavor).
_HYPERPOD_QUEUE_RESOURCES: tuple[tuple[str, str, str | None, str], ...] = (
    ("kueue.x-k8s.io/v1beta2", "LocalQueue", "gco-jobs", "gco-hyperpod"),
    ("kueue.x-k8s.io/v1beta2", "ClusterQueue", None, "gco-hyperpod-queue"),
    ("kueue.x-k8s.io/v1beta2", "ResourceFlavor", None, "gco-hyperpod-flavor"),
)

_FEATURE_RESOURCE_INVENTORY: dict[
    tuple[str, bool], tuple[tuple[str, str, str | None, str], ...]
] = {
    ("{{FSX_FILE_SYSTEM_ID}}", False): (
        ("v1", "PersistentVolumeClaim", "default", "gco-fsx-storage"),
        ("v1", "PersistentVolumeClaim", "gco-jobs", "gco-fsx-storage"),
        ("v1", "PersistentVolumeClaim", "gco-system", "gco-fsx-storage"),
        ("v1", "PersistentVolume", None, "gco-fsx-pv-default"),
        ("v1", "PersistentVolume", None, "gco-fsx-pv-jobs"),
        ("v1", "PersistentVolume", None, "gco-fsx-pv-system"),
        ("storage.k8s.io/v1", "StorageClass", None, "fsx-sc"),
    ),
    ("{{VALKEY_ENDPOINT}}", False): (("v1", "ConfigMap", "gco-jobs", "gco-valkey"),),
    ("{{REGIONAL_PERSISTENT_BUCKET}}", False): (
        ("v1", "ConfigMap", "gco-jobs", "gco-regional-persistent-bucket"),
    ),
    ("{{AURORA_PGVECTOR_ENDPOINT}}", False): (
        ("v1", "ConfigMap", "gco-jobs", "gco-aurora-pgvector"),
    ),
    ("{{VECTOR_STORE_TABLE_NAME}}", False): tuple(
        ("v1", "ConfigMap", namespace, "gco-vector-store")
        for namespace in ("gco-system", "gco-jobs", "gco-inference")
    ),
    ("{{CLUSTER_OBSERVABILITY_ENABLED}}", False): (
        ("apps/v1", "DaemonSet", "kube-system", "dcgm-exporter"),
        ("v1", "Service", "kube-system", "dcgm-exporter"),
        ("v1", "ConfigMap", "kube-system", "dcgm-device-counters"),
        ("storage.k8s.io/v1", "StorageClass", None, "gco-observability-gp3"),
    ),
    ("{{CLUSTER_OBSERVABILITY_ENABLED}}", True): (
        ("batch/v1", "CronJob", "monitoring", "gco-grafana-admin-password-rotation"),
        ("v1", "ConfigMap", "monitoring", "gco-dashboard-gpu"),
        ("v1", "ConfigMap", "monitoring", "gco-dashboard-schedulers"),
        ("v1", "ConfigMap", "monitoring", "gco-dashboard-keda"),
        ("v1", "ConfigMap", "monitoring", "gco-dashboard-services"),
        (
            "rbac.authorization.k8s.io/v1",
            "ClusterRoleBinding",
            None,
            "gco-prometheus-kueue-metrics",
        ),
        *tuple(
            ("monitoring.coreos.com/v1", "ServiceMonitor", "monitoring", name)
            for name in (
                "gco-keda",
                "gco-volcano",
                "gco-kueue",
                "gco-kuberay",
                "gco-yunikorn",
                "gco-dcgm-exporter",
                "gco-slurm-controller",
            )
        ),
        *_SLURM_OBSERVABILITY_RESOURCES,
        *_PCS_OBSERVABILITY_RESOURCES,
        *tuple(
            ("monitoring.coreos.com/v1", "PodMonitor", "monitoring", name)
            for name in (
                "gco-health-monitor",
                "gco-manifest-processor",
                "gco-inference-proxy",
                "gco-inference-monitor",
            )
        ),
        # The monitoring half of the internal PKI
        # (post-helm-monitoring-tls.yaml). Each Certificate goes before its
        # Secret: cert-manager does not delete a Secret with its Certificate,
        # and a disabled feature must not leave key material behind; deleted
        # in this order, nothing re-issues it.
        ("v1", "Service", "monitoring", "grafana-tls"),
        ("cert-manager.io/v1", "Certificate", "monitoring", "grafana-tls"),
        ("v1", "Secret", "monitoring", "grafana-tls"),
        ("cert-manager.io/v1", "Certificate", "monitoring", "gco-monitoring-trust"),
        ("v1", "Secret", "monitoring", "gco-monitoring-trust"),
        ("rbac.authorization.k8s.io/v1", "RoleBinding", "monitoring", "gco-grafana-rotator"),
        ("rbac.authorization.k8s.io/v1", "Role", "monitoring", "gco-grafana-rotator"),
        ("v1", "ServiceAccount", "monitoring", "gco-grafana-rotator"),
    ),
    ("{{QUEUE_PROCESSOR_IMAGE}}", True): (
        ("keda.sh/v1alpha1", "ScaledJob", "gco-system", "sqs-queue-processor"),
    ),
    # Optional manifest-processor CPU autoscaler (cdk.json
    # manifest_processor.autoscaling.enabled). Turning it off must also remove
    # the HPA, otherwise the last scale value would keep fighting the
    # Deployment's re-asserted replicas.
    ("{{MP_HPA_ENABLED}}", False): (
        ("autoscaling/v2", "HorizontalPodAutoscaler", "gco-system", "manifest-processor-hpa"),
    ),
    ("{{KUEUE_ENABLED}}", True): (
        # Deletion order matters: the LocalQueue references the ClusterQueue,
        # which references the ResourceFlavor.
        ("kueue.x-k8s.io/v1beta2", "LocalQueue", "gco-jobs", "gco-default"),
        ("kueue.x-k8s.io/v1beta2", "ClusterQueue", None, "gco-cluster-queue"),
        ("kueue.x-k8s.io/v1beta2", "ResourceFlavor", None, "gco-default-flavor"),
        *_HYPERPOD_QUEUE_RESOURCES,
    ),
    # Slurm (cdk.json helm.slurm). The base pass owns the gp3 StorageClass the
    # controller's state volume and the accounting database bind to; the
    # post-Helm pass owns the NetworkPolicies, the GCO API's Slurm credential,
    # the metrics ServiceMonitor and the observability objects
    # (28-storage-slurm-gp3.yaml, post-helm-slurm-network.yaml,
    # post-helm-slurm-api-access.yaml, post-helm-slurm-observability.yaml).
    ("{{SLURM_ENABLED}}", False): (("storage.k8s.io/v1", "StorageClass", None, "gco-slurm-gp3"),),
    ("{{SLURM_ENABLED}}", True): (
        # The API's credential first: the binding before the role it names,
        # then the Token. The Secret the operator minted from the Token is
        # owned by the chart's JWT key Secret rather than by the Token, so it
        # is listed here explicitly instead of relying on garbage collection.
        (
            "rbac.authorization.k8s.io/v1",
            "RoleBinding",
            "gco-jobs",
            "gco-manifest-processor-slurm-token",
        ),
        ("rbac.authorization.k8s.io/v1", "Role", "gco-jobs", "gco-manifest-processor-slurm-token"),
        ("slinky.slurm.net/v1beta1", "Token", "gco-jobs", "slinky-slurm-token-gco-api"),
        ("v1", "Secret", "gco-jobs", "slinky-slurm-token-gco-api"),
        ("slinky.slurm.net/v1beta1", "Token", "gco-jobs", "slinky-slurm-token-client"),
        ("v1", "Secret", "gco-jobs", "slinky-slurm-client-token"),
        ("networking.k8s.io/v1", "NetworkPolicy", "gco-jobs", "allow-slurm-cluster-internal"),
        ("networking.k8s.io/v1", "NetworkPolicy", "gco-jobs", "allow-slurm-client-to-restapi"),
        ("networking.k8s.io/v1", "NetworkPolicy", "gco-jobs", "allow-slurm-client-egress"),
        ("networking.k8s.io/v1", "NetworkPolicy", "gco-jobs", "allow-slurm-operator-to-restapi"),
        (
            "networking.k8s.io/v1",
            "NetworkPolicy",
            "gco-jobs",
            "allow-prometheus-to-slurm-controller",
        ),
        (
            "networking.k8s.io/v1",
            "NetworkPolicy",
            "gco-jobs",
            "allow-manifest-processor-to-slurm-restapi",
        ),
        (
            "networking.k8s.io/v1",
            "NetworkPolicy",
            "gco-system",
            "allow-manifest-processor-to-slurm-restapi",
        ),
        *_SLURM_OBSERVABILITY_RESOURCES,
    ),
    # AWS PCS (cdk.json pcs): the API pod's egress to the PCS controller's
    # slurmrestd (post-helm-pcs-network.yaml). The cluster itself is an AWS
    # resource the regional stack owns, not a manifest.
    # SageMaker HyperPod (10-hyperpod-rbac.yaml, 51-hyperpod-health-monitoring-
    # agent.yaml): the agent DaemonSets first, then each identity's binding,
    # role and ServiceAccount, the fixed-name namespace last.
    ("{{HYPERPOD_ENABLED}}", False): (
        ("apps/v1", "DaemonSet", "aws-hyperpod", "health-monitoring-agent"),
        ("apps/v1", "DaemonSet", "aws-hyperpod", "health-monitoring-agent-non-nvidia"),
        ("apps/v1", "DaemonSet", "aws-hyperpod", "health-monitoring-agent-non-accelerated"),
        ("rbac.authorization.k8s.io/v1", "ClusterRoleBinding", None, "health-monitoring-agent"),
        ("rbac.authorization.k8s.io/v1", "ClusterRole", None, "health-monitoring-agent"),
        ("v1", "ServiceAccount", "aws-hyperpod", "health-monitoring-agent"),
        (
            "rbac.authorization.k8s.io/v1",
            "ClusterRoleBinding",
            None,
            "deep-health-check-service-account-role-binding",
        ),
        (
            "rbac.authorization.k8s.io/v1",
            "ClusterRole",
            None,
            "deep-health-check-service-account-role",
        ),
        ("v1", "ServiceAccount", "aws-hyperpod", "deep-health-check-service-account"),
        ("rbac.authorization.k8s.io/v1", "ClusterRoleBinding", None, "job-auto-restart"),
        ("rbac.authorization.k8s.io/v1", "ClusterRole", None, "job-auto-restart"),
        ("v1", "ServiceAccount", "aws-hyperpod", "job-auto-restart"),
        ("v1", "Namespace", None, "aws-hyperpod"),
    ),
    ("{{HYPERPOD_ENABLED}}", True): _HYPERPOD_QUEUE_RESOURCES,
    ("{{PCS_ENABLED}}", True): (
        (
            "networking.k8s.io/v1",
            "NetworkPolicy",
            "gco-system",
            "allow-manifest-processor-to-pcs-restapi",
        ),
    ),
    # The managed PCS cluster's metrics (pcs.managed.metrics.enabled,
    # post-helm-pcs-observability.yaml): the static-target scrape of its
    # controller, the dashboard and the alerts. The file carries the
    # observability gate too, so the same identities sit under that key.
    ("{{PCS_METRICS_ENABLED}}", True): _PCS_OBSERVABILITY_RESOURCES,
    # The in-cluster accounting database (29-slurm-accounting-db.yaml, base
    # pass so MariaDB is up before the Slinky chart starts slurmdbd and
    # slurmctld, whose first boot refuses to run without the dbd) and its
    # backup CronJob (post-helm-slurm-accounting-backup.yaml), each on its own
    # gate so an external database or backups-off keeps the rest. The
    # StatefulSet's persistentVolumeClaimRetentionPolicy deletes the data
    # claim with it: the nightly dumps in the regional bucket are the record,
    # exactly as the MLflow claim below is pruned while its artifacts stay in
    # S3. The password Secret is generated in-cluster by the applier
    # (gco.io/generate-keys) and goes with the database.
    ("{{SLURM_ACCOUNTING_DB_ENABLED}}", False): (
        ("apps/v1", "StatefulSet", "gco-jobs", "slinky-slurm-mariadb"),
        ("v1", "Service", "gco-jobs", "slinky-slurm-mariadb"),
        ("v1", "Secret", "gco-jobs", "slinky-slurm-mariadb"),
    ),
    ("{{SLURM_ACCOUNTING_BACKUP_ENABLED}}", True): (
        ("batch/v1", "CronJob", "gco-jobs", "slinky-slurm-accounting-backup"),
    ),
    ("{{KUBEFLOW_TRAINER_ENABLED}}", True): (
        ("trainer.kubeflow.org/v1alpha1", "ClusterTrainingRuntime", None, "torch-distributed"),
    ),
    ("{{MLFLOW_ENABLED}}", True): (
        # The claim is created BY THE CHART (storage.enabled), not by a
        # shipped manifest — it appears here because helm uninstall never
        # deletes chart PVCs, so disabling the feature would otherwise leak
        # the volume forever. Deliberately destructive on disable: the claim
        # holds the tracking server's SQLite run METADATA. Run artifacts
        # live in S3 (untouched).
        ("v1", "PersistentVolumeClaim", "monitoring", "mlflow"),
        ("networking.k8s.io/v1", "NetworkPolicy", "gco-jobs", "allow-mlflow-clients"),
        # The server's own network posture; GCO owns it because the chart's
        # policy drops kubelet probes (post-helm-mlflow-network.yaml).
        ("networking.k8s.io/v1", "NetworkPolicy", "monitoring", "mlflow-server"),
        # The HTTPS front door and its trust (post-helm-mlflow-tls.yaml). Each
        # Certificate goes before its Secret, as for the observability leaves.
        # The Bundle goes before the ConfigMap trust-manager writes from it,
        # so nothing rewrites the ConfigMap once it is deleted; the Bundle
        # owns it, but pruning it here does not wait on garbage collection.
        # helm uninstall keeps the Bundle CRD, so the Bundle delete resolves.
        ("v1", "Service", "monitoring", "mlflow-tls"),
        ("cert-manager.io/v1", "Certificate", "monitoring", "mlflow-tls"),
        ("v1", "Secret", "monitoring", "mlflow-tls"),
        ("trust.cert-manager.io/v1alpha1", "Bundle", None, "gco-internal-ca"),
        ("v1", "ConfigMap", "gco-jobs", "gco-internal-ca"),
        ("cert-manager.io/v1", "Certificate", "trust-manager", "gco-internal-ca-source"),
        ("v1", "Secret", "trust-manager", "gco-internal-ca-source"),
    ),
    ("{{COST_MONITORING_ENABLED}}", False): (
        ("apps/v1", "Deployment", "gco-system", "cost-monitor"),
        ("v1", "Service", "gco-system", "cost-monitor"),
        ("v1", "ServiceAccount", "gco-system", "gco-cost-monitor-sa"),
        (
            "networking.k8s.io/v1",
            "NetworkPolicy",
            "gco-system",
            "allow-manifest-processor-to-cost-monitor-ingress",
        ),
        (
            "networking.k8s.io/v1",
            "NetworkPolicy",
            "gco-system",
            "allow-cost-monitor-to-opencost",
        ),
        (
            "networking.k8s.io/v1",
            "NetworkPolicy",
            "gco-system",
            "allow-manifest-processor-to-cost-monitor-egress",
        ),
    ),
    ("{{COST_MONITORING_ENABLED}}", True): (
        ("v1", "ConfigMap", "monitoring", "gco-dashboard-cost"),
        # post-helm-cost-monitoring-tls.yaml; each Certificate before its
        # Secret, as for the observability leaves above.
        ("v1", "Service", "monitoring", "opencost-tls"),
        ("cert-manager.io/v1", "Certificate", "monitoring", "opencost-tls"),
        ("v1", "Secret", "monitoring", "opencost-tls"),
        ("cert-manager.io/v1", "Certificate", "gco-system", "cost-monitor-tls"),
        ("v1", "Secret", "gco-system", "cost-monitor-tls"),
    ),
    # Self-managed Argo CD (cdk.json helm.argocd; post-helm-argocd-access.yaml).
    # Bindings before the roles they reference. The AppProject is normally
    # gone already: the helm installer deletes every argoproj.io object in
    # argocd before it uninstalls the chart (the CRDs stay, so this delete is a
    # clean no-op).
    ("{{ARGOCD_ENABLED}}", True): (
        ("rbac.authorization.k8s.io/v1", "RoleBinding", "gco-jobs", "gco-argocd-deploy"),
        ("rbac.authorization.k8s.io/v1", "Role", "gco-jobs", "gco-argocd-deploy"),
        ("rbac.authorization.k8s.io/v1", "RoleBinding", "gco-inference", "gco-argocd-deploy"),
        ("rbac.authorization.k8s.io/v1", "Role", "gco-inference", "gco-argocd-deploy"),
        ("rbac.authorization.k8s.io/v1", "RoleBinding", "gco-jobs", "gco-argocd-read"),
        ("rbac.authorization.k8s.io/v1", "Role", "gco-jobs", "gco-argocd-read"),
        ("rbac.authorization.k8s.io/v1", "RoleBinding", "gco-inference", "gco-argocd-read"),
        ("rbac.authorization.k8s.io/v1", "Role", "gco-inference", "gco-argocd-read"),
        ("argoproj.io/v1alpha1", "AppProject", "argocd", "gco-tenants"),
    ),
    # post-helm-argocd-gitops.yaml: the GitOps hand-off (helm.argocd.gitops).
    # The Application carries no resources-finalizer, so deleting it detaches
    # the tenant workloads from Git instead of deleting them.
    ("{{ARGOCD_GITOPS_REPO_URL}}", True): (
        ("argoproj.io/v1alpha1", "Application", "argocd", "gco-gitops-root"),
    ),
    # Self-managed Crossplane (cdk.json helm.crossplane; post-helm-crossplane.yaml).
    # Bindings before the roles they reference; the Function (and with it
    # the function's Deployment) goes last. As with Argo CD, the helm
    # installer has normally deleted every pkg.crossplane.io object already.
    ("{{CROSSPLANE_ENABLED}}", True): (
        ("rbac.authorization.k8s.io/v1", "ClusterRoleBinding", None, "gco-crossview-read"),
        ("rbac.authorization.k8s.io/v1", "ClusterRole", None, "gco-crossview-read"),
        (
            "rbac.authorization.k8s.io/v1",
            "ClusterRoleBinding",
            None,
            "gco-crossview-crossplane-view",
        ),
        ("rbac.authorization.k8s.io/v1", "RoleBinding", "gco-jobs", "gco-crossplane-compose"),
        ("rbac.authorization.k8s.io/v1", "Role", "gco-jobs", "gco-crossplane-compose"),
        ("rbac.authorization.k8s.io/v1", "RoleBinding", "gco-inference", "gco-crossplane-compose"),
        ("rbac.authorization.k8s.io/v1", "Role", "gco-inference", "gco-crossplane-compose"),
        ("rbac.authorization.k8s.io/v1", "ClusterRole", None, "gco-crossplane-read"),
        ("pkg.crossplane.io/v1", "Function", None, "crossplane-contrib-function-go-templating"),
    ),
    # kro EKS Capability tenant RBAC (cdk.json eks_capabilities.kro;
    # 07-kro-tenant-access.yaml). Bindings before the roles they reference.
    ("{{KRO_CAPABILITY_USERNAME}}", False): (
        ("rbac.authorization.k8s.io/v1", "ClusterRoleBinding", None, "gco-kro-read"),
        ("rbac.authorization.k8s.io/v1", "ClusterRole", None, "gco-kro-read"),
        ("rbac.authorization.k8s.io/v1", "RoleBinding", "gco-jobs", "gco-kro-compose"),
        ("rbac.authorization.k8s.io/v1", "Role", "gco-jobs", "gco-kro-compose"),
        ("rbac.authorization.k8s.io/v1", "RoleBinding", "gco-inference", "gco-kro-compose"),
        ("rbac.authorization.k8s.io/v1", "Role", "gco-inference", "gco-kro-compose"),
    ),
}


# Resources GCO shipped in earlier releases that no longer appear in the
# manifest set. The base apply pass deletes them exactly (missing = no-op) so
# upgraded clusters do not keep orphaned objects running forever.
#
# nvidia-device-plugin-daemonset: GCO runs exclusively on EKS Auto Mode, which
# ships its own NVIDIA device plugin built into the node ("runs automatically
# and isn't visible as a daemon set" — the EKS auto-accelerated guide). The
# community plugin GCO used to ship can never start on Auto Mode GPU nodes:
# the runtime only injects the NVIDIA driver libraries for containers that
# request them, so the plugin crash-loops with NVML ERROR_LIBRARY_NOT_FOUND
# and permanently fails DaemonSet convergence (observed live the moment the
# Slurm NodeSet provisioned the first GPU nodes). The built-in plugin
# advertises nvidia.com/gpu on its own.
#
# allow-vpc-endpoint-egress / allow-ray-cluster-internal (gco-jobs): the
# pre-v7.7 job-namespace model — HTTPS only to the VPC's own CIDR (there were
# never VPC endpoints for that traffic to reach, so enforced it cut jobs off
# from every AWS API) and a Ray-only peer rule. 03-network-policies.yaml now
# ships allow-https-egress + allow-vpc-egress + allow-same-namespace, which
# strictly contain both. NetworkPolicies union, so the leftovers would allow
# nothing new — they are swept so the live policy set stays exactly the
# shipped, documented one.
#
# gco-api-selfsigned (gco-system): the namespaced selfSigned Issuer that signed
# each API workload leaf as its own root before the internal CA existed. The
# leaves now name the gco-internal-ca ClusterIssuer
# (post-helm-api-workload-certificates.yaml). Deleting the Issuer in the base
# pass, before the post-Helm pass re-points them, is safe: a Certificate whose
# issuer is briefly missing keeps its Secret, stays Ready while that Secret is
# valid, and is re-issued by the new issuer as soon as its issuerRef changes.
# On a fresh cluster the cert-manager CRDs do not exist yet in the base pass,
# which the sweep treats as already absent.
#
# gco-ingress (gco-system), IngressClass alb, IngressClassParams alb: the ALB
# entry point of v0.1.0 through v4.1.0 (10-ingressclass.yaml, 11-ingress.yaml),
# an internet-facing EKS Auto Mode ALB in the `gco` group routing to the API
# Services on port 80. v5.0.0 replaced it with the Gateway API entry point
# (post-helm-gateway.yaml) and the Services now publish only 443, so on a
# cluster updated in place the old ALB stays up with no valid backend. Deleting
# the Ingress lets EKS Auto Mode delete that load balancer. The order is the
# one the EKS Auto Mode guide gives for removing an ALB: the Ingress, then the
# IngressClass it names, then the IngressClassParams the class references.
# IngressClassParams is an EKS Auto Mode API; where it does not exist the
# sweep treats the object as already absent.
_LEGACY_REMOVED_RESOURCES: tuple[tuple[str, str, str | None, str], ...] = (
    ("apps/v1", "DaemonSet", "kube-system", "nvidia-device-plugin-daemonset"),
    ("networking.k8s.io/v1", "NetworkPolicy", "gco-jobs", "allow-vpc-endpoint-egress"),
    ("networking.k8s.io/v1", "NetworkPolicy", "gco-jobs", "allow-ray-cluster-internal"),
    ("cert-manager.io/v1", "Issuer", "gco-system", "gco-api-selfsigned"),
    # The Valkey and Aurora connection ConfigMaps releases up to v8.23.0 also
    # published where no egress rule reaches either endpoint
    # (23-storage-valkey.yaml, 24-storage-aurora-pgvector.yaml).
    *(
        ("v1", "ConfigMap", namespace, name)
        for namespace in ("gco-system", "gco-inference")
        for name in ("gco-valkey", "gco-aurora-pgvector")
    ),
    ("networking.k8s.io/v1", "Ingress", "gco-system", "gco-ingress"),
    ("networking.k8s.io/v1", "IngressClass", None, "alb"),
    ("eks.amazonaws.com/v1", "IngressClassParams", None, "alb"),
)


def _delete_exact_resources(
    targets: tuple[tuple[str, str, str | None, str], ...],
    context: str,
) -> dict[str, list[str]]:
    """Delete an exact list of (apiVersion, kind, namespace, name) resources.

    Missing resources and missing CRDs/API resource types are successful no-ops.
    Every other error is returned so convergence fails instead of silently
    leaving stale resources running.
    """
    result: dict[str, list[str]] = {"pruned": [], "failed": []}
    if not targets:
        return result

    dynamic_client = dynamic.DynamicClient(_api_client())
    delete_options = client.V1DeleteOptions(propagation_policy="Background")
    for api_version, kind, namespace, name in targets:
        identifier = f"{api_version}/{kind}/{namespace or '<cluster>'}/{name}"
        try:
            resource = dynamic_client.resources.get(api_version=api_version, kind=kind)
            kwargs: dict[str, Any] = {"name": name, "body": delete_options}
            if namespace is not None:
                kwargs["namespace"] = namespace
            resource.delete(**kwargs)
            result["pruned"].append(identifier)
            logger.info("Pruned %s resource %s", context, identifier)
        except ResourceNotFoundError, NotFoundError:
            logger.info("%s resource already absent: %s", context, identifier)
        except ApiException as exc:
            if exc.status == 404:
                logger.info("%s resource already absent: %s", context, identifier)
            else:
                failure = f"{identifier}:{exc.status}:{exc.reason}"
                result["failed"].append(failure)
                logger.error("Failed pruning %s resource %s", context, failure)
        except Exception as exc:
            if getattr(exc, "status", None) == 404:
                logger.info("%s resource already absent: %s", context, identifier)
            else:
                failure = f"{identifier}:{exc}"
                result["failed"].append(failure)
                logger.error("Failed pruning %s resource %s", context, failure)

    return result


def _prune_disabled_feature(placeholder: str, post_helm: bool) -> dict[str, list[str]]:
    """Delete only the exact resources managed by a disabled optional feature."""
    return _delete_exact_resources(
        _FEATURE_RESOURCE_INVENTORY.get((placeholder, post_helm), ()),
        "disabled-feature",
    )


def _prune_legacy_removed_resources() -> dict[str, list[str]]:
    """Delete resources shipped by earlier GCO releases and since removed."""
    return _delete_exact_resources(_LEGACY_REMOVED_RESOURCES, "legacy-removed")


# ---------------------------------------------------------------------------
# Local Zone drain (the LocalZoneDrain-<zone> custom resources)
# ---------------------------------------------------------------------------

#: The label on each Local Zone's NodeClass and NodePools, valued with the
#: zone (gco.local_zones.LOCAL_ZONE_LABEL; tests/test_local_zones_applier.py
#: keeps the two equal, as this package carries no gco modules).
LOCAL_ZONE_LABEL = "gco.aws/local-zone"

#: How long a drain waits for the zone's nodes to go before it lets
#: CloudFormation delete the subnet anyway (inside the 15-minute Lambda limit).
LOCAL_ZONE_DRAIN_TIMEOUT_SECONDS = 600
LOCAL_ZONE_DRAIN_POLL_SECONDS = 10


def _cluster_objects(custom_api: Any, group: str, plural: str, selector: str) -> list[str]:
    """Names of the cluster-scoped custom objects matching ``selector`` (none without the CRD)."""
    try:
        listing = custom_api.list_cluster_custom_object(
            group, "v1", plural, label_selector=selector
        )
    except ApiException as exc:
        if exc.status == 404:
            return []
        raise
    return [
        str(item["metadata"]["name"])
        for item in listing.get("items", [])
        if isinstance(item, dict) and isinstance(item.get("metadata"), dict)
    ]


def _delete_cluster_objects(custom_api: Any, group: str, plural: str, names: list[str]) -> None:
    for name in names:
        try:
            custom_api.delete_cluster_custom_object(group, "v1", plural, name)
        except ApiException as exc:
            if exc.status != 404:
                raise
        logger.info("Deleted %s %s", plural, name)


def drain_local_zone(
    cluster_name: str,
    region: str,
    zone: str,
    *,
    timeout_seconds: float = LOCAL_ZONE_DRAIN_TIMEOUT_SECONDS,
    poll_seconds: float = LOCAL_ZONE_DRAIN_POLL_SECONDS,
) -> dict[str, list[str]]:
    """Delete a Local Zone's NodePools, wait for their nodes, then delete its NodeClass.

    Deleting a NodePool makes Auto Mode drain and terminate its nodes; the
    wait ends when no NodeClaim of the pools is left or after
    ``timeout_seconds``, whichever comes first. Returns the pools and
    NodeClasses deleted and the NodeClaims still present at the end.
    """
    configure_k8s_client(cluster_name, region)
    custom_api = client.CustomObjectsApi()
    selector = f"{LOCAL_ZONE_LABEL}={zone},app.kubernetes.io/part-of=gco"
    pools = _cluster_objects(custom_api, "karpenter.sh", "nodepools", selector)
    _delete_cluster_objects(custom_api, "karpenter.sh", "nodepools", pools)
    remaining: list[str] = []
    if pools:
        deadline = time.monotonic() + timeout_seconds
        claim_selector = f"karpenter.sh/nodepool in ({','.join(sorted(pools))})"
        while True:
            remaining = _cluster_objects(custom_api, "karpenter.sh", "nodeclaims", claim_selector)
            if not remaining or time.monotonic() >= deadline:
                break
            time.sleep(poll_seconds)
    if remaining:
        logger.warning(
            "Local Zone %s still has NodeClaims after %ss: %s", zone, timeout_seconds, remaining
        )
    node_classes = _cluster_objects(custom_api, "eks.amazonaws.com", "nodeclasses", selector)
    _delete_cluster_objects(custom_api, "eks.amazonaws.com", "nodeclasses", node_classes)
    return {"NodePools": pools, "NodeClasses": node_classes, "RemainingNodeClaims": remaining}


# ---------------------------------------------------------------------------
# Tunables
# ---------------------------------------------------------------------------

# Maximum time to wait for a PersistentVolume or PersistentVolumeClaim to
# disappear after we issue a delete. Needed when we're recreating a PV
# whose ``volumeHandle`` changed (FSx/EFS ID rotated) or reconciling a
# Lost PVC whose backing PV was just recreated. If you see this wait
# consistently timing out, check for stuck finalizers (the handler
# already clears the standard ``pv-protection`` / ``pvc-protection``
# finalizers) or for an AWS control-plane issue on the underlying
# volume. Raising the value is safe — it only blocks the re-create path,
# not steady-state applies.
PV_PVC_DELETE_WAIT_SECONDS = 30

# Interval between PV/PVC existence polls during the delete wait.
PV_PVC_DELETE_POLL_INTERVAL_SECONDS = 1


def get_eks_client() -> Any:
    """Get EKS client with lazy initialization."""
    global _eks_client
    if _eks_client is None:
        _eks_client = boto3.client("eks")
    return _eks_client


def send_response(
    event: dict[str, Any],
    context: Any,
    response_status: str,
    response_data: dict[str, Any],
    physical_resource_id: str,
    reason: str | None = None,
) -> None:
    """Send response to CloudFormation."""
    response_body = {
        "Status": response_status,
        "Reason": reason or f"See CloudWatch Log Stream: {context.log_stream_name}",
        "PhysicalResourceId": physical_resource_id,
        "StackId": event["StackId"],
        "RequestId": event["RequestId"],
        "LogicalResourceId": event["LogicalResourceId"],
        "Data": response_data,
    }

    logger.info(f"Sending response: {json.dumps(response_data)}")

    # Timeout is for the CFN response callback (HTTP PUT to S3 presigned URL),
    # not for manifest application. K8s API calls have their own timeouts.
    http = urllib3.PoolManager()
    try:
        http.request(
            "PUT",
            event["ResponseURL"],
            body=json.dumps(response_body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            timeout=10.0,
        )
    except Exception as e:
        logger.error(f"Failed to send response: {e}")


def get_eks_token(cluster_name: str, region: str) -> str:
    """Return an EKS bearer token for ``cluster_name`` in ``region``.

    ``eks_bearer_token.py`` (a copy of ``gco/eks_bearer_token.py``) signs it
    with an STS client for the Region, created from a fresh session.
    """
    return eks_bearer_token(boto3.Session().client("sts", region_name=region), cluster_name)


#: (connect, read) seconds for every Kubernetes API call that does not set its
#: own ``_request_timeout``, the 30-second request bound the helm installer's
#: kubectl calls use. Without one the client passes urllib3 ``timeout=None``,
#: and urllib3 applies it to the socket (``settimeout(None)`` overrides
#: ``socket.setdefaulttimeout``), so a call could block forever: one stalled
#: API-server connection held the invocation until Lambda's 15-minute limit,
#: and the 5-minute gateway teardown task, which has no retry, failed with it.
_K8S_REQUEST_TIMEOUT_SECONDS = (10.0, 30.0)


class _BoundedApiClient(client.ApiClient):
    """An ApiClient whose calls default to ``_K8S_REQUEST_TIMEOUT_SECONDS``.

    Every typed API method and the dynamic client, discovery included, send
    their requests through ``call_api``.
    """

    def call_api(
        self,
        method: Any,
        url: Any,
        header_params: Any = None,
        body: Any = None,
        post_params: Any = None,
        _request_timeout: Any = None,
    ) -> Any:
        return super().call_api(
            method,
            url,
            header_params,
            body,
            post_params,
            _request_timeout=(
                _K8S_REQUEST_TIMEOUT_SECONDS if _request_timeout is None else _request_timeout
            ),
        )


def _api_client() -> client.ApiClient:
    """The ApiClient ``configure_k8s_client`` installed, or a new bounded one.

    ``ApiClient.get_default`` makes a plain, unbounded client when none is
    installed, as for a caller that loaded a kubeconfig itself (the kind CI
    jobs that call ``_delete_exact_resources``).
    """
    installed = client.ApiClient.get_default()
    return installed if isinstance(installed, _BoundedApiClient) else _BoundedApiClient()


def configure_k8s_client(cluster_name: str, region: str) -> None:
    """Configure Kubernetes client for EKS cluster."""
    eks = get_eks_client()

    # Get cluster info
    cluster_info = eks.describe_cluster(name=cluster_name)
    cluster = cluster_info["cluster"]

    # Configure Kubernetes client
    configuration = client.Configuration()
    configuration.host = cluster["endpoint"]
    configuration.verify_ssl = True

    # The invocation's calls are sequential, so one connection serves them.
    # urllib3 retries a call that cannot connect, and an idempotent one whose
    # read fails or times out (_K8S_REQUEST_TIMEOUT_SECONDS), up to three times.
    configuration.connection_pool_maxsize = 1
    configuration.retries = 3

    # Decode and write CA certificate to temp file using secure method
    ca_cert = base64.b64decode(cluster["certificateAuthority"]["data"])
    import tempfile

    fd, ca_cert_path = tempfile.mkstemp(suffix=".crt")
    try:
        with os.fdopen(fd, "wb") as ca_file:
            ca_file.write(ca_cert)
            ca_file.flush()
        configuration.ssl_ca_cert = ca_cert_path
    except Exception:
        os.close(fd)
        raise

    # Generate EKS authentication token
    eks_token = get_eks_token(cluster_name, region)

    # Set the bearer token
    configuration.api_key = {"authorization": f"Bearer {eks_token}"}

    logger.info(
        f"✓ Configured Kubernetes client for cluster {cluster_name} at {cluster['endpoint']}"
    )

    client.Configuration.set_default(configuration)
    # Typed APIs built without an api_client use this one.
    client.ApiClient.set_default(_BoundedApiClient(configuration))


def restart_deployments(namespace: str, deployment_names: list[str]) -> dict[str, Any]:
    """
    Restart deployments by patching their spec with a restart annotation.
    This forces Kubernetes to roll out new pods with the latest image.
    """
    from datetime import datetime

    apps_v1 = client.AppsV1Api()
    restarted = []
    failed = []

    restart_time = datetime.now(UTC).isoformat()

    for name in deployment_names:
        try:
            # Patch the deployment with a restart annotation
            # This is equivalent to `kubectl rollout restart deployment`
            patch = {
                "spec": {
                    "template": {
                        "metadata": {
                            "annotations": {"kubectl.kubernetes.io/restartedAt": restart_time}
                        }
                    }
                }
            }
            apps_v1.patch_namespaced_deployment(name, namespace, body=patch)
            restarted.append(name)
            logger.info(f"✓ Restarted deployment {name} in namespace {namespace}")
        except ApiException as e:
            # 404 means the deployment isn't installed on this cluster
            # (e.g. fsx-csi when FSx is disabled) — that's not a failure.
            if e.status == 404:
                logger.info(f"Deployment {namespace}/{name} not found — skipping restart")
            else:
                logger.error(f"Failed to restart deployment {name}: {e.status} - {e.reason}")
                failed.append(name)

    return {"restarted": restarted, "failed": failed}


def restart_daemonsets(namespace: str, daemonset_names: list[str]) -> dict[str, Any]:
    """
    Restart daemonsets by patching their pod template with a restart annotation.
    This forces Kubernetes to roll out new pods with the latest image or latest
    service-account annotation set.

    Used for IRSA-annotated addons whose pods still need to be re-mutated by
    the EKS Pod Identity webhook after the addon's service account had its
    role ARN annotation patched post-install. Without this, DaemonSet pods
    like efs-csi-node, fsx-csi-node, and cloudwatch-agent keep their
    original (credential-less) pod spec and silently fail with IMDS 401s.
    """
    from datetime import datetime

    apps_v1 = client.AppsV1Api()
    restarted = []
    failed = []

    restart_time = datetime.now(UTC).isoformat()

    for name in daemonset_names:
        try:
            patch = {
                "spec": {
                    "template": {
                        "metadata": {
                            "annotations": {"kubectl.kubernetes.io/restartedAt": restart_time}
                        }
                    }
                }
            }
            apps_v1.patch_namespaced_daemon_set(name, namespace, body=patch)
            restarted.append(name)
            logger.info(f"✓ Restarted daemonset {name} in namespace {namespace}")
        except ApiException as e:
            # 404 means the daemonset isn't installed on this cluster
            # (e.g. fsx-csi-node when FSx is disabled) — that's expected,
            # not a failure.
            if e.status == 404:
                logger.info(f"DaemonSet {namespace}/{name} not found — skipping restart")
            else:
                logger.error(f"Failed to restart daemonset {name}: {e.status} - {e.reason}")
                failed.append(name)

    return {"restarted": restarted, "failed": failed}


# Every platform Deployment GCO ships in gco-system, with the dedicated
# ServiceAccount it must run as: (namespace, deployment, service account).
# tests/test_platform_workload_contract.py pins this to the manifests, so a new
# service (or a renamed account) fails a unit test instead of silently escaping
# the post-apply credential verification below.
PLATFORM_DEPLOYMENTS: tuple[tuple[str, str, str], ...] = (
    ("gco-system", "health-monitor", "gco-health-monitor-sa"),
    ("gco-system", "manifest-processor", "gco-manifest-processor-sa"),
    ("gco-system", "inference-monitor", "gco-inference-monitor-sa"),
    ("gco-system", "inference-proxy", "gco-inference-proxy-sa"),
    # Feature-gated (cdk.json cost_monitoring); verified only when planned.
    ("gco-system", "cost-monitor", "gco-cost-monitor-sa"),
)

# User-workload accounts the manifests declare outside gco-system.
WORKLOAD_SERVICE_ACCOUNTS: tuple[tuple[str, str], ...] = (
    ("gco-jobs", "gco-service-account"),
    ("gco-inference", "gco-service-account"),
)


def _verify_workload_credentials(
    apps_v1: Any,
    planned: list[dict[str, Any]] | None = None,
) -> list[str]:
    """Verify that key GCO deployments have working IAM credential configuration.

    Checks that:
    1. Deployments use their dedicated service account (with IRSA annotation)
    2. The projected service-account token volume is mounted
    3. AWS_ROLE_ARN and AWS_WEB_IDENTITY_TOKEN_FILE env vars are set

    ``planned`` is the base-phase resource list from ``plan_manifests``. When
    given, a platform Deployment (and its ServiceAccount) is checked only if
    this apply planned it, so a feature-gated service that is switched off
    (cost-monitor) does not surface as "deployment not found".

    Returns a list of warning strings (empty = all good).
    """
    warnings: list[str] = []
    planned_identities: set[tuple[str, str, str]] | None = None
    if planned is not None:
        planned_identities = {
            (str(item["kind"]), str(item["namespace"]), str(item["name"])) for item in planned
        }

    def _is_planned(kind: str, namespace: str, name: str) -> bool:
        return planned_identities is None or (kind, namespace, name) in planned_identities

    expected_deployments = [
        (namespace, name, service_account)
        for namespace, name, service_account in PLATFORM_DEPLOYMENTS
        if _is_planned("Deployment", namespace, name)
    ]

    for namespace, name, expected_sa in expected_deployments:
        try:
            dep = apps_v1.read_namespaced_deployment(name, namespace)
            spec = dep.spec.template.spec

            # Check service account
            if spec.service_account_name != expected_sa:
                warnings.append(
                    f"{namespace}/{name}: uses SA '{spec.service_account_name}' instead of {expected_sa}"
                )

            # Check for projected token volume
            has_token_volume = False
            if spec.volumes:
                for vol in spec.volumes:
                    if vol.projected and vol.projected.sources:
                        for src in vol.projected.sources:
                            if (
                                src.service_account_token
                                and src.service_account_token.audience == "sts.amazonaws.com"
                            ):
                                has_token_volume = True
                                break

            if not has_token_volume:
                warnings.append(
                    f"{namespace}/{name}: missing projected service-account token volume for IRSA"
                )

            # Check env vars on first container
            container = spec.containers[0] if spec.containers else None
            if container and container.env:
                env_names = {e.name for e in container.env}
                if "AWS_ROLE_ARN" not in env_names:
                    warnings.append(f"{namespace}/{name}: missing AWS_ROLE_ARN env var")
                if "AWS_WEB_IDENTITY_TOKEN_FILE" not in env_names:
                    warnings.append(
                        f"{namespace}/{name}: missing AWS_WEB_IDENTITY_TOKEN_FILE env var"
                    )

        except ApiException as e:
            if e.status == 404:
                warnings.append(f"{namespace}/{name}: deployment not found")
            else:
                warnings.append(f"{namespace}/{name}: failed to read ({e.status})")
        except Exception as e:
            warnings.append(f"{namespace}/{name}: verification error ({e})")

    # Check that service accounts exist in all required namespaces: the
    # dedicated account of every planned platform Deployment, then the user
    # workload accounts.
    v1 = client.CoreV1Api()
    platform_sas = [(namespace, sa_name) for namespace, _name, sa_name in expected_deployments]
    workload_sas = [
        (namespace, sa_name)
        for namespace, sa_name in WORKLOAD_SERVICE_ACCOUNTS
        if _is_planned("ServiceAccount", namespace, sa_name)
    ]
    for namespace, sa_name in platform_sas + workload_sas:
        try:
            sa = v1.read_namespaced_service_account(sa_name, namespace)
            annotations = (sa.metadata.annotations if sa.metadata else None) or {}
            if "eks.amazonaws.com/role-arn" not in annotations:
                warnings.append(
                    f"{namespace}/{sa_name}: missing eks.amazonaws.com/role-arn annotation"
                )
        except ApiException as e:
            if e.status == 404:
                warnings.append(f"{namespace}/{sa_name}: ServiceAccount not found")
            else:
                warnings.append(f"{namespace}/{sa_name}: failed to read ({e.status})")

    if warnings:
        for w in warnings:
            logger.warning(f"⚠ Credential check: {w}")
    else:
        logger.info("✓ All workload IAM credential configurations verified")

    return warnings


def apply_manifests(
    cluster_name: str,
    region: str,
    manifests_dir: str,
    replacements: dict[str, str],
    post_helm: bool = False,
) -> dict[str, Any]:
    """Apply Kubernetes manifests.

    Args:
        cluster_name: EKS cluster name
        region: AWS region
        manifests_dir: Directory containing manifest YAML files
        replacements: Template variable substitutions
        post_helm: If True, apply only post-helm-* files (run after Helm installs CRDs).
                   If False (default), apply all other files and skip post-helm-* ones.
    """
    plan = plan_manifests(manifests_dir, replacements)
    phase_name = "post-helm" if post_helm else "base"
    planned_resources = plan["phases"][phase_name]
    expected_resources = [_public_manifest_identity(item) for item in planned_resources]
    expected_count = len(planned_resources)

    configure_k8s_client(cluster_name, region)
    v1 = client.CoreV1Api()
    apps_v1 = client.AppsV1Api()
    autoscaling_v2 = client.AutoscalingV2Api()
    rbac_v1 = client.RbacAuthorizationV1Api()
    networking_v1 = client.NetworkingV1Api()
    custom_api = client.CustomObjectsApi()

    applied_count = 0
    failed: list[str] = []
    skipped: list[str] = list(plan["skipped"][phase_name])
    pruned: list[str] = []
    prune_failures: list[str] = []

    # A gated-out file represents an optional feature that is disabled. Preserve
    # the existing exact-resource pruning behavior, once per gate and phase.
    for placeholder in plan["featureGates"][phase_name]:
        if (placeholder, post_helm) not in _FEATURE_RESOURCE_INVENTORY:
            continue
        prune_result = _prune_disabled_feature(placeholder, post_helm)
        pruned.extend(prune_result["pruned"])
        prune_failures.extend(prune_result["failed"])
        failed.extend(f"prune:{failure}" for failure in prune_result["failed"])

    # Objects GCO used to ship that no longer exist in any manifest — delete
    # them exactly on upgraded clusters (fresh clusters: no-op). Base pass
    # only, so the sweep runs once per convergence.
    if not post_helm:
        legacy_result = _prune_legacy_removed_resources()
        pruned.extend(legacy_result["pruned"])
        prune_failures.extend(legacy_result["failed"])
        failed.extend(f"prune:{failure}" for failure in legacy_result["failed"])

    for planned_resource in planned_resources:
        filename = planned_resource["sourceFile"]
        try:
            for doc in (planned_resource["document"],):
                kind = planned_resource["kind"]
                api_version = planned_resource["apiVersion"]
                namespace = doc.get("metadata", {}).get("namespace", "default")
                name = planned_resource["name"]

                logger.info(f"Applying {kind}/{name} in namespace {namespace}")
                try:
                    # Apply based on kind
                    if kind == "Namespace":
                        try:
                            v1.create_namespace(body=doc)
                        except ApiException as e:
                            if e.status == 409:  # Already exists
                                v1.patch_namespace(name, body=doc)
                            else:
                                raise

                    elif kind == "ServiceAccount":
                        _log_service_account_automount_flip(v1, doc, namespace, name, plan)
                        try:
                            v1.create_namespaced_service_account(namespace, body=doc)
                        except ApiException as e:
                            if e.status == 409:
                                v1.patch_namespaced_service_account(name, namespace, body=doc)
                            else:
                                raise

                    elif kind == "ClusterRole":
                        try:
                            rbac_v1.create_cluster_role(body=doc)
                        except ApiException as e:
                            if e.status == 409:
                                rbac_v1.patch_cluster_role(name, body=doc)
                            else:
                                raise

                    elif kind == "ClusterRoleBinding":
                        try:
                            rbac_v1.create_cluster_role_binding(body=doc)
                        except ApiException as e:
                            if e.status == 409:
                                rbac_v1.patch_cluster_role_binding(name, body=doc)
                            else:
                                raise

                    elif kind == "Role":
                        try:
                            rbac_v1.create_namespaced_role(namespace, body=doc)
                        except ApiException as e:
                            if e.status == 409:
                                rbac_v1.patch_namespaced_role(name, namespace, body=doc)
                            else:
                                raise

                    elif kind == "RoleBinding":
                        try:
                            rbac_v1.create_namespaced_role_binding(namespace, body=doc)
                        except ApiException as e:
                            if e.status == 409:
                                rbac_v1.patch_namespaced_role_binding(name, namespace, body=doc)
                            else:
                                raise

                    elif kind == "Lease":
                        coordination_v1 = client.CoordinationV1Api()
                        try:
                            coordination_v1.create_namespaced_lease(namespace, body=doc)
                        except ApiException as e:
                            if e.status == 409:
                                coordination_v1.patch_namespaced_lease(name, namespace, body=doc)
                            else:
                                raise

                    elif kind == "Deployment":
                        try:
                            apps_v1.create_namespaced_deployment(namespace, body=doc)
                        except ApiException as e:
                            if e.status == 409:
                                _patch_or_replace(
                                    apps_v1,
                                    "namespaced_deployment",
                                    name,
                                    namespace,
                                    doc,
                                    patch_body=_deployment_patch_body(doc),
                                    keep_live_replicas=_hpa_owns_replicas(doc),
                                )
                            else:
                                raise

                    elif kind == "StatefulSet":
                        try:
                            apps_v1.create_namespaced_stateful_set(namespace, body=doc)
                        except ApiException as e:
                            if e.status == 409:
                                _patch_or_replace(
                                    apps_v1, "namespaced_stateful_set", name, namespace, doc
                                )
                            else:
                                raise

                    elif kind == "DaemonSet":
                        try:
                            apps_v1.create_namespaced_daemon_set(namespace, body=doc)
                        except ApiException as e:
                            if e.status == 409:
                                _patch_or_replace(
                                    apps_v1, "namespaced_daemon_set", name, namespace, doc
                                )
                            else:
                                raise

                    elif kind == "Job":
                        batch_v1 = client.BatchV1Api()
                        try:
                            batch_v1.create_namespaced_job(namespace, body=doc)
                        except ApiException as e:
                            if e.status == 409:
                                batch_v1.patch_namespaced_job(name, namespace, body=doc)
                            else:
                                raise

                    elif kind == "CronJob":
                        # batch/v1 CronJob (e.g. the Grafana admin-password
                        # rotation job in the observability post-Helm pass).
                        batch_v1 = client.BatchV1Api()
                        try:
                            batch_v1.create_namespaced_cron_job(namespace, body=doc)
                        except ApiException as e:
                            if e.status == 409:
                                batch_v1.patch_namespaced_cron_job(name, namespace, body=doc)
                            else:
                                raise

                    elif kind == "HorizontalPodAutoscaler":
                        try:
                            autoscaling_v2.create_namespaced_horizontal_pod_autoscaler(
                                namespace, body=doc
                            )
                        except ApiException as e:
                            if e.status == 409:
                                autoscaling_v2.patch_namespaced_horizontal_pod_autoscaler(
                                    name, namespace, body=doc
                                )
                            else:
                                raise

                    elif kind == "PodDisruptionBudget":
                        policy_v1 = client.PolicyV1Api()
                        try:
                            policy_v1.create_namespaced_pod_disruption_budget(namespace, body=doc)
                        except ApiException as e:
                            if e.status == 409:
                                _patch_or_replace(
                                    policy_v1,
                                    "namespaced_pod_disruption_budget",
                                    name,
                                    namespace,
                                    doc,
                                )
                            else:
                                raise

                    elif kind == "Service":
                        try:
                            v1.create_namespaced_service(namespace, body=doc)
                        except ApiException as e:
                            if e.status == 409:
                                v1.patch_namespaced_service(name, namespace, body=doc)
                            else:
                                raise

                    elif kind == "Pod":
                        try:
                            v1.create_namespaced_pod(namespace, body=doc)
                        except ApiException as e:
                            if e.status == 409:
                                v1.patch_namespaced_pod(name, namespace, body=doc)
                            else:
                                raise

                    elif kind == "ConfigMap":
                        try:
                            v1.create_namespaced_config_map(namespace, body=doc)
                        except ApiException as e:
                            if e.status == 409:
                                v1.patch_namespaced_config_map(name, namespace, body=doc)
                            else:
                                raise

                    elif kind == "Secret":
                        generated_keys = _generated_secret_keys(doc)
                        if generated_keys:
                            _apply_generated_secret(v1, doc, namespace, name, generated_keys)
                        else:
                            try:
                                v1.create_namespaced_secret(namespace, body=doc)
                            except ApiException as e:
                                if e.status == 409:
                                    v1.patch_namespaced_secret(name, namespace, body=doc)
                                else:
                                    raise

                    elif (
                        kind in _GATEWAY_CUSTOM_OBJECTS
                        or kind in _QUEUEING_CUSTOM_OBJECTS
                        or kind in _CERT_MANAGER_CUSTOM_OBJECTS
                        or kind in _ARGOCD_CUSTOM_OBJECTS
                        or kind in _CROSSPLANE_CUSTOM_OBJECTS
                        or kind in _TRUST_MANAGER_CUSTOM_OBJECTS
                    ):
                        group, version, plural, cluster_scoped = (
                            _GATEWAY_CUSTOM_OBJECTS.get(kind)
                            or _QUEUEING_CUSTOM_OBJECTS.get(kind)
                            or _CERT_MANAGER_CUSTOM_OBJECTS.get(kind)
                            or _ARGOCD_CUSTOM_OBJECTS.get(kind)
                            or _CROSSPLANE_CUSTOM_OBJECTS.get(kind)
                            or _TRUST_MANAGER_CUSTOM_OBJECTS[kind]
                        )
                        try:
                            if cluster_scoped:
                                custom_api.create_cluster_custom_object(
                                    group, version, plural, body=doc
                                )
                            else:
                                custom_api.create_namespaced_custom_object(
                                    group, version, namespace, plural, body=doc
                                )
                        except ApiException as e:
                            if e.status != 409:
                                raise
                            if cluster_scoped:
                                custom_api.patch_cluster_custom_object(
                                    group, version, plural, name, body=doc
                                )
                            else:
                                patch_body = doc
                                if kind == "Certificate" and _private_key_never_rotates(doc):
                                    patch_body = _certificate_patch_body(
                                        doc,
                                        custom_api.get_namespaced_custom_object(
                                            group, version, namespace, plural, name
                                        ),
                                    )
                                custom_api.patch_namespaced_custom_object(
                                    group, version, namespace, plural, name, body=patch_body
                                )

                    elif kind == "StorageClass":
                        storage_v1 = client.StorageV1Api()
                        try:
                            storage_v1.create_storage_class(body=doc)
                        except ApiException as e:
                            if e.status == 409:
                                # StorageClass already exists - skip patching as most fields are immutable
                                logger.info(f"StorageClass {name} already exists, skipping update")
                            else:
                                raise
                    elif kind == "PriorityClass":
                        scheduling_v1 = client.SchedulingV1Api()
                        try:
                            scheduling_v1.create_priority_class(body=doc)
                        except ApiException as e:
                            if e.status == 409:
                                # Converge the mutable fields (description,
                                # labels, globalDefault). ``value`` and
                                # ``preemptionPolicy`` are immutable: patching
                                # them with an unchanged value is a no-op,
                                # while a genuine change fails loudly (422)
                                # instead of silently keeping the old
                                # priority — delete the class and redeploy to
                                # change a value.
                                scheduling_v1.patch_priority_class(name, body=doc)
                            else:
                                raise

                    elif kind == "PersistentVolume":
                        try:
                            v1.create_persistent_volume(body=doc)
                        except ApiException as e:
                            if e.status == 409:
                                # PVs have immutable spec fields. Check if the existing PV
                                # matches — if so, skip. If the volumeHandle changed (new
                                # FSx file system), force-remove the old PV and recreate.
                                existing = v1.read_persistent_volume(name)
                                existing_spec = existing.spec
                                existing_handle = (
                                    existing_spec.csi.volume_handle
                                    if existing_spec and existing_spec.csi
                                    else None
                                )
                                new_handle = doc.get("spec", {}).get("csi", {}).get("volumeHandle")

                                if existing_handle == new_handle:
                                    logger.info(f"PersistentVolume {name} unchanged, skipping")
                                else:
                                    logger.info(
                                        f"PersistentVolume {name} volumeHandle changed "
                                        f"({existing_handle} → {new_handle}), recreating"
                                    )
                                    # Remove the protection finalizer so the PV can be deleted
                                    # even while bound to a PVC
                                    v1.patch_persistent_volume(
                                        name,
                                        body={"metadata": {"finalizers": None}},
                                    )
                                    v1.delete_persistent_volume(name)
                                    # Wait for the PV to actually disappear
                                    import time as _time

                                    _pv_iterations = max(
                                        1,
                                        PV_PVC_DELETE_WAIT_SECONDS
                                        // PV_PVC_DELETE_POLL_INTERVAL_SECONDS,
                                    )
                                    for _wait in range(_pv_iterations):
                                        try:
                                            v1.read_persistent_volume(name)
                                            _time.sleep(PV_PVC_DELETE_POLL_INTERVAL_SECONDS)
                                        except ApiException as read_e:
                                            if read_e.status == 404:
                                                break
                                            raise
                                    v1.create_persistent_volume(body=doc)
                            else:
                                raise

                    elif kind == "PersistentVolumeClaim":
                        try:
                            v1.create_namespaced_persistent_volume_claim(namespace, body=doc)
                        except ApiException as e:
                            if e.status == 409:
                                # Check if the PVC is in Lost state (bound PV was recreated).
                                # A Lost PVC can't be patched back to health — it must be
                                # deleted and recreated so it binds to the new PV.
                                existing_pvc = v1.read_namespaced_persistent_volume_claim(
                                    name, namespace
                                )
                                if existing_pvc.status and existing_pvc.status.phase == "Lost":
                                    logger.info(
                                        f"PVC {namespace}/{name} is Lost (bound PV was "
                                        f"recreated), deleting and recreating"
                                    )
                                    v1.delete_namespaced_persistent_volume_claim(name, namespace)
                                    import time as _time

                                    _pvc_iterations = max(
                                        1,
                                        PV_PVC_DELETE_WAIT_SECONDS
                                        // PV_PVC_DELETE_POLL_INTERVAL_SECONDS,
                                    )
                                    for _wait in range(_pvc_iterations):
                                        try:
                                            v1.read_namespaced_persistent_volume_claim(
                                                name, namespace
                                            )
                                            _time.sleep(PV_PVC_DELETE_POLL_INTERVAL_SECONDS)
                                        except ApiException as read_e:
                                            if read_e.status == 404:
                                                break
                                            raise
                                    v1.create_namespaced_persistent_volume_claim(
                                        namespace, body=doc
                                    )
                                else:
                                    v1.patch_namespaced_persistent_volume_claim(
                                        name, namespace, body=doc
                                    )
                            else:
                                raise

                    elif kind == "NodePool":
                        # Karpenter NodePool CRD
                        group = "karpenter.sh"
                        version = api_version.split("/")[-1] if "/" in api_version else "v1"
                        plural = "nodepools"
                        try:
                            custom_api.create_cluster_custom_object(
                                group, version, plural, body=doc
                            )
                        except ApiException as e:
                            if e.status == 409:
                                custom_api.patch_cluster_custom_object(
                                    group, version, plural, name, body=doc
                                )
                            else:
                                raise

                    elif kind == "NodeClass":
                        # EKS Auto Mode NodeClass CRD (the Local Zone NodeClasses)
                        group = "eks.amazonaws.com"
                        version = api_version.split("/")[-1] if "/" in api_version else "v1"
                        plural = "nodeclasses"
                        try:
                            custom_api.create_cluster_custom_object(
                                group, version, plural, body=doc
                            )
                        except ApiException as e:
                            if e.status == 409:
                                custom_api.patch_cluster_custom_object(
                                    group, version, plural, name, body=doc
                                )
                            else:
                                raise

                    elif kind == "EC2NodeClass":
                        # Karpenter EC2NodeClass CRD
                        group = "karpenter.k8s.aws"
                        version = api_version.split("/")[-1] if "/" in api_version else "v1"
                        plural = "ec2nodeclasses"
                        try:
                            custom_api.create_cluster_custom_object(
                                group, version, plural, body=doc
                            )
                        except ApiException as e:
                            if e.status == 409:
                                custom_api.patch_cluster_custom_object(
                                    group, version, plural, name, body=doc
                                )
                            else:
                                raise

                    elif kind == "APIService":
                        # Kubernetes API aggregation layer
                        api_reg_v1 = client.ApiregistrationV1Api()
                        try:
                            api_reg_v1.create_api_service(body=doc)
                        except ApiException as e:
                            if e.status == 409:
                                api_reg_v1.patch_api_service(name, body=doc)
                            else:
                                raise

                    elif kind == "ValidatingAdmissionPolicy":
                        # Built-in and cluster-scoped: the per-container GPU
                        # cap on gco-jobs pods (04-resource-quotas.yaml), the
                        # fence on who may obtain a certificate from GCO's
                        # internal CA (08-internal-ca-issuance.yaml) and the
                        # write fence on GCO's objects in the tenant namespaces
                        # (09-tenant-write-fence.yaml). All are base-pass
                        # objects, so the fences are enforced before the
                        # post-Helm pass creates the CA and its leaves.
                        admission_v1 = client.AdmissionregistrationV1Api()
                        try:
                            admission_v1.create_validating_admission_policy(body=doc)
                        except ApiException as e:
                            if e.status == 409:
                                admission_v1.patch_validating_admission_policy(name, body=doc)
                            else:
                                raise

                    elif kind == "ValidatingAdmissionPolicyBinding":
                        admission_v1 = client.AdmissionregistrationV1Api()
                        try:
                            admission_v1.create_validating_admission_policy_binding(body=doc)
                        except ApiException as e:
                            if e.status == 409:
                                admission_v1.patch_validating_admission_policy_binding(
                                    name, body=doc
                                )
                            else:
                                raise

                    elif kind == "CustomResourceDefinition":
                        api_extensions_v1 = client.ApiextensionsV1Api()
                        try:
                            api_extensions_v1.create_custom_resource_definition(body=doc)
                        except ApiException as e:
                            if e.status == 409:
                                api_extensions_v1.patch_custom_resource_definition(name, body=doc)
                            else:
                                raise

                    elif kind == "DeviceClass":
                        # Kubernetes DRA DeviceClass (resource.k8s.io)
                        group = "resource.k8s.io"
                        version = api_version.split("/")[-1] if "/" in api_version else "v1"
                        plural = "deviceclasses"
                        try:
                            custom_api.create_cluster_custom_object(
                                group, version, plural, body=doc
                            )
                        except ApiException as e:
                            if e.status == 409:
                                custom_api.patch_cluster_custom_object(
                                    group, version, plural, name, body=doc
                                )
                            else:
                                raise
                    elif kind == "Token":
                        # slurm-operator Token: the operator mints a Slurm
                        # auth/jwt token into a Secret and refreshes it
                        # (post-helm-slurm-api-access.yaml). The CRD is
                        # registered by the slinky-slurm-operator chart, so
                        # Tokens land in the post-Helm pass.
                        group = "slinky.slurm.net"
                        version = api_version.split("/")[-1] if "/" in api_version else "v1beta1"
                        plural = "tokens"
                        try:
                            custom_api.create_namespaced_custom_object(
                                group, version, namespace, plural, body=doc
                            )
                        except ApiException as e:
                            if e.status == 409:
                                custom_api.patch_namespaced_custom_object(
                                    group, version, namespace, plural, name, body=doc
                                )
                            else:
                                raise
                    elif kind == "ClusterTrainingRuntime":
                        # Kubeflow Trainer v2 runtime blueprint (cluster-scoped;
                        # the CRD is registered by the kubeflow-trainer chart, so
                        # the shipped torch-distributed runtime lands in the
                        # post-Helm pass).
                        group = "trainer.kubeflow.org"
                        version = api_version.split("/")[-1] if "/" in api_version else "v1alpha1"
                        plural = "clustertrainingruntimes"
                        try:
                            custom_api.create_cluster_custom_object(
                                group, version, plural, body=doc
                            )
                        except ApiException as e:
                            if e.status == 409:
                                custom_api.patch_cluster_custom_object(
                                    group, version, plural, name, body=doc
                                )
                            else:
                                raise

                    elif kind == "NetworkPolicy":
                        try:
                            networking_v1.create_namespaced_network_policy(namespace, body=doc)
                        except ApiException as e:
                            if e.status == 409:
                                networking_v1.patch_namespaced_network_policy(
                                    name, namespace, body=doc
                                )
                            else:
                                raise

                    elif kind == "ResourceQuota":
                        try:
                            v1.create_namespaced_resource_quota(namespace, body=doc)
                        except ApiException as e:
                            if e.status == 409:
                                v1.patch_namespaced_resource_quota(name, namespace, body=doc)
                            else:
                                raise

                    elif kind == "LimitRange":
                        try:
                            v1.create_namespaced_limit_range(namespace, body=doc)
                        except ApiException as e:
                            if e.status == 409:
                                v1.patch_namespaced_limit_range(name, namespace, body=doc)
                            else:
                                raise

                    elif kind == "ScaledJob":
                        # KEDA ScaledJob CRD
                        group = "keda.sh"
                        version = api_version.split("/")[-1] if "/" in api_version else "v1alpha1"
                        plural = "scaledjobs"
                        try:
                            custom_api.create_namespaced_custom_object(
                                group, version, namespace, plural, body=doc
                            )
                        except ApiException as e:
                            if e.status == 409:
                                custom_api.patch_namespaced_custom_object(
                                    group, version, namespace, plural, name, body=doc
                                )
                            else:
                                raise

                    elif kind == "ScaledObject":
                        # KEDA ScaledObject CRD
                        group = "keda.sh"
                        version = api_version.split("/")[-1] if "/" in api_version else "v1alpha1"
                        plural = "scaledobjects"
                        try:
                            custom_api.create_namespaced_custom_object(
                                group, version, namespace, plural, body=doc
                            )
                        except ApiException as e:
                            if e.status == 409:
                                custom_api.patch_namespaced_custom_object(
                                    group, version, namespace, plural, name, body=doc
                                )
                            else:
                                raise

                    elif kind in _MONITORING_CUSTOM_OBJECT_PLURALS:
                        # Prometheus Operator CRDs registered by the
                        # kube-prometheus-stack chart, so these land in the
                        # post-Helm pass. GCO uses ServiceMonitors for
                        # components fronted by a Service (schedulers, DCGM,
                        # slurmctld), PodMonitors for its own multi-replica
                        # services, and PrometheusRules for alerting rules.
                        group = "monitoring.coreos.com"
                        version = api_version.split("/")[-1] if "/" in api_version else "v1"
                        plural = _MONITORING_CUSTOM_OBJECT_PLURALS[kind]
                        try:
                            custom_api.create_namespaced_custom_object(
                                group, version, namespace, plural, body=doc
                            )
                        except ApiException as e:
                            if e.status == 409:
                                custom_api.patch_namespaced_custom_object(
                                    group, version, namespace, plural, name, body=doc
                                )
                            else:
                                raise

                    else:
                        # Defensive only: plan_manifests rejects unsupported kinds.
                        raise ValueError(f"Planner admitted unsupported kind: {kind}")

                    applied_count += 1
                    logger.info(f"✓ Applied {kind}/{name}")

                except ApiException as e:
                    logger.error(
                        f"API error applying {kind}/{name}: {e.status} - {e.reason}"
                        f"{_api_error_detail(e)}"
                    )
                    failed.append(f"{filename}:{kind}/{name}")

        except Exception as e:
            logger.error(f"Failed to apply {filename}: {e}")
            failed.append(filename)

    # Invariant, not a reachable path: every iteration above either increments
    # applied_count or appends to failed, so a clean pass always applies exactly
    # expected_count resources. Kept as a tripwire against future edits to the
    # loop that break that accounting.
    if not failed and applied_count != expected_count:  # pragma: no cover - loop invariant
        raise RuntimeError(
            f"Manifest apply count mismatch: expected={expected_count} applied={applied_count}"
        )

    # Restart deployments and verify credentials only on the main (full) pass,
    # not on the post-Helm pass
    if post_helm:
        return {
            "AppliedCount": applied_count,
            "ExpectedCount": expected_count,
            "ExpectedResources": expected_resources,
            "FailedCount": len(failed),
            "SkippedCount": len(skipped),
            "Failed": ",".join(failed) if failed else "None",
            "Skipped": ",".join(skipped) if skipped else "None",
            "PrunedCount": len(pruned),
            "Pruned": ",".join(pruned) if pruned else "None",
            "PruneFailures": ",".join(prune_failures) if prune_failures else "None",
        }

    # GCO Deployments already roll exactly once through their
    # gco.aws/deployment-timestamp pod-template annotation (and any image patch).
    # Do not immediately add kubectl.kubernetes.io/restartedAt: a second
    # back-to-back revision can pin maxUnavailable=0/maxSurge=1 Deployments at
    # their surge ceiling while the first revision is still converging.

    # Restart the EFS CSI controller so it picks up the IRSA role-ARN
    # annotation that the EKS addon update patched onto its service account.
    #
    # Background: the managed aws-efs-csi-driver addon creates the
    # efs-csi-controller-sa ServiceAccount and the controller Deployment in
    # parallel. Our stack later calls UpdateAddon with a
    # serviceAccountRoleArn, which patches the SA's eks.amazonaws.com/role-arn
    # annotation — but EKS does NOT restart the controller pods. The existing
    # pods keep their original (un-mutated) pod spec: no AWS_ROLE_ARN,
    # no AWS_WEB_IDENTITY_TOKEN_FILE. They then fall back to IMDS for
    # credentials, which EKS Auto Mode blocks at the pod network level
    # (hop-limit / security policy), causing every EFS CreateAccessPoint
    # call to fail with HTTP 401. The visible symptom is a PVC that stays
    # Pending forever with "no EC2 IMDS role found".
    #
    # Restarting the deployment forces a new pod template to go through the
    # EKS Pod Identity / IRSA mutating webhook, which sees the annotation
    # this time and injects the projected-token volume and env vars.
    #
    # The same pattern applies to:
    #   - aws-fsx-csi-driver: fsx-csi-controller Deployment +
    #     fsx-csi-node DaemonSet
    #   - amazon-cloudwatch-observability: cloudwatch-agent DaemonSet
    #   - aws-efs-csi-driver: efs-csi-node DaemonSet (the controller already
    #     above)
    #
    # Deployments/DaemonSets that don't exist on this cluster (e.g. FSx when
    # fsx_lustre.enabled=false) return 404 and are skipped gracefully — see
    # the 404 branch in restart_deployments/restart_daemonsets.
    kube_system_deployments = ["efs-csi-controller", "fsx-csi-controller"]
    logger.info(f"Restarting deployments in kube-system: {kube_system_deployments}")
    ks_deploy_restart = restart_deployments("kube-system", kube_system_deployments)

    kube_system_daemonsets = ["efs-csi-node", "fsx-csi-node"]
    logger.info(f"Restarting daemonsets in kube-system: {kube_system_daemonsets}")
    ks_ds_restart = restart_daemonsets("kube-system", kube_system_daemonsets)

    # CloudWatch agent daemonset runs in its own namespace when the
    # amazon-cloudwatch-observability addon is installed.
    cw_daemonsets = ["cloudwatch-agent"]
    logger.info(f"Restarting daemonsets in amazon-cloudwatch: {cw_daemonsets}")
    cw_ds_restart = restart_daemonsets("amazon-cloudwatch", cw_daemonsets)

    # Verify IAM credentials are available for workloads
    # Check that the projected service-account token volume is configured
    # on key deployments — if missing, IRSA won't work. Scoped to the
    # Deployments this pass planned so a gated-off service is not reported.
    credential_warnings = _verify_workload_credentials(apps_v1, planned_resources)

    # Combine the restart results for the return payload.
    all_restarted = (
        ks_deploy_restart["restarted"] + ks_ds_restart["restarted"] + cw_ds_restart["restarted"]
    )

    return {
        "AppliedCount": applied_count,
        "ExpectedCount": expected_count,
        "ExpectedResources": expected_resources,
        "FailedCount": len(failed),
        "SkippedCount": len(skipped),
        "Failed": ",".join(failed) if failed else "None",
        "Skipped": ",".join(skipped) if skipped else "None",
        "RestartedDeployments": (",".join(all_restarted) if all_restarted else "None"),
        "CredentialWarnings": ",".join(credential_warnings) if credential_warnings else "None",
        "PrunedCount": len(pruned),
        "Pruned": ",".join(pruned) if pruned else "None",
        "PruneFailures": ",".join(prune_failures) if prune_failures else "None",
    }


def _delete_gateway_resources(cluster_name: str, region: str) -> dict[str, Any]:
    """Delete Gateway objects while the LBC controller is still running.

    The Gateway is deleted only after its routes, and every object is polled to
    exact absence. Waiting for the Gateway's controller finalizer is what proves
    the ALB has been removed before the LBC Helm release is uninstalled.
    """
    configure_k8s_client(cluster_name, region)
    custom_api = client.CustomObjectsApi()
    namespace = "gco-system"
    delete_options = client.V1DeleteOptions(propagation_policy="Foreground")
    resources = (
        ("HTTPRoute", "gco-routes"),
        ("Gateway", "gco-gateway"),
        ("LoadBalancerConfiguration", "gco-gateway-load-balancer"),
        ("TargetGroupConfiguration", "gco-health-monitor-target-group"),
        ("TargetGroupConfiguration", "gco-manifest-processor-target-group"),
        ("TargetGroupConfiguration", "gco-inference-proxy-target-group"),
        ("TargetGroupConfiguration", "gco-default-target-group"),
        ("GatewayClass", "gco-aws-alb"),
    )
    deleted: list[str] = []
    deadline = time.monotonic() + _GATEWAY_DELETE_WAIT_SECONDS

    for kind, name in resources:
        group, version, plural, cluster_scoped = _GATEWAY_CUSTOM_OBJECTS[kind]
        label = f"{kind}/{name}" if cluster_scoped else f"{kind}/{namespace}/{name}"
        try:
            if cluster_scoped:
                custom_api.delete_cluster_custom_object(
                    group, version, plural, name, body=delete_options
                )
            else:
                custom_api.delete_namespaced_custom_object(
                    group, version, namespace, plural, name, body=delete_options
                )
        except ApiException as exc:
            if exc.status != 404:
                raise RuntimeError(
                    f"failed to delete {label}: Kubernetes API {exc.status} ({exc.reason})"
                ) from exc
            deleted.append(f"{label}:already-absent")
            continue

        while True:
            try:
                if cluster_scoped:
                    custom_api.get_cluster_custom_object(group, version, plural, name)
                else:
                    custom_api.get_namespaced_custom_object(group, version, namespace, plural, name)
            except ApiException as exc:
                if exc.status == 404:
                    deleted.append(label)
                    break
                raise RuntimeError(
                    f"failed while waiting for {label} deletion: "
                    f"Kubernetes API {exc.status} ({exc.reason})"
                ) from exc
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    "timed out waiting for the complete Gateway resource set to delete "
                    f"within {_GATEWAY_DELETE_WAIT_SECONDS}s; last resource was {label}"
                )
            time.sleep(_GATEWAY_DELETE_POLL_SECONDS)

    return {"status": "deleted", "DeletedCount": len(deleted), "Deleted": deleted}


def _as_plain_dict(value: Any) -> dict[str, Any]:
    """Convert a DynamicClient response to a plain mapping."""
    if isinstance(value, dict):
        return value
    converter = getattr(value, "to_dict", None)
    if callable(converter):
        converted = converter()
        if isinstance(converted, dict):
            return converted
    try:
        converted = dict(value)
    except (TypeError, ValueError) as exc:
        raise TypeError(f"Kubernetes response is not a mapping: {type(value).__name__}") from exc
    return converted


def _condition_matches(condition: dict[str, Any], expected_status: str) -> bool:
    value = condition.get("status")
    if isinstance(value, bool):
        value = "True" if value else "False"
    return str(value).lower() == expected_status.lower()


def _conditions(status: dict[str, Any]) -> list[dict[str, Any]]:
    value = status.get("conditions", [])
    if not isinstance(value, list):
        return []
    return [condition for condition in value if isinstance(condition, dict)]


def _required_condition_failure(
    status: dict[str, Any],
    condition_type: str,
) -> str | None:
    matching = [item for item in _conditions(status) if item.get("type") == condition_type]
    if any(_condition_matches(item, "True") for item in matching):
        return None
    if matching:
        details = matching[-1].get("message") or matching[-1].get("reason") or "status is not True"
        return f"condition {condition_type} is not True ({details})"
    return f"condition {condition_type} is missing"


def _generation_failure(resource: dict[str, Any]) -> str | None:
    metadata_value = resource.get("metadata")
    status_value = resource.get("status")
    metadata: dict[str, Any] = metadata_value if isinstance(metadata_value, dict) else {}
    status: dict[str, Any] = status_value if isinstance(status_value, dict) else {}
    generation = metadata.get("generation")
    observed = status.get("observedGeneration")
    if (
        not isinstance(generation, int)
        or isinstance(generation, bool)
        or not isinstance(observed, int)
        or isinstance(observed, bool)
        or observed != generation
    ):
        return f"generation not observed (generation={generation}, observedGeneration={observed})"
    return None


def _replica_failure(
    status: dict[str, Any],
    desired: int,
    fields: tuple[str, ...],
) -> str | None:
    for field in fields:
        # Kubernetes omits optional zero-valued counters. Treat omission as
        # zero while still rejecting malformed non-integer values.
        value = status.get(field, 0)
        if not isinstance(value, int) or isinstance(value, bool) or value != desired:
            return f"replicas not converged ({field}={value}, desired={desired})"
    unavailable = status.get("unavailableReplicas", status.get("numberUnavailable", 0))
    if not isinstance(unavailable, int) or isinstance(unavailable, bool) or unavailable != 0:
        return f"replicas unavailable ({unavailable})"
    return None


def _current_condition_failure(
    conditions: list[dict[str, Any]],
    condition_type: str,
    generation: Any,
    context: str,
) -> str | None:
    """Require a True condition that observed the object's current generation."""
    current = [
        condition
        for condition in conditions
        if condition.get("type") == condition_type
        and condition.get("observedGeneration") == generation
    ]
    if any(_condition_matches(condition, "True") for condition in current):
        return None
    matching = [condition for condition in conditions if condition.get("type") == condition_type]
    if current:
        detail = current[-1].get("message") or current[-1].get("reason") or "status is not True"
        return f"{context} condition {condition_type} is not True ({detail})"
    if matching:
        observed = matching[-1].get("observedGeneration")
        return (
            f"{context} condition {condition_type} is stale "
            f"(generation={generation}, observedGeneration={observed})"
        )
    return f"{context} condition {condition_type} is missing"


def _gateway_api_readiness_failure(kind: str, resource: dict[str, Any]) -> str | None:
    """Return strict, generation-aware Gateway API readiness evidence."""
    metadata_value = resource.get("metadata")
    spec_value = resource.get("spec")
    status_value = resource.get("status")
    metadata: dict[str, Any] = metadata_value if isinstance(metadata_value, dict) else {}
    spec: dict[str, Any] = spec_value if isinstance(spec_value, dict) else {}
    status: dict[str, Any] = status_value if isinstance(status_value, dict) else {}
    generation = metadata.get("generation")
    if not isinstance(generation, int) or isinstance(generation, bool):
        return f"invalid metadata.generation ({generation})"

    if kind == "GatewayClass":
        return _current_condition_failure(
            _conditions(status), "Accepted", generation, "GatewayClass"
        )

    if kind == "Gateway":
        for condition_type in ("Accepted", "Programmed"):
            failure = _current_condition_failure(
                _conditions(status), condition_type, generation, "Gateway"
            )
            if failure:
                return failure
        addresses = status.get("addresses", [])
        if not isinstance(addresses, list) or not any(
            isinstance(address, dict) and str(address.get("value", "")).strip()
            for address in addresses
        ):
            return "Gateway has no address"

        intended_listeners: set[str] = {
            listener["name"]
            for listener in spec.get("listeners", [])
            if isinstance(listener, dict) and isinstance(listener.get("name"), str)
        }
        listener_statuses = status.get("listeners", [])
        if not isinstance(listener_statuses, list):
            return "Gateway listener status is missing"
        by_name = {
            listener.get("name"): listener
            for listener in listener_statuses
            if isinstance(listener, dict) and isinstance(listener.get("name"), str)
        }
        for listener_name in sorted(intended_listeners):
            listener = by_name.get(listener_name)
            if not isinstance(listener, dict):
                return f"Gateway listener {listener_name!r} status is missing"
            listener_conditions = listener.get("conditions", [])
            if not isinstance(listener_conditions, list):
                return f"Gateway listener {listener_name!r} conditions are missing"
            plain_conditions = [item for item in listener_conditions if isinstance(item, dict)]
            for condition_type in ("Accepted", "ResolvedRefs", "Programmed"):
                failure = _current_condition_failure(
                    plain_conditions,
                    condition_type,
                    generation,
                    f"Gateway listener {listener_name!r}",
                )
                if failure:
                    return failure
        return None

    if kind == "HTTPRoute":
        namespace = str(metadata.get("namespace", "default"))

        def parent_key(reference: dict[str, Any]) -> tuple[str, str, str, str, str]:
            return (
                str(reference.get("group", "gateway.networking.k8s.io")),
                str(reference.get("kind", "Gateway")),
                str(reference.get("namespace", namespace)),
                str(reference.get("name", "")),
                str(reference.get("sectionName", "")),
            )

        intended: set[tuple[str, str, str, str, str]] = {
            parent_key(parent) for parent in spec.get("parentRefs", []) if isinstance(parent, dict)
        }
        parents = status.get("parents", [])
        if not isinstance(parents, list):
            return "HTTPRoute parent status is missing"
        live_by_ref = {
            parent_key(parent["parentRef"]): parent
            for parent in parents
            if isinstance(parent, dict) and isinstance(parent.get("parentRef"), dict)
        }
        for reference in sorted(intended):
            parent = live_by_ref.get(reference)
            if not isinstance(parent, dict):
                return f"HTTPRoute intended parent {reference} status is missing"
            parent_conditions = parent.get("conditions", [])
            if not isinstance(parent_conditions, list):
                return f"HTTPRoute intended parent {reference} conditions are missing"
            plain_conditions = [item for item in parent_conditions if isinstance(item, dict)]
            for condition_type in ("Accepted", "ResolvedRefs"):
                failure = _current_condition_failure(
                    plain_conditions,
                    condition_type,
                    generation,
                    f"HTTPRoute parent {reference}",
                )
                if failure:
                    return failure
        return None

    return None


def _resource_readiness_failure(kind: str, resource: dict[str, Any]) -> str | None:
    """Return an actionable readiness reason, or None when the object is ready."""
    metadata_value = resource.get("metadata")
    spec_value = resource.get("spec")
    status_value = resource.get("status")
    metadata: dict[str, Any] = metadata_value if isinstance(metadata_value, dict) else {}
    spec: dict[str, Any] = spec_value if isinstance(spec_value, dict) else {}
    status: dict[str, Any] = status_value if isinstance(status_value, dict) else {}

    if metadata.get("deletionTimestamp"):
        return f"object is terminating since {metadata['deletionTimestamp']}"

    for condition in _conditions(status):
        if condition.get("type") in {"Ready", "Available"} and _condition_matches(
            condition, "False"
        ):
            detail = condition.get("message") or condition.get("reason") or "no detail"
            return f"condition {condition.get('type')} is False ({detail})"

    if kind in {"GatewayClass", "Gateway", "HTTPRoute"}:
        return _gateway_api_readiness_failure(kind, resource)

    if kind in {"Deployment", "StatefulSet"}:
        generation_failure = _generation_failure(resource)
        if generation_failure:
            return generation_failure
        desired_value = spec.get("replicas", 1)
        if not isinstance(desired_value, int) or isinstance(desired_value, bool):
            return f"invalid desired replica count ({desired_value})"
        desired = desired_value
        fields = (
            ("replicas", "updatedReplicas", "readyReplicas", "availableReplicas")
            if kind == "Deployment"
            else ("currentReplicas", "updatedReplicas", "readyReplicas")
        )
        return _replica_failure(status, desired, fields)

    if kind == "DaemonSet":
        generation_failure = _generation_failure(resource)
        if generation_failure:
            return generation_failure
        desired_value = status.get("desiredNumberScheduled")
        if not isinstance(desired_value, int) or isinstance(desired_value, bool):
            return f"invalid desiredNumberScheduled ({desired_value})"
        desired = desired_value
        replica_failure = _replica_failure(
            status,
            desired,
            (
                "currentNumberScheduled",
                "updatedNumberScheduled",
                "numberReady",
                "numberAvailable",
            ),
        )
        if replica_failure:
            return replica_failure
        misscheduled = status.get("numberMisscheduled", 0)
        if not isinstance(misscheduled, int) or isinstance(misscheduled, bool) or misscheduled != 0:
            return f"pods are misscheduled (numberMisscheduled={misscheduled})"
        return None

    if kind == "Job":
        failed = _required_condition_failure(status, "Failed")
        if failed is None:
            return "condition Failed is True"
        return _required_condition_failure(status, "Complete")

    if kind == "Pod":
        return _required_condition_failure(status, "Ready")

    if kind == "PersistentVolumeClaim":
        phase = status.get("phase")
        return None if phase == "Bound" else f"PVC phase is {phase!r}, expected 'Bound'"

    if kind == "PersistentVolume":
        phase = status.get("phase")
        return (
            None
            if phase in {"Bound", "Available"}
            else f"PV phase is {phase!r}, expected 'Bound' or 'Available'"
        )

    if kind == "CustomResourceDefinition":
        return _required_condition_failure(status, "Established")

    if kind == "APIService":
        return _required_condition_failure(status, "Available")

    if kind == "HorizontalPodAutoscaler":
        for condition_type in ("AbleToScale", "ScalingActive"):
            failure = _required_condition_failure(status, condition_type)
            if failure:
                return failure
        return None

    if kind == "PodDisruptionBudget":
        generation_failure = _generation_failure(resource)
        if generation_failure:
            return generation_failure
        current_healthy = status.get("currentHealthy")
        desired_healthy = status.get("desiredHealthy")
        if (
            not isinstance(current_healthy, int)
            or isinstance(current_healthy, bool)
            or not isinstance(desired_healthy, int)
            or isinstance(desired_healthy, bool)
        ):
            return (
                "invalid PDB health "
                f"(currentHealthy={current_healthy}, desiredHealthy={desired_healthy})"
            )
        if current_healthy < desired_healthy:
            return (
                "PDB health below target "
                f"(currentHealthy={current_healthy}, desiredHealthy={desired_healthy})"
            )
        return None

    if kind in {"Certificate", "ClusterIssuer", "Issuer", "Bundle"}:
        # cert-manager stamps observedGeneration on these Ready conditions,
        # and trust-manager on a Bundle's Synced condition, so a condition
        # left over from a previous spec (a re-pointed issuerRef, a new
        # dnsName, another bundle source) is stale rather than ready.
        generation = metadata.get("generation")
        if not isinstance(generation, int) or isinstance(generation, bool):
            return f"invalid metadata.generation ({generation})"
        return _current_condition_failure(
            _conditions(status),
            "Synced" if kind == "Bundle" else "Ready",
            generation,
            kind,
        )

    if kind in {"NodePool", "NodeClass", "EC2NodeClass", "ScaledJob", "ScaledObject"}:
        return _required_condition_failure(status, "Ready")

    # Static configuration and RBAC resources have no rollout contract. Their
    # exact-object existence is sufficient unless a generic Ready/Available
    # condition explicitly reported False above. That includes the
    # ValidatingAdmissionPolicy and its binding: the API server rejects a
    # policy whose CEL does not compile, and enforces a stored one without
    # waiting for the status controller (whose type check is advisory).
    return None


def _dynamic_resource(
    dynamic_client: Any,
    cache: dict[tuple[str, str], Any],
    api_version: str,
    kind: str,
) -> Any:
    key = (api_version, kind)
    if key not in cache:
        cache[key] = dynamic_client.resources.get(api_version=api_version, kind=kind)
    return cache[key]


def _service_endpoint_failure(
    dynamic_client: Any,
    cache: dict[tuple[str, str], Any],
    planned_resource: dict[str, Any],
) -> str | None:
    document_value = planned_resource["document"]
    document: dict[str, Any] = document_value if isinstance(document_value, dict) else {}
    metadata_value = document.get("metadata")
    document_metadata: dict[str, Any] = metadata_value if isinstance(metadata_value, dict) else {}
    annotations_value = document_metadata.get("annotations")
    annotations: dict[str, Any] = annotations_value if isinstance(annotations_value, dict) else {}
    if str(annotations.get(_ALLOW_EMPTY_ENDPOINTS_ANNOTATION)).lower() == "true":
        # Services backing accelerator-scheduled DaemonSets (for example the
        # DCGM exporter) legitimately have zero endpoints until the first GPU
        # node is provisioned; existence is their readiness contract.
        return None
    spec_value = document.get("spec")
    spec: dict[str, Any] = spec_value if isinstance(spec_value, dict) else {}
    selector = spec.get("selector")
    if not isinstance(selector, dict) or not selector:
        return None

    endpoint_slices = _dynamic_resource(
        dynamic_client,
        cache,
        "discovery.k8s.io/v1",
        "EndpointSlice",
    )
    response = endpoint_slices.get(
        namespace=planned_resource["namespace"],
        label_selector=f"kubernetes.io/service-name={planned_resource['name']}",
    )
    items = _as_plain_dict(response).get("items", [])
    if not isinstance(items, list):
        return "EndpointSlice response does not contain an items list"
    for item in items:
        item_mapping = _as_plain_dict(item)
        metadata_value = item_mapping.get("metadata")
        metadata: dict[str, Any] = metadata_value if isinstance(metadata_value, dict) else {}
        if metadata.get("deletionTimestamp"):
            continue
        endpoints = item_mapping.get("endpoints", [])
        if not isinstance(endpoints, list):
            continue
        for endpoint in endpoints:
            if not isinstance(endpoint, dict):
                continue
            conditions = endpoint.get("conditions", {})
            if not isinstance(conditions, dict):
                continue
            if conditions.get("ready") is True and conditions.get("terminating") is not True:
                return None
    return "selector-backed Service has no ready, nonterminating EndpointSlice endpoint"


def _certificate_secret_failure(
    dynamic_client: Any,
    cache: dict[tuple[str, str], Any],
    planned_resource: dict[str, Any],
    live_resource: dict[str, Any],
) -> str | None:
    """Require cert-manager's referenced Secret to contain a nonempty TLS keypair."""
    spec_value = live_resource.get("spec")
    spec: dict[str, Any] = spec_value if isinstance(spec_value, dict) else {}
    secret_name = spec.get("secretName")
    if not isinstance(secret_name, str) or not secret_name:
        return "Certificate spec.secretName is missing"
    secret_api = _dynamic_resource(dynamic_client, cache, "v1", "Secret")
    response = secret_api.get(
        namespace=planned_resource["namespace"],
        name=secret_name,
    )
    secret = _as_plain_dict(response)
    data_value = secret.get("data")
    data: dict[str, Any] = data_value if isinstance(data_value, dict) else {}
    missing = [
        key for key in ("tls.crt", "tls.key") if not isinstance(data.get(key), str) or not data[key]
    ]
    if missing:
        return f"Certificate Secret {secret_name!r} has no nonempty {', '.join(missing)}"
    return None


def _manifest_identity_label(resource: dict[str, Any]) -> str:
    return (
        f"{resource['apiVersion']}/{resource['kind']}/"
        f"{resource['namespace']}/{resource['name']}"
        f" [{resource['phase']}:{resource['sourceFile']}]"
    )


def validate_manifests(
    cluster_name: str,
    region: str,
    manifests_dir: str,
    replacements: dict[str, str],
    deployment_token: Any = None,
) -> dict[str, Any]:
    """Validate exact existence and readiness for the complete planned inventory."""
    plan = plan_manifests(manifests_dir, replacements)
    expected = plan["phases"]["base"] + plan["phases"]["post-helm"]
    expected_resources = [_public_manifest_identity(item) for item in expected]
    phase_counts = {
        phase: {"ExpectedCount": len(plan["phases"][phase]), "ValidatedCount": 0}
        for phase in ("base", "post-helm")
    }

    configure_k8s_client(cluster_name, region)
    dynamic_client = dynamic.DynamicClient(_api_client())
    resource_cache: dict[tuple[str, str], Any] = {}
    validated_resources: list[dict[str, str]] = []
    failures: list[str] = []
    failure_count = 0

    def add_failure(message: str) -> None:
        nonlocal failure_count
        failure_count += 1
        if len(failures) < _MAX_VALIDATION_FAILURES:
            failures.append(message[:500])

    for planned_resource in expected:
        label = _manifest_identity_label(planned_resource)
        try:
            resource_api = _dynamic_resource(
                dynamic_client,
                resource_cache,
                planned_resource["apiVersion"],
                planned_resource["kind"],
            )
            get_kwargs: dict[str, Any] = {"name": planned_resource["name"]}
            if planned_resource["namespace"] != _CLUSTER_SCOPE:
                get_kwargs["namespace"] = planned_resource["namespace"]
            live_resource = _as_plain_dict(resource_api.get(**get_kwargs))
            failure = _resource_readiness_failure(planned_resource["kind"], live_resource)
            if failure is None and planned_resource["kind"] == "Service":
                failure = _service_endpoint_failure(
                    dynamic_client,
                    resource_cache,
                    planned_resource,
                )
            if failure is None and planned_resource["kind"] == "Certificate":
                failure = _certificate_secret_failure(
                    dynamic_client,
                    resource_cache,
                    planned_resource,
                    live_resource,
                )
            if failure:
                add_failure(f"{label}: {failure}")
                continue
        except (NotFoundError, ResourceNotFoundError) as exc:
            add_failure(f"{label}: object or API resource not found ({exc})")
            continue
        except ApiException as exc:
            detail = exc.reason or str(exc)
            add_failure(f"{label}: Kubernetes API error {exc.status} ({detail})")
            continue
        except Exception as exc:
            add_failure(f"{label}: validation error ({exc})")
            continue

        identity = _public_manifest_identity(planned_resource)
        validated_resources.append(identity)
        phase_counts[planned_resource["phase"]]["ValidatedCount"] += 1

    if failure_count:
        hidden = failure_count - len(failures)
        suffix = f"; ... {hidden} additional failure(s)" if hidden else ""
        raise RuntimeError(
            f"Manifest validation failed: validated={len(validated_resources)} "
            f"expected={len(expected)}; " + "; ".join(failures) + suffix
        )

    return {
        "status": "validated",
        "DeploymentToken": deployment_token,
        "ExpectedCount": len(expected),
        "ValidatedCount": len(validated_resources),
        "BaseExpectedCount": phase_counts["base"]["ExpectedCount"],
        "BaseValidatedCount": phase_counts["base"]["ValidatedCount"],
        "PostHelmExpectedCount": phase_counts["post-helm"]["ExpectedCount"],
        "PostHelmValidatedCount": phase_counts["post-helm"]["ValidatedCount"],
        "PhaseCounts": phase_counts,
        "ExpectedResources": expected_resources,
        "ValidatedResources": validated_resources,
    }


def _record_phase_status(phase: str, status: str, message: str) -> None:
    """Record a convergence phase's outcome to SSM (best-effort).

    Mirrors the helm worker's per-chart status (``_record_addon_status``) so
    ``gco stacks addons status`` surfaces the base and post-Helm apply passes
    alongside the charts. Writes ``/<project>/addons/<region>/<phase>`` as a
    small JSON blob. Failures are swallowed — status reporting must never turn a
    successful apply into a failure (or vice versa). Reads PROJECT_NAME / REGION
    from the Lambda environment; a no-op if either is unset.
    """
    project = os.environ.get("PROJECT_NAME")
    region = os.environ.get("REGION")
    if not project or not region:
        return
    import contextlib
    import time as _time

    with contextlib.suppress(Exception):
        boto3.client("ssm").put_parameter(
            Name=f"/{project}/addons/{region}/{phase}",
            Value=json.dumps(
                {
                    "phase": phase,
                    "status": status,
                    "message": message[:1024],
                    "updated_at": int(_time.time()),
                }
            ),
            Type="String",
            Overwrite=True,
        )


def handle_task(event: dict[str, Any]) -> dict[str, Any]:
    """Run an apply or exhaustive manifest-validation Step Functions task."""
    cluster_name = event["ClusterName"]
    region = event["Region"]
    replacements = event.get("ImageReplacements", {})
    action = event.get("Action", "apply_manifests")
    manifests_dir = os.path.join(os.path.dirname(__file__), "manifests")

    if action == "delete_gateway_resources":
        phase = "gateway-teardown"
        try:
            result = _delete_gateway_resources(cluster_name, region)
        except Exception as exc:
            _record_phase_status(phase, "failed", str(exc))
            raise
        _record_phase_status(
            phase,
            "deleted",
            f"deleted={result['DeletedCount']}",
        )
        return result

    if action == "validate_manifests":
        phase = "manifest-validation"
        deployment_token = event.get("DeploymentToken")
        try:
            result = validate_manifests(
                cluster_name,
                region,
                manifests_dir,
                replacements,
                deployment_token,
            )
        except Exception as exc:
            _record_phase_status(phase, "failed", f"token={deployment_token} {exc}")
            raise
        _record_phase_status(
            phase,
            "validated",
            f"token={deployment_token} validated={result['ValidatedCount']} "
            f"expected={result['ExpectedCount']}",
        )
        return result

    if action != "apply_manifests":
        raise ValueError(f"Unsupported task action: {action}")

    post_helm = str(event.get("PostHelm", "false")).lower() == "true"
    phase = "post-helm-manifests" if post_helm else "base-manifests"
    try:
        result = apply_manifests(cluster_name, region, manifests_dir, replacements, post_helm)
    except Exception as exc:
        _record_phase_status(phase, "failed", str(exc))
        raise
    if result.get("FailedCount", 0):
        _record_phase_status(phase, "failed", str(result.get("Failed")))
        raise RuntimeError(
            f"kubectl apply failed (post_helm={post_helm}, "
            f"failed={result.get('FailedCount')}): {result.get('Failed')}"
        )
    if result.get("ExpectedCount") is not None and result.get("AppliedCount") != result.get(
        "ExpectedCount"
    ):
        message = (
            f"apply count mismatch: applied={result.get('AppliedCount')} "
            f"expected={result.get('ExpectedCount')}"
        )
        _record_phase_status(phase, "failed", message)
        raise RuntimeError(message)
    _record_phase_status(
        phase,
        "applied",
        f"applied={result.get('AppliedCount')} expected={result.get('ExpectedCount')} "
        f"skipped={result.get('SkippedCount')}",
    )
    return result


def lambda_handler(event: dict[str, Any], context: Any) -> Any:
    """Main Lambda handler.

    Two entrypoints share this function:

    - **Step Functions task** (the convergence pipeline): the event carries an
      ``Action`` key and is dispatched to :func:`handle_task`, which applies the
      manifests and raises on any failure.
    - **CloudFormation custom resource** (legacy/fallback): the event carries a
      ``RequestType`` and the result is POSTed back to CloudFormation.
    """
    if event.get("Action"):
        logger.info(f"Task event: {json.dumps(event)}")
        return handle_task(event)

    print(f"[HANDLER] Received event type: {event.get('RequestType')}")
    logger.info(f"Received event: {json.dumps(event)}")

    request_type = event["RequestType"]
    physical_resource_id = event.get("PhysicalResourceId", f"kubectl-{event['LogicalResourceId']}")

    try:
        properties = event["ResourceProperties"]
        cluster_name = properties["ClusterName"]
        region = properties["Region"]

        if "LocalZone" in properties:
            # A LocalZoneDrain-<zone> resource: nothing to do until it is
            # deleted, which CloudFormation does before the zone's subnet.
            zone = str(properties["LocalZone"])
            response_data: dict[str, Any] = {"LocalZone": zone}
            if request_type == "Delete":
                drained = drain_local_zone(cluster_name, region, zone)
                response_data.update({key: ",".join(value) for key, value in drained.items()})
            elif request_type not in ("Create", "Update"):
                raise ValueError(f"Unsupported RequestType: {request_type}")
            send_response(event, context, SUCCESS, response_data, physical_resource_id)
            return None

        if request_type == "Create" or request_type == "Update":
            manifests_dir = os.path.join(os.path.dirname(__file__), "manifests")
            replacements = properties.get("ImageReplacements", {})
            # PostHelm: "true" means this is the post-Helm pass — apply only post-helm-* files
            post_helm = properties.get("PostHelm", "false").lower() == "true"
            response_data = apply_manifests(
                cluster_name, region, manifests_dir, replacements, post_helm
            )
            failed_count = int(response_data.get("FailedCount", 0))
            prune_failures = response_data.get("PruneFailures")
            if failed_count > 0 or prune_failures not in (None, "", "None"):
                raise RuntimeError(
                    "Manifest application reported failures: "
                    f"failed_count={failed_count}, failed={response_data.get('Failed', 'unknown')}, "
                    f"prune_failures={prune_failures or 'None'}"
                )
            send_response(event, context, SUCCESS, response_data, physical_resource_id)

        elif request_type == "Delete":
            # Always succeed on delete to prevent stack from getting stuck
            skip_deletion = properties.get("SkipDeletionOnStackDelete", "false").lower() == "true"
            if skip_deletion:
                logger.info("Skipping deletion (SkipDeletionOnStackDelete=true)")
            response_data = {"Status": "Deleted"}
            send_response(event, context, SUCCESS, response_data, physical_resource_id)

        else:
            # CloudFormation only ever sends Create/Update/Delete. Anything else
            # must still get a FAILED callback: silently returning would leave
            # the stack waiting on this resource until its timeout.
            raise ValueError(f"Unsupported RequestType: {request_type}")

    except Exception as e:
        logger.error(f"Error: {e}", exc_info=True)
        # On delete, always return success to prevent stack from getting stuck
        if request_type == "Delete":
            send_response(
                event,
                context,
                SUCCESS,
                {"Status": "Forced success on delete"},
                physical_resource_id,
            )
        else:
            send_response(event, context, FAILED, {}, physical_resource_id, str(e))
