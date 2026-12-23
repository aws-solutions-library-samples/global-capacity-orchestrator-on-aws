"""
Helm Installer Lambda Handler

Installs and manages Helm charts on EKS clusters via CloudFormation Custom Resources.
Supports KEDA and other Helm-based installations.

Features:
- Automatic Helm repo management
- Idempotent install/upgrade operations
- Configurable chart values via CloudFormation properties
- EKS authentication via IAM

Environment Variables:
    CLUSTER_NAME: Name of the EKS cluster
    REGION: AWS region

CloudFormation Properties:
    ClusterName: EKS cluster name
    Region: AWS region
    Charts: Dict of chart configurations to override defaults
    EnabledCharts: List of chart names to enable (overrides charts.yaml)
"""

import contextlib
import copy
import hashlib
import json
import logging
import os
import re
import subprocess
import tempfile
import time
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import boto3
import urllib3
import yaml
from eks_bearer_token import eks_bearer_token

# <pyflowchart-code-diagram> BEGIN - auto-inserted, do not edit
# Flowchart(s) generated from this file:
#   * ``lambda_handler`` -> ``diagrams/code_diagrams/lambda/helm-installer/handler.lambda_handler.html``
#     (PNG: ``diagrams/code_diagrams/lambda/helm-installer/handler.lambda_handler.png``)
#   * ``handle_task`` -> ``diagrams/code_diagrams/lambda/helm-installer/handler.handle_task.html``
#     (PNG: ``diagrams/code_diagrams/lambda/helm-installer/handler.handle_task.png``)
#   * ``validate_releases`` -> ``diagrams/code_diagrams/lambda/helm-installer/handler.validate_releases.html``
#     (PNG: ``diagrams/code_diagrams/lambda/helm-installer/handler.validate_releases.png``)
# After changing one of these functions, run ``python diagrams/generate.py --code-only``.
# <pyflowchart-code-diagram> END


logger = logging.getLogger()
logger.setLevel(logging.INFO)

SUCCESS = "SUCCESS"
FAILED = "FAILED"

# ---------------------------------------------------------------------------
# Tunables
# ---------------------------------------------------------------------------

# Maximum number of install/upgrade attempts for each chart. Some charts
# (e.g. cert-manager, NVIDIA operators) depend on admission webhooks or
# CRDs that briefly flap during cluster bring-up, and a single retry often
# clears those transient failures. Raise this if you see persistent retry
# exhaustion in the logs; lower it for faster feedback in local testing.
HELM_INSTALL_MAX_RETRIES = 3

# Seconds to wait between failed chart attempts. Sized to give the EKS
# control plane time to stabilise (webhook endpoints coming up, API
# server throttling clearing) without dragging CloudFormation custom
# resource completion beyond its 15-minute timeout.
HELM_INSTALL_RETRY_DELAY_SECONDS = 30

# Delete is a synchronous CloudFormation custom-resource operation with a
# one-hour ceiling. Ordinary releases get a 60-second Helm deadline and a
# 75-second process cap so each state-machine task fits its two-minute slot.
# LBC receives a dedicated four-minute Helm deadline because it must remove
# controller webhooks and finalizers after every Gateway-owned ALB is gone,
# and KEDA a three-minute one (see KEDA_UNINSTALL_TIMEOUT below).
HELM_UNINSTALL_TIMEOUT = "60s"
HELM_UNINSTALL_COMMAND_TIMEOUT_SECONDS = 75
LBC_CHART_NAME = "aws-load-balancer-controller"
LBC_UNINSTALL_TIMEOUT = "4m"
LBC_UNINSTALL_COMMAND_TIMEOUT_SECONDS = 270

# KEDA's Helm release owns CRDs whose instances carry operator-managed
# finalizers. The release lookup (10 s), four bounded discovery calls (40 s),
# two ordered deletion calls (110 s) and the final Helm uninstall (195 s) fit
# inside the dedicated six-minute KEDA task. ``helm uninstall --wait`` also
# waits for the API server to finalize the release's CRDs, and KEDA is the
# last chart in the teardown chain, uninstalled seconds after every earlier
# chart deleted its own. On a live two-Region teardown the ordinary 60-second
# deadline ran out with clustertriggerauthentications.keda.sh still
# Terminating, although the release itself was already gone, and the
# stack-delete retry then cost a full 16-minute drain. KEDA therefore gets a
# dedicated three-minute deadline.
KEDA_CHART_NAME = "keda"
KEDA_UNINSTALL_TIMEOUT = "3m"
KEDA_UNINSTALL_COMMAND_TIMEOUT_SECONDS = 195
#: Charts whose uninstall gets a dedicated Helm deadline and process cap.
_UNINSTALL_DEADLINES: dict[str, tuple[str, int]] = {
    LBC_CHART_NAME: (LBC_UNINSTALL_TIMEOUT, LBC_UNINSTALL_COMMAND_TIMEOUT_SECONDS),
    KEDA_CHART_NAME: (KEDA_UNINSTALL_TIMEOUT, KEDA_UNINSTALL_COMMAND_TIMEOUT_SECONDS),
}
KEDA_API_GROUPS = ("keda.sh", "eventing.keda.sh")
KUEUE_API_GROUPS = ("kueue.x-k8s.io",)
# Argo CD Applications carry the resources finalizer when their author asked
# for cascading deletes; the application controller must still be running to
# honor it (and to release AppProjects), so they go before the chart.
ARGOCD_API_GROUPS = ("argoproj.io",)
# Crossplane: usages first (they block deletion of what they protect), then
# operations, then composite definitions and compositions — deleting an XRD
# makes Crossplane delete every composite resource of that kind and its
# composed resources — and the packages (functions, providers) last.
CROSSPLANE_API_GROUPS = (
    "protection.crossplane.io",
    "ops.crossplane.io",
    "apiextensions.crossplane.io",
    "pkg.crossplane.io",
)
#: Charts whose controllers attach finalizers to their custom resources.
#: Their instances must be deleted BEFORE ``helm uninstall`` removes the
#: controller — uninstalling first leaves finalizer-bearing objects that
#: nothing can clear, wedging CRD deletion (kueue: caught live by release
#: validation run sched241-350ffc7d, where the default gco-cluster-queue /
#: gco-default-flavor objects deadlocked teardown).
#: Slinky: the slurm chart is nothing but custom resources (Controller,
#: NodeSet, RestApi, LoginSet, Accounting, Token). The operator drains a
#: NodeSet's Slurm nodes and clears the finalizers it holds on them only while
#: it runs, and the worker PDBs it creates would otherwise outlive the
#: release; the operator chart itself (slinky-slurm-operator) installs later
#: in teardown order and needs nothing.
SLINKY_API_GROUPS = ("slinky.slurm.net",)
#: Prometheus Operator: from v0.96.0 its StatusForConfigurationResources gate
#: is on by default, and the operator then holds a
#: ``monitoring.coreos.com/status-cleanup`` finalizer on every Prometheus,
#: PrometheusAgent, Alertmanager and ThanosRuler it reconciles, removing it
#: only once it has cleared that workload from the status of the configuration
#: resources (ServiceMonitors and the like) it selected. ``helm uninstall``
#: deletes the operator's Deployment before the release's custom resources
#: (Helm deletes custom kinds last), so the operator was gone half a second
#: before its Prometheus and Alertmanager were deleted, both stayed
#: Terminating, and the uninstall's wait timed out (PR #637 release run).
PROMETHEUS_OPERATOR_API_GROUPS = ("monitoring.coreos.com",)
#: The cleanup runs only while GCO's own release of the chart exists (see
#: ``uninstall_chart``): when it does, GCO's controller is the one reconciling
#: these groups. KEDA's and Kueue's uninstall, and that of the Slinky operator
#: paired with the slurm chart, delete their CRDs and with them every instance
#: cluster-wide, and Crossplane runs once per cluster, so those charts' cleanup
#: covers every namespace.
CHART_CUSTOM_RESOURCE_API_GROUPS: dict[str, tuple[str, ...]] = {
    "keda": KEDA_API_GROUPS,
    "kueue": KUEUE_API_GROUPS,
    "argocd": ARGOCD_API_GROUPS,
    "crossplane": CROSSPLANE_API_GROUPS,
    "slinky-slurm": SLINKY_API_GROUPS,
    "kube-prometheus-stack": PROMETHEUS_OPERATOR_API_GROUPS,
}
#: Charts whose cleanup stays inside the release namespace and leaves every
#: cluster-scoped type alone. GCO runs Argo CD in namespaced mode
#: (``createClusterRoles: false``), so its controller reconciles only the
#: Applications and AppProjects in its own namespace, its CRDs stay on
#: uninstall, and ``argoproj.io`` is also the group of Argo Workflows,
#: Rollouts and Events, whose objects elsewhere are not GCO's.
#: kube-prometheus-stack's Prometheus and Alertmanager live in its release
#: namespace, the Prometheus Operator's CRDs stay on uninstall (GCO applies
#: them itself), and a workload in another namespace is not GCO's.
CHART_CUSTOM_RESOURCES_IN_RELEASE_NAMESPACE: frozenset[str] = frozenset(
    {"argocd", "kube-prometheus-stack"}
)
#: Charts whose cleanup deletes only these types (``plural.group``) of their
#: API groups: the ones the controller holds a finalizer on. The Prometheus
#: Operator's configuration resources (ServiceMonitors, PodMonitors,
#: PrometheusRules, ScrapeConfigs) carry none, and GCO's own and an
#: operator's share the release namespace with the chart's.
CHART_CUSTOM_RESOURCE_TYPES: dict[str, frozenset[str]] = {
    "kube-prometheus-stack": frozenset(
        {
            "prometheuses.monitoring.coreos.com",
            "prometheusagents.monitoring.coreos.com",
            "alertmanagers.monitoring.coreos.com",
            "thanosrulers.monitoring.coreos.com",
        }
    ),
}
#: Resource types (``plural.group``) or whole API groups that a chart's
#: cleanup deletes in a pass of their own, once every other type of the same
#: scope is gone: one ``kubectl delete`` issues its deletes in order but
#: waits for all of them together, so order alone is not enough. Argo CD's
#: application controller looks an Application's AppProject up before it
#: processes the resources finalizer and gives up while the project is
#: missing; deleting the projects in the same call as the Applications stalls
#: the cascade until the wait times out and the finalizers are stripped,
#: which can leave the synced workloads behind (caught by
#: integration:kind:platform-addons). Crossplane's packages (the functions
#: and providers) go once the definitions and Compositions are gone.
CHART_CUSTOM_RESOURCES_DELETED_LAST: dict[str, frozenset[str]] = {
    "argocd": frozenset({"appprojects.argoproj.io"}),
    "crossplane": frozenset({"pkg.crossplane.io"}),
}
KEDA_CUSTOM_RESOURCE_DELETE_TIMEOUT = "45s"
KEDA_CUSTOM_RESOURCE_COMMAND_TIMEOUT_SECONDS = 55
KEDA_CUSTOM_RESOURCE_DISCOVERY_TIMEOUT_SECONDS = 10
CUSTOM_RESOURCE_FINALIZER_STRIP_TIMEOUT_SECONDS = 30
# ``helm status`` before a custom-resource cleanup: one Secret list against the
# API server, capped like a discovery call.
HELM_RELEASE_LOOKUP_TIMEOUT_SECONDS = 10

# Stored-version migration before a chart upgrade (``stored_version_migration``
# in charts.yaml, see ``_migrate_stored_versions``). One kubectl call lists or
# patches; a patch call covers up to 100 objects of one namespace, like
# upstream Kueue's hack/migrate-to-v1beta2.sh. The whole step must leave the
# upgrade its full HELM_CMD_TIMEOUT_SECONDS (780 s) inside the 15-minute
# Lambda, so it stops after 90 s; a CRD it finished stays finished, and the
# state machine's retry picks up the rest.
STORED_VERSION_MIGRATION_COMMAND_TIMEOUT_SECONDS = 60
STORED_VERSION_MIGRATION_BATCH_SIZE = 100
STORED_VERSION_MIGRATION_BUDGET_SECONDS = 90
#: Object failures quoted in a failed migration's message.
STORED_VERSION_MIGRATION_REPORTED_FAILURES = 5

# Validation intentionally has tighter command caps than chart installation:
# these are read-only convergence checks and should never consume an entire
# Lambda invocation when the API server or a Helm storage backend is wedged.
HELM_VALIDATION_COMMAND_TIMEOUT_SECONDS = 120
HELM_VALIDATION_TOTAL_TIMEOUT_SECONDS = 780
KUBECTL_VALIDATION_COMMAND_TIMEOUT_SECONDS = 120
# Service endpoint readiness is polled (it is a convergence condition); every
# other validation dimension stays single-shot within the shared deadline.
ENDPOINT_READINESS_POLL_SECONDS = 10.0
KUBECTL_VALIDATION_REQUEST_TIMEOUT = "30s"
MAX_VALIDATION_DIAGNOSTIC_CHARS = 2048
_HELM_RELEASE_NOT_FOUND = "Error: release: not found"


@dataclass(frozen=True)
class _PinnedManifestBundle:
    """One remotely hosted manifest whose bytes and inventory are immutable."""

    name: str
    url: str
    size: int
    sha256: str
    object_count: int
    crd_count: int
    #: ``(annotation, value)`` every CRD in the bundle carries, required on
    #: the pinned file and on the live CRDs during release validation, so the
    #: validation proves the cluster runs this release of the definitions.
    version_annotation: tuple[str, str] | None = None
    #: For CRDs with no release marker: release validation also requires each
    #: live CRD to list the pinned versions with the same served and storage
    #: flags, and each version's schema to match the pinned file in every
    #: keyword except descriptions (see :func:`_crd_schema_shape`).
    match_live_schema: bool = False


def _construct_value_tag(_loader: Any, node: yaml.Node) -> str:
    """Construct YAML 1.1's ``=`` value-tag scalar as the plain string it is."""
    return str(node.value)


def _manifest_loader_on(base: type[Any]) -> type[Any]:
    """A safe loader on ``base`` that reads a bare ``=`` scalar as the string ``"="``.

    YAML 1.1 resolves an unquoted ``=`` to ``tag:yaml.org,2002:value``, which
    PyYAML's safe constructors reject, so ``yaml.safe_load_all`` fails on the
    Prometheus Operator's AlertmanagerConfig CRD (its ``matchType`` enum lists
    ``- =``). Go's YAML parser, used by kubectl and the API server, reads the
    string ``"="``; this loader does the same and nothing else.
    """
    loader: type[Any] = type("_ManifestLoader", (base,), {"__doc__": _manifest_loader_on.__doc__})
    loader.add_constructor("tag:yaml.org,2002:value", _construct_value_tag)
    return loader


#: On libyaml's C parser when the PyYAML wheel ships it (``CSafeLoader``,
#: with the same safe constructors): release validation parses all 11 MB of
#: pinned CRD files, which took 8.8 s with the pure-Python parser and 0.8 s
#: with libyaml, with identical results for every pinned file.
_ManifestLoader = _manifest_loader_on(getattr(yaml, "CSafeLoader", yaml.SafeLoader))


def _load_manifest_documents(text: str) -> list[Any]:
    """Parse every YAML document of a manifest with :data:`_ManifestLoader`."""
    return list(yaml.load_all(text, Loader=_ManifestLoader))


PINNED_GATEWAY_CRD_BUNDLES = (
    # Controller v3.8.0 is built against Gateway API v1.6.0 and requires the
    # CRDs to be updated BEFORE the controller (release notes: upgrading the
    # controller first silently disables gateway reconciliation until the
    # CRDs catch up — exactly the stale-Accepted failure the 2026-08 live
    # validation caught under the v1.5.0 bundle). Keep these two bundles,
    # PINNED_LBC_CRD_BUNDLES below and the aws-load-balancer-controller chart
    # version in charts.yaml in lockstep when bumping either.
    _PinnedManifestBundle(
        name="gateway-api-standard-v1.6.0",
        url=(
            "https://github.com/kubernetes-sigs/gateway-api/releases/download/"
            "v1.6.0/standard-install.yaml"
        ),
        size=1_170_953,
        sha256="a557172e8348f758479e9ee4000bbbb4b4aa48302a6b73461823ea5349bad56d",
        object_count=12,
        crd_count=10,
    ),
    _PinnedManifestBundle(
        name="aws-lbc-gateway-v3.8.0",
        url=(
            "https://raw.githubusercontent.com/kubernetes-sigs/"
            "aws-load-balancer-controller/v3.8.0/config/crd/gateway/gateway-crds.yaml"
        ),
        size=138_999,
        sha256="ed9c88bb46ff45cf593253848160447264c6b9e2f4ffcd0e241c89a92ddb5fdd",
        object_count=3,
        crd_count=3,
    ),
)

# kube-prometheus-stack keeps the Prometheus Operator's CRDs in its crds/
# directory, which Helm installs on the first install and never upgrades, so
# the installer applies them itself before the chart's ``helm upgrade
# --install`` and Helm runs with ``--skip-crds`` (``skip_crds: true`` in
# charts.yaml). The chart's own ``crds.upgradeJob`` would pull an unpinned
# BusyBox and kubectl. Chart 96.9.3 ships Operator v0.96.0 (its appVersion),
# and its charts/crds/crds/ files are the Operator's v0.96.0
# example/prometheus-operator-crd/ files below plus a one-line source comment,
# the files the chart's upgrade notes apply. Bump the chart and these bundles
# together: a test fails when charts.yaml names another chart version.
KUBE_PROMETHEUS_STACK_CHART_NAME = "kube-prometheus-stack"
PROMETHEUS_OPERATOR_CRDS_CHART_VERSION = "96.9.3"
PROMETHEUS_OPERATOR_VERSION = "0.96.0"


def _prometheus_operator_crd(plural: str, size: int, sha256: str) -> _PinnedManifestBundle:
    """One single-CRD file of the pinned Prometheus Operator release."""
    return _PinnedManifestBundle(
        name=f"prometheus-operator-v{PROMETHEUS_OPERATOR_VERSION}-{plural}",
        url=(
            "https://raw.githubusercontent.com/prometheus-operator/prometheus-operator/"
            f"v{PROMETHEUS_OPERATOR_VERSION}/example/prometheus-operator-crd/"
            f"monitoring.coreos.com_{plural}.yaml"
        ),
        size=size,
        sha256=sha256,
        object_count=1,
        crd_count=1,
        version_annotation=("operator.prometheus.io/version", PROMETHEUS_OPERATOR_VERSION),
    )


PINNED_PROMETHEUS_OPERATOR_CRD_BUNDLES = (
    _prometheus_operator_crd(
        "alertmanagerconfigs",
        817_785,
        "81503f56139c49e16749d7c4be3133f0148f352defd09d168314c5400d764c24",
    ),
    _prometheus_operator_crd(
        "alertmanagers",
        650_929,
        "b92033572885a807a6618d157788231d30624c129239899e4288e4ccb2e50565",
    ),
    _prometheus_operator_crd(
        "podmonitors",
        75_185,
        "c5c36f8972d1a4e61a1c24394c401fbb2b872698e7630268aff3dae9a303a86c",
    ),
    _prometheus_operator_crd(
        "probes",
        72_575,
        "466895f5165ec1c4d85f23188c4fe6d81bbcd9ac344f16cb50ff0a3ce325f8c6",
    ),
    _prometheus_operator_crd(
        "prometheusagents",
        734_480,
        "3f1afc2a9f20f1082c4075eb0c16c7eff9efc7a197f1bf57727fa273b95acb39",
    ),
    _prometheus_operator_crd(
        "prometheuses",
        867_690,
        "0424ba0bb7e0e3c1a7063de66c9d1e1a14cefa631dc54c8f920c4d9e11d8baaa",
    ),
    _prometheus_operator_crd(
        "prometheusrules",
        13_110,
        "775f47be1659f21f355b356c118a077ea10802eecb766991d02affdf6d5cc8ef",
    ),
    _prometheus_operator_crd(
        "scrapeconfigs",
        733_372,
        "42e47b0e66c526b3a8e22c6934d01dd708fe858b2d900ca2989e7979273d1c5e",
    ),
    _prometheus_operator_crd(
        "servicemonitors",
        76_790,
        "df0799848d7fcb2beb7c58fbb9443f532a472f55ea12935344c5af8737a3ca75",
    ),
    _prometheus_operator_crd(
        "thanosrulers",
        627_954,
        "77fc2f79f448058bae2ba42c2fd913cf39ef1c69d61fd0c7e78e5be2e24fe5ab",
    ),
)

# Kubeflow Trainer installs JobSet as a subchart (``jobset.install: true``),
# and the JobSet chart keeps its one CRD in its crds/ directory, which Helm
# installs on the first install and never upgrades: a cluster first deployed
# with Trainer 2.3.0 (JobSet chart 0.12.0) kept the 0.12.0 CRD under the
# 0.13.0 controller of Trainer 2.4.0, and the API server silently pruned
# every field 0.13.0 added. The installer therefore applies the CRD itself
# before the chart's ``helm upgrade --install`` and Helm runs with
# ``--skip-crds`` (``skip_crds: true`` in charts.yaml), as for
# kube-prometheus-stack. Trainer 2.4.0 bundles JobSet chart 0.13.0, and its
# charts/jobset/crds/jobset.x-k8s.io_jobsets.yaml is byte-identical to the
# file below (and to config/components/crd/bases/ at the same tag); the
# release has no CRD-only asset. The CRD carries no JobSet release
# annotation, and controller-gen's version annotation (v0.22.0 here, v0.17.2
# in JobSet 0.12.0) can be shared by other JobSet releases, so release
# validation also compares the live CRD's schema with this file
# (``match_live_schema``).
# Bump the Trainer chart and this bundle together: a test fails when
# charts.yaml names another Trainer version, and the online chart validation
# compares the bundle with the chart's file.
KUBEFLOW_TRAINER_CHART_NAME = "kubeflow-trainer"
JOBSET_CRDS_CHART_VERSION = "2.4.0"
JOBSET_VERSION = "0.13.0"
PINNED_JOBSET_CRD_BUNDLES = (
    _PinnedManifestBundle(
        name=f"jobset-v{JOBSET_VERSION}-jobsets",
        url=(
            "https://raw.githubusercontent.com/kubernetes-sigs/jobset/"
            f"v{JOBSET_VERSION}/charts/jobset/crds/jobset.x-k8s.io_jobsets.yaml"
        ),
        size=891_301,
        sha256="bb57e38d9aa66842fb317a2a8bb48c2adee2d0a84d6c6c69b36f797b4e21bd17",
        object_count=1,
        crd_count=1,
        version_annotation=("controller-gen.kubebuilder.io/version", "v0.22.0"),
        match_live_schema=True,
    ),
)

# The aws-load-balancer-controller chart's crds/ holds two files: the
# controller's gateway CRDs (the aws-lbc-gateway bundle above) and crds.yaml,
# its TargetGroupBinding, IngressClassParams, ALBTargetControlConfig and
# GlobalAccelerator CRDs. Helm installed crds.yaml once, so a cluster kept the
# copy of the chart it was first deployed with: every chart GCO pinned since
# 3.4.2 ships all four CRDs at the same versions, but 3.6.0 added the
# TargetGroupBinding field registerTargetsWithPodAvailabilityZone, 3.7.0 the
# GENEVE target group protocol and 3.8.0 the QUIC connection ID encryption
# fields (spec.quicCidEncryptionKeyDelivery, status.quicCidEncryption). The
# installer applies chart 3.8.0's file (the upstream file at the v3.8.0 tag,
# byte-identical) with the gateway bundles, and Helm runs with
# ``--skip-crds``. Its CRDs keep controller-gen v0.19.0 in every one of those
# charts, so release validation compares the live schemas
# (``match_live_schema``). Bump with the chart and PINNED_GATEWAY_CRD_BUNDLES.
LBC_CRDS_CHART_VERSION = "3.8.0"
PINNED_LBC_CRD_BUNDLES = (
    _PinnedManifestBundle(
        name=f"aws-lbc-v{LBC_CRDS_CHART_VERSION}-crds",
        url=(
            "https://raw.githubusercontent.com/kubernetes-sigs/aws-load-balancer-controller/"
            f"v{LBC_CRDS_CHART_VERSION}/helm/aws-load-balancer-controller/crds/crds.yaml"
        ),
        size=73_091,
        sha256="714de8a3ccc3985952c83f30f2b6c741d6cf2e8cc299c80073b188147a5bb1d4",
        object_count=4,
        crd_count=4,
        match_live_schema=True,
    ),
)

# The kuberay-operator chart keeps the RayCluster, RayJob, RayService and
# RayCronJob CRDs in its crds/ directory, so a cluster kept the CRDs of the
# chart it was first deployed with (1.6.1 for the first GCO release) under
# every later operator. The installer applies chart 1.8.0's four files, the
# upstream files at the v1.8.0 tag byte for byte, waits for Established, and
# Helm runs with ``--skip-crds``. Each CRD serves the same versions as in
# 1.6.1 through 1.7.1 (v1, the storage version, and v1alpha1 except
# RayCronJob), so nothing needs a stored-version migration. All of them carry
# controller-gen v0.16.5 since 1.6.1, so release validation compares the live
# schemas (``match_live_schema``). Bump the chart and these bundles together.
KUBERAY_CHART_NAME = "kuberay-operator"
KUBERAY_CRDS_CHART_VERSION = "1.8.0"


def _kuberay_crd(plural: str, size: int, sha256: str) -> _PinnedManifestBundle:
    """One CRD file of the pinned kuberay-operator chart, from the upstream tag."""
    return _PinnedManifestBundle(
        name=f"kuberay-v{KUBERAY_CRDS_CHART_VERSION}-{plural}",
        url=(
            "https://raw.githubusercontent.com/ray-project/kuberay/"
            f"v{KUBERAY_CRDS_CHART_VERSION}/helm-chart/kuberay-operator/crds/ray.io_{plural}.yaml"
        ),
        size=size,
        sha256=sha256,
        object_count=1,
        crd_count=1,
        match_live_schema=True,
    )


PINNED_KUBERAY_CRD_BUNDLES = (
    _kuberay_crd(
        "rayclusters",
        966_922,
        "f5c8e7119844c045d8a5503e68a6096be1cd776003ae7bbbaef253593a78b61a",
    ),
    _kuberay_crd(
        "raycronjobs",
        855_615,
        "111308fb86bdb250aead6e0b515ed843e0ad67ab8996a74e31dcc0d8673ee2d6",
    ),
    _kuberay_crd(
        "rayjobs",
        1_437_754,
        "2bae65f8772117ab673c59f68f4c6441bf655d16f482035078cb852aead63876",
    ),
    _kuberay_crd(
        "rayservices",
        1_073_053,
        "429a82d0569d2e05920c175005ff4e9ea875700902ac4ba6efc1af7ae612e578",
    ),
)

#: The pinned bundles that stand in for each ``skip_crds`` chart's Helm crds/
#: directory, its enabled subcharts' included. The online chart validation
#: requires their CRDs to be exactly those ``helm template --include-crds``
#: adds to the chart's render. The Gateway API standard CRDs
#: (``PINNED_GATEWAY_CRD_BUNDLES[0]``) are not in the controller's chart; the
#: installer applies them as its prerequisite.
CHART_CRDS_DIRECTORY_BUNDLES: dict[str, tuple[_PinnedManifestBundle, ...]] = {
    LBC_CHART_NAME: (*PINNED_GATEWAY_CRD_BUNDLES[1:], *PINNED_LBC_CRD_BUNDLES),
    KUBE_PROMETHEUS_STACK_CHART_NAME: PINNED_PROMETHEUS_OPERATOR_CRD_BUNDLES,
    KUBEFLOW_TRAINER_CHART_NAME: PINNED_JOBSET_CRD_BUNDLES,
    KUBERAY_CHART_NAME: PINNED_KUBERAY_CRD_BUNDLES,
}
#: Every pinned bundle, the list the image build bakes (``bake_crd_bundles``).
#: A test requires it to hold each ``PINNED_*_CRD_BUNDLES`` tuple and to name
#: no bundle twice.
ALL_PINNED_CRD_BUNDLES: tuple[_PinnedManifestBundle, ...] = (
    *PINNED_GATEWAY_CRD_BUNDLES,
    *PINNED_LBC_CRD_BUNDLES,
    *PINNED_PROMETHEUS_OPERATOR_CRD_BUNDLES,
    *PINNED_JOBSET_CRD_BUNDLES,
    *PINNED_KUBERAY_CRD_BUNDLES,
)
#: The directory the installer image carries every pinned bundle in, as
#: ``<bundle name>.yaml``. The Dockerfile sets it and bakes the files there at
#: build time, so the installer reads them from its image and downloads none
#: at run time. Unset or empty (unit tests, the online chart validation,
#: local tooling), the installer downloads them from their URLs.
CRD_BUNDLE_DIRECTORY_ENV = "GCO_CRD_BUNDLE_DIR"
#: A failed build-time download (an HTTP status other than 200, a connection
#: or read error) is retried, with the delay doubling from the first one.
CRD_BUNDLE_BAKE_ATTEMPTS = 4
CRD_BUNDLE_BAKE_FIRST_RETRY_DELAY_SECONDS = 5.0
CRD_BUNDLE_HTTP_CONNECT_TIMEOUT_SECONDS = 5
CRD_BUNDLE_HTTP_READ_TIMEOUT_SECONDS = 45
CRD_BUNDLE_HTTP_MAX_REDIRECTS = 3
CRD_BUNDLE_APPLY_COMMAND_TIMEOUT_SECONDS = 180
# ``kubectl wait`` for Established after an apply. Below the per-request
# ``--request-timeout`` (30s) so the wait, not a cut request, ends a stall.
CRD_ESTABLISHED_TIMEOUT = "25s"
CRD_ESTABLISHED_COMMAND_TIMEOUT_SECONDS = 40
# The API server stores a CRD it has just created with ``status.conditions:
# null`` until its controllers write the first condition. ``kubectl wait``
# does not wait through that: it reads the field, fails at once with this
# error, and exits non-zero. A wait that failed with it is run again after a
# short delay, at most this many times in all.
CRD_CONDITIONS_UNSET_ERROR = ".status.conditions accessor error"
CRD_ESTABLISHED_WAIT_ATTEMPTS = 5
CRD_ESTABLISHED_RETRY_DELAY_SECONDS = 1.0


class _ValidationTimeout(RuntimeError):
    """A systemic command/budget timeout that should stop further release checks."""


def _validation_command_timeout(deadline: float, cap: int) -> int:
    """Cap one command to both its normal limit and the invocation-wide budget."""
    remaining = deadline - time.monotonic()
    if remaining < 1:
        raise _ValidationTimeout("Helm validation exhausted its invocation-wide time budget")
    return min(cap, max(1, int(remaining)))


def _bounded_diagnostic(value: Any, limit: int = MAX_VALIDATION_DIAGNOSTIC_CHARS) -> str:
    """Return useful subprocess/error text without emitting unbounded payloads."""
    text = str(value).strip()
    if not text:
        return "<empty>"
    if len(text) <= limit:
        return text
    return f"{text[:limit]}... [truncated {len(text) - limit} chars]"


def _record_addon_status(chart_name: str, status: str, message: str) -> None:
    """Record a single chart's install outcome to SSM (best-effort).

    Writes ``/<project>/addons/<region>/<chart>`` as a small JSON blob so the
    add-on layer's health is observable out-of-band — decoupled from the
    CloudFormation rollback path. Read back via ``gco stacks addons-status``.
    Failures here are swallowed: status reporting must never turn a successful
    install into a failure (or vice versa).
    """
    project = os.environ.get("PROJECT_NAME")
    region = os.environ.get("REGION")
    if not project or not region:
        return
    import contextlib
    import time as _time

    with contextlib.suppress(Exception):
        boto3.client("ssm").put_parameter(
            Name=f"/{project}/addons/{region}/{chart_name}",
            Value=json.dumps(
                {
                    "chart": chart_name,
                    "status": status,
                    "message": message[:1024],
                    "updated_at": int(_time.time()),
                }
            ),
            Type="String",
            Overwrite=True,
        )


# Load default chart configurations
CHARTS_CONFIG_PATH = Path(__file__).parent / "charts.yaml"


def load_charts_config() -> dict[str, Any]:
    """Load chart configurations from charts.yaml."""
    if CHARTS_CONFIG_PATH.exists():
        with open(CHARTS_CONFIG_PATH, encoding="utf-8") as f:
            loaded = yaml.safe_load(f)
            return loaded if isinstance(loaded, dict) else {"charts": {}}
    return {"charts": {}}


def send_response(
    event: dict[str, Any],
    context: Any,
    status: str,
    data: dict[str, Any],
    physical_id: str,
    reason: str | None = None,
) -> None:
    """Send response to CloudFormation."""
    body = {
        "Status": status,
        "Reason": reason or f"See CloudWatch Log Stream: {context.log_stream_name}",
        "PhysicalResourceId": physical_id,
        "StackId": event["StackId"],
        "RequestId": event["RequestId"],
        "LogicalResourceId": event["LogicalResourceId"],
        "Data": data,
    }

    logger.info(f"Sending response: {json.dumps(data)}")

    # Timeout is for the CFN response callback (HTTP PUT to S3 presigned URL),
    # not for Helm chart installation. Helm installs use subprocess with --timeout 10m.
    http = urllib3.PoolManager()
    try:
        http.request(
            "PUT",
            event["ResponseURL"],
            body=json.dumps(body).encode("utf-8"),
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


def configure_kubeconfig(cluster_name: str, region: str) -> str:
    """Configure kubeconfig for EKS cluster and return path."""
    eks = boto3.client("eks", region_name=region)
    cluster = eks.describe_cluster(name=cluster_name)["cluster"]

    # Create kubeconfig
    kubeconfig = {
        "apiVersion": "v1",
        "kind": "Config",
        "clusters": [
            {
                "name": cluster_name,
                "cluster": {
                    "server": cluster["endpoint"],
                    "certificate-authority-data": cluster["certificateAuthority"]["data"],
                },
            }
        ],
        "contexts": [
            {
                "name": cluster_name,
                "context": {
                    "cluster": cluster_name,
                    "user": cluster_name,
                },
            }
        ],
        "current-context": cluster_name,
        "users": [
            {
                "name": cluster_name,
                "user": {
                    "token": get_eks_token(cluster_name, region),
                },
            }
        ],
    }

    # Write kubeconfig to temp file using secure method
    fd, kubeconfig_path = tempfile.mkstemp(suffix=".yaml")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            yaml.dump(kubeconfig, f)
    except Exception:
        # ``fdopen`` owns and normally closes the descriptor. Suppress a
        # possible EBADF here, but always remove a partially-written credential
        # file before propagating the original error.
        with contextlib.suppress(OSError):
            os.close(fd)
        with contextlib.suppress(OSError):
            os.remove(kubeconfig_path)
        raise

    return kubeconfig_path


def run_helm(
    args: list[str],
    kubeconfig: str,
    env: dict[str, str] | None = None,
    command_timeout_seconds: int | None = None,
    log_output: bool = True,
) -> tuple[int, str, str]:
    """Run helm command with kubeconfig.

    Returns ``(returncode, stdout, stderr)``. A subprocess timeout is mapped
    to ``(-1, "", "timeout: ...")`` so callers get a uniform failure contract
    and can branch on the return code instead of wrapping every invocation in
    ``try: ... except subprocess.TimeoutExpired``. This matters because
    ``helm ... --wait`` can block on operator reconciliation; without this
    mapping a single stuck release would crash the Lambda past the outer
    ``except Exception`` and fail the whole retry loop.

    ``command_timeout_seconds`` lets synchronous stack deletion use a tighter,
    provable bound than create/update without changing the latter's 13-minute
    allowance.
    """
    cmd = ["helm", *args]

    helm_env = os.environ.copy()
    helm_env["KUBECONFIG"] = kubeconfig
    # Lambda has read-only filesystem except /tmp
    helm_env["HELM_CACHE_HOME"] = "/tmp/.helm/cache"  # nosec B108  # Lambda runtime requires /tmp for writable storage
    helm_env["HELM_CONFIG_HOME"] = "/tmp/.helm/config"  # nosec B108  # Lambda runtime requires /tmp for writable storage
    helm_env["HELM_DATA_HOME"] = "/tmp/.helm/data"  # nosec B108  # Lambda runtime requires /tmp for writable storage
    if env:
        helm_env.update(env)

    logger.info(f"Running: {' '.join(cmd)}")

    # Subprocess wall-clock cap. This MUST be >= helm's own ``--timeout`` (10m)
    # below, otherwise a legitimately-slow install (e.g. a cold NVIDIA operator
    # image pull) gets SIGKILLed by Python before helm's own deadline and a
    # would-succeed install is reported as a failure. Each chart now runs in its
    # own Step Functions task / Lambda invocation, so this can safely approach
    # the per-invocation Lambda limit; retries are handled at the state-machine
    # level. Override with HELM_CMD_TIMEOUT_SECONDS.
    cmd_timeout = (
        command_timeout_seconds
        if command_timeout_seconds is not None
        else int(os.environ.get("HELM_CMD_TIMEOUT_SECONDS", "780"))
    )

    try:
        result = subprocess.run(  # nosemgrep: dangerous-subprocess-use-audit - cmd is ["helm"] + static args list; helm_env is a controlled copy of os.environ, no shell=True
            cmd,
            capture_output=True,
            text=True,
            env=helm_env,
            timeout=cmd_timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        logger.warning(f"helm subprocess timed out after {exc.timeout}s: {' '.join(cmd)}")
        return -1, "", f"timeout: helm command exceeded {exc.timeout}s"

    if log_output and result.stdout:
        logger.info(f"stdout: {_bounded_diagnostic(result.stdout, 4096)}")
    if log_output and result.stderr:
        logger.warning(f"stderr: {_bounded_diagnostic(result.stderr, 4096)}")

    return result.returncode, result.stdout, result.stderr


def _autoscaled_scale_targets(values: dict[str, Any]) -> set[tuple[str, str]]:
    """Return ``(kind, name)`` of every KEDA ScaledObject target in ``extraObjects``."""
    targets: set[tuple[str, str]] = set()
    extra_objects = values.get("extraObjects")
    if not isinstance(extra_objects, list):
        return targets
    for obj in extra_objects:
        if not isinstance(obj, dict) or obj.get("kind") != "ScaledObject":
            continue
        spec = obj.get("spec")
        ref = spec.get("scaleTargetRef") if isinstance(spec, dict) else None
        if isinstance(ref, dict) and ref.get("name"):
            targets.add((str(ref.get("kind", "")), str(ref["name"])))
    return targets


def _carry_live_autoscaled_replicas(
    config: dict[str, Any], values: dict[str, Any], namespace: str, kubeconfig: str
) -> dict[str, Any]:
    """Return the chart values with each autoscaled object's live ``spec.replicas``.

    Helm applies server-side. A field another field manager has set to a
    different value is a conflict, and one conflict fails the whole upgrade:
    with the Slurm cluster scaled up by KEDA, a deploy died on ``conflict with
    "keda" with subresource "scale" ... .spec.replicas`` (observed live,
    2026-10-28). The chart renders ``replicas`` unconditionally and the CRD
    defaults it to 1, so leaving the field out is not an option; applying the
    live value is — it is what the autoscaler decided, nothing is scaled in or
    out by the deploy, and the two managers share the field without conflict.

    The chart entry declares what to carry under ``autoscaled_replicas``:
    ``kind``/``resource`` of the scaled object, ``values_key`` (the values map
    whose entries carry ``replicas``) and ``object_name`` (the live object's
    name for a map key, ``{name}`` substituted). Only entries that are the
    target of a KEDA ScaledObject among the values' ``extraObjects`` are
    touched: a partition with autoscaling off keeps Helm as the owner of
    ``replicas``, so a changed ``min_nodes`` still applies. Objects that do not
    exist yet (first install, a new partition) and lookup failures keep the
    rendered value; a failure is logged, and the upgrade then either succeeds
    (nobody else owns the field) or fails loudly on the conflict.

    ``values`` is not modified: ``deep_merge`` shares nested maps with its
    inputs, so writing into them would reach back into the event's overrides.
    """
    rule = config.get("autoscaled_replicas")
    if not rule:
        return values
    entries = values.get(rule["values_key"])
    if not isinstance(entries, dict):
        return values
    values = copy.deepcopy(values)
    entries = values[rule["values_key"]]
    targets = _autoscaled_scale_targets(values)
    for key, entry in entries.items():
        if not isinstance(entry, dict):
            continue
        object_name = str(rule["object_name"]).format(name=key)
        if (rule["kind"], object_name) not in targets:
            continue
        code, stdout, stderr = run_kubectl(
            [
                "get",
                rule["resource"],
                object_name,
                "-n",
                namespace,
                "-o",
                "jsonpath={.spec.replicas}",
                "--ignore-not-found",
            ],
            kubeconfig,
            log_output=False,
        )
        live = stdout.strip()
        if code != 0 or not live.isdigit():
            if code != 0 or live:
                logger.warning(
                    f"Could not read live replicas of {rule['kind']} {namespace}/{object_name} "
                    f"(exit {code}, {_bounded_diagnostic(stderr or stdout, 512)!r}); "
                    f"applying the rendered value {entry.get('replicas')!r}"
                )
            continue
        live_replicas = int(live)
        if entry.get("replicas") != live_replicas:
            logger.info(
                f"{rule['kind']} {namespace}/{object_name} is autoscaled: carrying its live "
                f"replicas={live_replicas} into values.{rule['values_key']}.{key}.replicas "
                f"(rendered {entry.get('replicas')!r})"
            )
        entry["replicas"] = live_replicas
    return values


@dataclass(frozen=True)
class _StaleCrd:
    """A CRD whose ``status.storedVersions`` lists versions the new chart drops."""

    name: str
    namespaced: bool
    storage_version: str
    stored_versions: tuple[str, ...]


def _stale_crds(api_group: str, served: set[str], kubeconfig: str) -> tuple[list[_StaleCrd], str]:
    """Return the group's CRDs that need a stored-version migration, or an error.

    One list of every CRD, filtered to ``api_group`` by kubectl, prints each
    CRD's name, scope, storage version and ``status.storedVersions``. A CRD
    needs the migration when ``storedVersions`` lists a version outside
    ``served`` (the versions the new chart's CRDs serve); the objects are
    rewritten at the CRD's live storage version, which must itself be served
    by the new chart.
    """
    template = (
        f'{{range .items[?(@.spec.group=="{api_group}")]}}'
        '{.metadata.name}{"\\t"}{.spec.scope}{"\\t"}'
        '{.spec.versions[?(@.storage==true)].name}{"\\t"}'
        '{.status.storedVersions}{"\\n"}{end}'
    )
    code, stdout, stderr = run_kubectl(
        ["get", "customresourcedefinitions", "-o", f"jsonpath={template}"],
        kubeconfig,
        command_timeout_seconds=STORED_VERSION_MIGRATION_COMMAND_TIMEOUT_SECONDS,
        log_output=False,
    )
    if code != 0:
        return (
            [],
            f"could not read the {api_group} CRDs: {_bounded_diagnostic(stderr or stdout, 512)}",
        )
    stale: list[_StaleCrd] = []
    for line in stdout.splitlines():
        if not line.strip():
            continue
        name, scope, storage_version, stored_json = [*line.split("\t"), "", "", ""][:4]
        try:
            stored = json.loads(stored_json) if stored_json else []
        except json.JSONDecodeError:
            return [], f"CRD {name} has unreadable status.storedVersions {stored_json!r}"
        if not isinstance(stored, list) or not all(isinstance(v, str) for v in stored):
            return [], f"CRD {name} has unreadable status.storedVersions {stored_json!r}"
        if all(version in served for version in stored):
            continue
        if storage_version not in served:
            return [], (
                f"CRD {name} stores {storage_version or 'no version'}, which the new chart "
                f"does not serve ({', '.join(sorted(served))}); upgrade through a release "
                "that stores a served version first"
            )
        stale.append(
            _StaleCrd(
                name=name,
                namespaced=scope == "Namespaced",
                storage_version=storage_version,
                stored_versions=tuple(stored),
            )
        )
    return stale, ""


def _rewrite_custom_resources(crd: _StaleCrd, kubeconfig: str, deadline: float) -> list[str]:
    """Write every object of ``crd`` back unchanged; return the failures.

    The patch only sets ``apiVersion`` to the version the request already
    uses (upstream's ``--patch-type=apiVersion``), so the object does not
    change. The API server still writes it whenever the bytes it would store
    differ from those in etcd, which is the case for every object stored at
    an older version: the write stores it at the CRD's storage version. An
    object already stored there is a no-op, which is what makes a re-run after
    a partial failure cheap and safe. An object deleted since the list is
    gone, not a failure.
    """
    plural, _, api_group = crd.name.partition(".")
    resource = f"{plural}.{crd.storage_version}.{api_group}"
    code, stdout, stderr = run_kubectl(
        [
            "get",
            resource,
            *(["--all-namespaces"] if crd.namespaced else []),
            "-o",
            'jsonpath={range .items[*]}{.metadata.namespace}{"\\t"}{.metadata.name}{"\\n"}{end}',
        ],
        kubeconfig,
        command_timeout_seconds=STORED_VERSION_MIGRATION_COMMAND_TIMEOUT_SECONDS,
        log_output=False,
    )
    if code != 0:
        return [f"could not list {resource}: {_bounded_diagnostic(stderr or stdout, 512)}"]
    by_namespace: dict[str, list[str]] = {}
    for line in stdout.splitlines():
        namespace, _, name = line.partition("\t")
        if name:
            by_namespace.setdefault(namespace, []).append(name)
    total = sum(len(names) for names in by_namespace.values())
    logger.info(f"Rewriting {total} {crd.name} object(s) at {crd.storage_version}")
    payload = json.dumps({"apiVersion": f"{api_group}/{crd.storage_version}"})
    failures: list[str] = []
    done = 0
    for namespace, names in by_namespace.items():
        for start in range(0, len(names), STORED_VERSION_MIGRATION_BATCH_SIZE):
            if time.monotonic() >= deadline:
                failures.append(
                    f"the {STORED_VERSION_MIGRATION_BUDGET_SECONDS} s budget ran out after "
                    f"{done} of {total} object(s)"
                )
                return failures
            batch = names[start : start + STORED_VERSION_MIGRATION_BATCH_SIZE]
            code, _stdout, stderr = run_kubectl(
                [
                    "patch",
                    resource,
                    *batch,
                    *(["-n", namespace] if namespace else []),
                    "--type=merge",
                    "-p",
                    payload,
                    "-o",
                    "name",
                ],
                kubeconfig,
                command_timeout_seconds=STORED_VERSION_MIGRATION_COMMAND_TIMEOUT_SECONDS,
                log_output=False,
            )
            done += len(batch)
            if code == 0:
                continue
            # kubectl patches every name it is given and reports each failure
            # on its own stderr line.
            lines = [line.strip() for line in stderr.splitlines() if line.strip()]
            gone = [line for line in lines if "(NotFound)" in line]
            errors = [
                line
                for line in lines
                if line not in gone and not line.lower().startswith("warning:")
            ]
            if errors:
                failures.extend(errors)
            elif not gone:
                where = f" in {namespace}" if namespace else ""
                failures.append(f"patching {len(batch)} object(s){where} exited {code}")
    return failures


def _set_stored_versions(crd: _StaleCrd, kubeconfig: str) -> str | None:
    """Set the CRD's ``status.storedVersions`` to its storage version alone."""
    code, stdout, stderr = run_kubectl(
        [
            "patch",
            "customresourcedefinition",
            crd.name,
            "--subresource=status",
            "--type=merge",
            "-p",
            json.dumps({"status": {"storedVersions": [crd.storage_version]}}),
        ],
        kubeconfig,
        command_timeout_seconds=STORED_VERSION_MIGRATION_COMMAND_TIMEOUT_SECONDS,
        log_output=False,
    )
    if code != 0:
        return (
            f"could not update status.storedVersions: {_bounded_diagnostic(stderr or stdout, 512)}"
        )
    return None


def _migrate_stored_versions(
    chart_name: str, config: dict[str, Any], kubeconfig: str
) -> str | None:
    """Migrate a chart's CRDs off the versions its new release drops.

    Runs before every upgrade of a chart with ``stored_version_migration`` in
    charts.yaml (``api_group``, ``served_versions``). The API server rejects a
    CRD update whose ``spec.versions`` leaves out a version still listed in
    the CRD's ``status.storedVersions``, and a chart that ships its CRDs as
    templates updates them on every upgrade: Kueue 0.21.0 removed ``v1beta1``,
    which a cluster whose Kueue CRDs were created before 0.16.0 still lists.
    The step does what Kueue's ``hack/migrate-to-v1beta2.sh`` and the manual
    ``storedVersions`` edit its release notes ask for, and only where needed:
    for each such CRD it writes every object back at the storage version
    (``_rewrite_custom_resources``), then sets ``storedVersions`` to that
    version. ``storedVersions`` changes only after every object of the CRD was
    written, so a failed or interrupted run leaves the CRD as it found it and
    the next attempt starts that CRD over. On a cluster without the CRDs
    (first install) or with nothing to migrate this is one kubectl call.
    Returns an error for ``install_chart`` to report, or ``None``.
    """
    rule = config.get("stored_version_migration")
    if not rule:
        return None
    api_group = str(rule["api_group"])
    served = {str(version) for version in rule["served_versions"]}
    deadline = time.monotonic() + STORED_VERSION_MIGRATION_BUDGET_SECONDS
    stale, error = _stale_crds(api_group, served, kubeconfig)
    if error:
        return f"{chart_name} stored-version check failed: {error}"
    failed: list[str] = []
    for crd in stale:
        dropped = [version for version in crd.stored_versions if version not in served]
        logger.warning(
            f"CRD {crd.name} lists {', '.join(dropped)} in status.storedVersions, which "
            f"{chart_name} {config.get('version')} no longer serves; migrating its objects "
            f"to {crd.storage_version}"
        )
        failures = _rewrite_custom_resources(crd, kubeconfig, deadline)
        if not failures:
            status_error = _set_stored_versions(crd, kubeconfig)
            if status_error is None:
                logger.info(f"CRD {crd.name}: status.storedVersions is now [{crd.storage_version}]")
                continue
            failures = [status_error]
        shown = "; ".join(failures[:STORED_VERSION_MIGRATION_REPORTED_FAILURES])
        more = len(failures) - STORED_VERSION_MIGRATION_REPORTED_FAILURES
        failed.append(f"{crd.name} ({shown}{f'; {more} more' if more > 0 else ''})")
    if not failed:
        return None
    return (
        f"{chart_name} stored-version migration did not finish, so the upgrade was not "
        f"attempted: {_bounded_diagnostic(' | '.join(failed), 1536)}. CRDs it finished stay "
        "finished and the next attempt resumes; fix or delete the objects named above "
        "and redeploy. See docs/UPGRADING.md for the manual migration."
    )


def _clear_stuck_release(chart_name: str, namespace: str, kubeconfig: str) -> bool:
    """Delete release secrets for revisions stuck in ``pending-*`` state.

    When a previous ``helm upgrade --wait`` is interrupted (timeout, Lambda
    crash, network blip, operator reconciliation stall), Helm leaves the
    revision's release secret in ``pending-upgrade``, ``pending-install``,
    or ``pending-rollback`` status. That status acts as an exclusive lock:
    every subsequent ``helm upgrade`` / ``helm rollback`` against the same
    release fails with ``another operation (install/upgrade/rollback) is in
    progress`` until the lock is cleared.

    ``helm rollback --wait`` would normally clear it, but it can hang
    indefinitely when the target chart's own operator (e.g. a CRD
    controller) is stuck reconciling the half-applied state — which is
    exactly the failure mode that got us here. Deleting the stuck secret
    is the reliable recovery: Helm's view
    of the release reverts to the previous ``deployed`` revision, and the
    next upgrade proceeds normally.

    Returns ``True`` if any stuck secrets were deleted.
    """
    status_code, status_out, _ = run_helm(
        ["status", chart_name, "-n", namespace, "-o", "json"], kubeconfig
    )
    if status_code != 0:
        # Release not installed yet (first install) — nothing to clear.
        return False

    try:
        status = json.loads(status_out).get("info", {}).get("status", "")
    except json.JSONDecodeError, AttributeError:
        return False

    if status not in ("pending-install", "pending-upgrade", "pending-rollback"):
        return False

    logger.warning(
        f"Release {chart_name} in namespace {namespace} is stuck in {status!r}; "
        f"clearing the stuck release secret so the next upgrade can proceed."
    )

    env = os.environ.copy()
    env["KUBECONFIG"] = kubeconfig

    # Only delete secrets matching the exact stuck status. ``deployed`` /
    # ``superseded`` / ``failed`` history is preserved so ``helm history``
    # still shows the prior revisions for debugging.
    try:
        list_result = (
            subprocess.run(  # nosemgrep: dangerous-subprocess-use-audit - fixed argv, no shell=True
                [
                    "kubectl",
                    "get",
                    "secrets",
                    "-n",
                    namespace,
                    "-l",
                    f"owner=helm,name={chart_name},status={status}",
                    "-o",
                    "jsonpath={.items[*].metadata.name}",
                ],
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
                check=False,
            )
        )
    except subprocess.TimeoutExpired:
        logger.warning(f"kubectl get secrets timed out while clearing {chart_name}")
        return False

    if list_result.returncode != 0 or not list_result.stdout.strip():
        return False

    cleared = False
    for secret in list_result.stdout.split():
        try:
            del_result = subprocess.run(  # nosemgrep: dangerous-subprocess-use-audit - fixed argv, no shell=True
                ["kubectl", "delete", "secret", "-n", namespace, secret, "--ignore-not-found"],
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
                check=False,
            )
        except subprocess.TimeoutExpired:
            logger.warning(f"kubectl delete timed out for {secret}")
            continue
        if del_result.returncode == 0:
            cleared = True
            logger.info(f"Deleted stuck release secret {secret}")

    return cleared


def add_helm_repo(repo_name: str, repo_url: str, kubeconfig: str) -> bool:
    """Add Helm repository."""
    code, _, _ = run_helm(["repo", "add", repo_name, repo_url, "--force-update"], kubeconfig)
    if code != 0:
        return False

    code, _, _ = run_helm(["repo", "update", repo_name], kubeconfig)
    return code == 0


def install_chart(
    chart_name: str,
    config: dict[str, Any],
    kubeconfig: str,
    value_overrides: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """Install or upgrade a Helm chart."""
    repo_name = config["repo_name"]
    repo_url = config["repo_url"]
    chart = config["chart"]
    version = config.get("version")
    namespace = config.get("namespace", "default")
    create_ns = config.get("create_namespace", True)
    values = config.get("values", {})
    use_oci = config.get("use_oci", False)

    # Per-chart readiness gate.
    #   ``wait`` (default True)        -> ``helm --wait`` (block until the
    #                                     release's resources report Ready).
    #   ``wait_timeout`` (default 10m) -> ``helm --timeout``.
    # A chart whose components converge asynchronously — e.g. one that pulls
    # large images from a slow/rate-limited registry — can set ``wait: false``
    # so the install returns as soon as manifests are applied instead of
    # blocking the whole invocation on readiness. That keeps a single slow
    # chart from burning the Lambda wall-clock guard (HELM_CMD_TIMEOUT_SECONDS)
    # and lets the Step Functions state machine move on to the next chart; the
    # release still converges in the background and its status is recorded to
    # SSM either way. ``wait_timeout`` must stay below HELM_CMD_TIMEOUT_SECONDS
    # (default 780s) or the subprocess guard SIGKILLs helm before its own
    # deadline and a would-succeed install is reported as a failure.
    wait = config.get("wait", True)
    wait_timeout = config.get("wait_timeout", "10m")

    # Merge value overrides
    if value_overrides:
        values = deep_merge(values, value_overrides)

    # Fields an in-cluster autoscaler owns keep their live value (see
    # _carry_live_autoscaled_replicas).
    values = _carry_live_autoscaled_replicas(config, values, namespace, kubeconfig)

    # CRDs the upgrade could not update otherwise (see _migrate_stored_versions).
    migration_error = _migrate_stored_versions(chart_name, config, kubeconfig)
    if migration_error is not None:
        return False, migration_error

    # For OCI registries, we don't need to add a repo
    if not use_oci:
        # Add repo
        if not add_helm_repo(repo_name, repo_url, kubeconfig):
            return False, f"Failed to add repo {repo_name}"
        chart_ref = f"{repo_name}/{chart}"
    else:
        # For OCI, use the full OCI URL
        chart_ref = f"{repo_url}/{chart}"

    # Build helm upgrade --install command
    args = [
        "upgrade",
        "--install",
        chart_name,
        chart_ref,
        "--namespace",
        namespace,
        "--timeout",
        wait_timeout,
    ]

    # ``--wait`` blocks until the release's resources are Ready. Opt-out per
    # chart via ``wait: false`` for asynchronously-converging charts.
    if wait:
        args.append("--wait")

    if version:
        args.extend(["--version", version])

    if create_ns:
        args.append("--create-namespace")

    # A chart whose CRDs the installer applies itself (_apply_chart_crds)
    # sets ``skip_crds: true``: Helm then leaves the chart's crds/ alone on
    # a first install too, and the installer stays the CRDs' one owner.
    if config.get("skip_crds", False):
        args.append("--skip-crds")

    # Write values to a mode-0600 temp file and remove it on every return or
    # exception path. Chart values can contain credentials and role details.
    values_file: str | None = None
    try:
        if values:
            fd, values_file = tempfile.mkstemp(suffix=".yaml")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    yaml.dump(values, f)
            except Exception:
                # ``fdopen`` normally owns and closes the descriptor, but also
                # cover failures before ownership is transferred.
                with contextlib.suppress(OSError):
                    os.close(fd)
                raise
            args.extend(["--values", values_file])

        # Preflight: if a previous upgrade was interrupted, the release is
        # wedged in ``pending-*`` and blocks all subsequent operations. Clear
        # the stuck secret before attempting the upgrade so we don't have to
        # rely on rollback-after-failure (which itself hangs when the chart's
        # operator is stuck reconciling the half-applied state).
        _clear_stuck_release(chart_name, namespace, kubeconfig)

        code, _stdout, stderr = run_helm(args, kubeconfig)

        if code == 0:
            return True, f"Successfully installed {chart_name}"

        # If we still hit "another operation in progress" despite the
        # preflight (e.g. a concurrent operation started between the check
        # and the upgrade), clear the stuck state and retry once. Unlike
        # the previous ``rollback --wait`` approach, this never blocks on
        # operator reconciliation.
        if "another operation" in stderr.lower() and "in progress" in stderr.lower():
            logger.warning(
                f"Release {chart_name} reports 'another operation in progress' "
                f"after preflight; clearing stuck state and retrying once."
            )
            _clear_stuck_release(chart_name, namespace, kubeconfig)
            code2, _, stderr2 = run_helm(args, kubeconfig)
            if code2 == 0:
                return True, f"Successfully installed {chart_name} (after clearing stuck state)"
            return False, f"Failed to install {chart_name}: {stderr2}"
        return False, f"Failed to install {chart_name}: {stderr}"
    finally:
        if values_file:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(values_file)


def _strip_custom_resource_finalizers(
    kubeconfig: str,
    resource_types: list[str],
    namespaced: bool,
    namespace: str | None = None,
) -> str | None:
    """Remove finalizers from every remaining instance of the given types.

    Recovery path for a delete that stalled because the finalizer-clearing
    controller is already gone (e.g. a teardown retry after a partial
    uninstall). Namespaced types are listed across every namespace, or in
    ``namespace`` alone when one is given. Returns an error string, or
    ``None`` on success.
    """
    env = os.environ.copy()
    env["KUBECONFIG"] = kubeconfig
    common = ["kubectl", "--kubeconfig", kubeconfig, "--request-timeout=30s"]
    for resource_type in resource_types:
        if namespaced:
            list_command = [
                *common,
                "get",
                resource_type,
                *(["-n", namespace] if namespace else ["--all-namespaces"]),
                "-o",
                'jsonpath={range .items[*]}{.metadata.namespace}{","}{.metadata.name}{"\\n"}{end}',
            ]
        else:
            list_command = [*common, "get", resource_type, "-o", "name"]
        try:
            listing = subprocess.run(  # nosemgrep: dangerous-subprocess-use-audit - fixed argv, no shell=True
                list_command,
                capture_output=True,
                text=True,
                env=env,
                timeout=CUSTOM_RESOURCE_FINALIZER_STRIP_TIMEOUT_SECONDS,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return f"Timed out listing {resource_type} instances for finalizer removal"
        if listing.returncode != 0:
            # The whole resource type may already be gone with its CRD.
            continue
        for line in listing.stdout.split():
            patch_command = [*common, "patch"]
            if namespaced:
                namespace, _, name = line.partition(",")
                if not name:
                    continue
                patch_command += [resource_type, name, "-n", namespace]
            else:
                patch_command += [line]
            patch_command += ["--type", "merge", "-p", '{"metadata":{"finalizers":[]}}']
            try:
                patched = subprocess.run(  # nosemgrep: dangerous-subprocess-use-audit - discovered resource names, no shell=True
                    patch_command,
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=CUSTOM_RESOURCE_FINALIZER_STRIP_TIMEOUT_SECONDS,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                return f"Timed out removing finalizers from {line}"
            if patched.returncode != 0 and "not found" not in (patched.stderr or "").lower():
                error = (patched.stderr or patched.stdout).strip()
                return f"Failed to remove finalizers from {line}: {error}"
    return None


def _delete_chart_custom_resources(
    chart_name: str, kubeconfig: str, namespace: str | None = None
) -> tuple[bool, str]:
    """Delete a chart's custom resources before uninstalling its controller.

    Applies to every chart in ``CHART_CUSTOM_RESOURCE_API_GROUPS``; the
    caller runs it only while GCO's release of the chart exists. Resource
    discovery keeps this compatible with the exact chart version in use
    instead of maintaining a second CRD list here. Namespaced resources are
    deleted first across every namespace, then cluster-scoped ones; within a
    scope, the chart's ``CHART_CUSTOM_RESOURCES_DELETED_LAST`` types get a
    pass of their own after the rest. A chart in
    ``CHART_CUSTOM_RESOURCES_IN_RELEASE_NAMESPACE`` gets the namespaced pass
    in its release namespace alone (``namespace``, defaulting to the
    chart's ``charts.yaml`` namespace) and no cluster-scoped pass, and a
    chart in ``CHART_CUSTOM_RESOURCE_TYPES`` has only those of its
    discovered types deleted.
    ``kubectl delete --wait`` does not return until controller-owned
    finalizers are gone, so Helm can safely remove the controller and CRDs
    afterwards (see ``_delete_custom_resource_pass`` for the stalled-wait
    recovery).
    """
    env = os.environ.copy()
    env["KUBECONFIG"] = kubeconfig
    common = ["kubectl", "--kubeconfig", kubeconfig, "--request-timeout=30s"]
    resources_by_scope: dict[bool, list[str]] = {True: [], False: []}

    only_namespace: str | None = None
    if chart_name in CHART_CUSTOM_RESOURCES_IN_RELEASE_NAMESPACE:
        only_namespace = namespace or str(
            load_charts_config().get("charts", {}).get(chart_name, {}).get("namespace", "default")
        )
    scopes = (True,) if only_namespace else (True, False)

    api_groups = CHART_CUSTOM_RESOURCE_API_GROUPS[chart_name]
    for api_group in api_groups:
        for namespaced in scopes:
            try:
                discovery = subprocess.run(  # nosemgrep: dangerous-subprocess-use-audit - fixed argv, no shell=True
                    [
                        *common,
                        "api-resources",
                        f"--api-group={api_group}",
                        "--verbs=list,delete",
                        f"--namespaced={'true' if namespaced else 'false'}",
                        "-o",
                        "name",
                    ],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=KEDA_CUSTOM_RESOURCE_DISCOVERY_TIMEOUT_SECONDS,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                return False, f"Timed out discovering {api_group} custom resources"

            if discovery.returncode != 0:
                error = (discovery.stderr or discovery.stdout).strip()
                return False, f"Failed to discover {api_group} custom resources: {error}"
            resources_by_scope[namespaced].extend(discovery.stdout.split())

    deleted_last = CHART_CUSTOM_RESOURCES_DELETED_LAST.get(chart_name, frozenset())
    only_types = CHART_CUSTOM_RESOURCE_TYPES.get(chart_name)
    deleted_types = 0
    for namespaced in scopes:
        resources = list(dict.fromkeys(resources_by_scope[namespaced]))
        if only_types is not None:
            resources = [name for name in resources if name in only_types]
        last = [
            name
            for name in resources
            if name in deleted_last or name.partition(".")[2] in deleted_last
        ]
        passes = ([name for name in resources if name not in last], last)
        for batch in passes:
            if not batch:
                continue
            pass_error = _delete_custom_resource_pass(
                chart_name, kubeconfig, batch, namespaced, only_namespace
            )
            if pass_error is not None:
                return False, pass_error
            deleted_types += len(batch)
    where = f" in namespace {only_namespace}" if only_namespace else ""
    return (
        True,
        f"Deleted and waited for {deleted_types} {chart_name} custom resource type(s){where}",
    )


def _delete_custom_resource_pass(
    chart_name: str,
    kubeconfig: str,
    resources: list[str],
    namespaced: bool,
    namespace: str | None = None,
) -> str | None:
    """Delete every instance of ``resources`` and wait until they are gone.

    Namespaced types are deleted across every namespace, or in ``namespace``
    alone when one is given. If the wait stalls — the finalizer-clearing
    controller may already be gone on a teardown retry — finalizers are
    stripped from the survivors and the delete retried once, so teardown
    self-heals instead of wedging CRDs in Terminating. Returns an error
    string, or ``None`` on success.
    """
    env = os.environ.copy()
    env["KUBECONFIG"] = kubeconfig
    command = [
        "kubectl",
        "--kubeconfig",
        kubeconfig,
        "--request-timeout=30s",
        "delete",
        ",".join(resources),
        "--all",
        "--ignore-not-found=true",
        "--wait=true",
        f"--timeout={KEDA_CUSTOM_RESOURCE_DELETE_TIMEOUT}",
    ]
    if namespaced:
        command.extend(["-n", namespace] if namespace else ["--all-namespaces"])

    scope = "namespaced" if namespaced else "cluster-scoped"
    failure: str | None = None
    try:
        deletion = subprocess.run(  # nosemgrep: dangerous-subprocess-use-audit - discovered resource names, no shell=True
            command,
            capture_output=True,
            text=True,
            env=env,
            timeout=KEDA_CUSTOM_RESOURCE_COMMAND_TIMEOUT_SECONDS,
            check=False,
        )
        if deletion.returncode != 0:
            failure = (deletion.stderr or deletion.stdout).strip()
    except subprocess.TimeoutExpired:
        failure = "delete --wait timed out"
    if failure is None:
        return None
    logger.warning(
        f"{scope} {chart_name} custom-resource delete stalled ({failure}); "
        "stripping finalizers and retrying once"
    )
    strip_error = _strip_custom_resource_finalizers(kubeconfig, resources, namespaced, namespace)
    if strip_error is not None:
        return (
            f"Failed to delete {scope} {chart_name} custom resources "
            f"({failure}); finalizer removal also failed: {strip_error}"
        )
    try:
        retry = subprocess.run(  # nosemgrep: dangerous-subprocess-use-audit - discovered resource names, no shell=True
            command,
            capture_output=True,
            text=True,
            env=env,
            timeout=KEDA_CUSTOM_RESOURCE_COMMAND_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return (
            f"Timed out deleting {scope} {chart_name} custom resources even after finalizer removal"
        )
    if retry.returncode != 0:
        error = (retry.stderr or retry.stdout).strip()
        return (
            f"Failed to delete {scope} {chart_name} custom resources "
            f"even after finalizer removal: {error}"
        )
    return None


def _helm_release_present(release: str, namespace: str, kubeconfig: str) -> tuple[bool, str | None]:
    """Ask Helm whether ``release`` exists in ``namespace``.

    Returns ``(present, error)``. Any record of the release, whatever its
    state (a half-finished uninstall included), is ``(True, None)`` and Helm's
    explicit release-absence error is ``(False, None)``. Every other outcome
    (a timeout, an API or RBAC error) is ``(False, error)``: the caller cannot
    tell whether the release is there.
    """
    code, _stdout, stderr = run_helm(
        ["status", release, "-n", namespace, "-o", "json"],
        kubeconfig,
        command_timeout_seconds=HELM_RELEASE_LOOKUP_TIMEOUT_SECONDS,
        log_output=False,
    )
    if code == 0:
        return True, None
    if "release: not found" in stderr.lower():
        return False, None
    return False, _bounded_diagnostic(stderr, 512)


def uninstall_chart(chart_name: str, namespace: str, kubeconfig: str) -> tuple[bool, str]:
    """Uninstall a Helm chart within the synchronous teardown budget.

    A chart with a custom-resource cleanup (``CHART_CUSTOM_RESOURCE_API_GROUPS``)
    first asks Helm whether GCO's release exists and runs the cleanup only if
    it does. A disabled chart comes through here on every deploy, and without
    GCO's release the objects of the chart's API groups belong to an
    installation GCO does not manage (an operator's own Argo CD, say). A
    lookup that fails for any other reason fails the uninstall instead of
    guessing.
    """
    if chart_name in CHART_CUSTOM_RESOURCE_API_GROUPS:
        present, lookup_error = _helm_release_present(chart_name, namespace, kubeconfig)
        if lookup_error is not None:
            return False, (
                f"Could not tell whether release {chart_name} exists in {namespace}: {lookup_error}"
            )
        if not present:
            logger.info(
                f"Release {chart_name} not found in {namespace}; skipping the cleanup of "
                f"{', '.join(CHART_CUSTOM_RESOURCE_API_GROUPS[chart_name])} objects"
            )
            return True, (
                f"Chart {chart_name} not found (already uninstalled); "
                "custom-resource cleanup skipped"
            )
        cleaned, cleanup_message = _delete_chart_custom_resources(chart_name, kubeconfig, namespace)
        if not cleaned:
            return False, f"{chart_name} pre-uninstall cleanup failed: {cleanup_message}"
        logger.info(cleanup_message)

    helm_timeout, command_timeout = _UNINSTALL_DEADLINES.get(
        chart_name,
        (HELM_UNINSTALL_TIMEOUT, HELM_UNINSTALL_COMMAND_TIMEOUT_SECONDS),
    )
    args = [
        "uninstall",
        chart_name,
        "--namespace",
        namespace,
        "--wait",
        "--timeout",
        helm_timeout,
    ]
    code, _, stderr = run_helm(
        args,
        kubeconfig,
        command_timeout_seconds=command_timeout,
    )

    if code == 0:
        return True, f"Successfully uninstalled {chart_name}"

    # Helm's explicit release-absence signature is idempotent success. Do not
    # accept a generic "not found": Kubernetes API/resource failures can carry
    # that text while the release is still live and must block teardown.
    if "release: not found" in stderr.lower():
        return True, f"Chart {chart_name} not found (already uninstalled)"
    return False, f"Failed to uninstall {chart_name}: {stderr}"


def quiesce_health_monitor(kubeconfig: str, namespace: str = "gco-system") -> tuple[bool, str]:
    """Scale health-monitor to zero and wait until every replica is gone.

    This is the first synchronous stack-delete task. It prevents the monitor
    from recreating the ALB-hostname SSM parameter after GA deregistration.
    Kubernetes' exact Deployment ``NotFound`` response is idempotent; every
    other scale/wait failure is surfaced to the teardown state machine.
    """
    env = os.environ.copy()
    env["KUBECONFIG"] = kubeconfig
    common = ["kubectl", "--kubeconfig", kubeconfig, "--request-timeout=30s"]

    try:
        scale = subprocess.run(
            [
                *common,
                "scale",
                "deployment/health-monitor",
                "--namespace",
                namespace,
                "--replicas=0",
            ],
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, "Timed out scaling health-monitor deployment to zero"

    if scale.returncode != 0:
        scale_error = (scale.stderr or scale.stdout).strip()
        lowered = scale_error.lower()
        exact_absence = (
            'deployments.apps "health-monitor" not found',
            'deployment.apps "health-monitor" not found',
            'deployment "health-monitor" not found',
            # A deploy that failed before the base manifests applied never
            # created the namespace at all; there is nothing to quiesce, and
            # treating this as fatal wedged a stack DELETE_FAILED on the
            # HelmTeardown custom resource (2026-09 live validation, run
            # sched241-1ae7c0d3). Nothing-was-ever-there is as idempotent as
            # deployment-already-gone.
            f'namespaces "{namespace}" not found',
        )
        if not any(signature in lowered for signature in exact_absence):
            return False, f"Failed to scale health-monitor to zero: {scale_error}"

    try:
        wait = subprocess.run(
            [
                *common,
                "wait",
                "--for=delete",
                "pod",
                "--selector=app=health-monitor",
                "--namespace",
                namespace,
                "--timeout=120s",
            ],
            capture_output=True,
            text=True,
            env=env,
            timeout=135,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, "Timed out waiting for health-monitor pods to terminate"

    if wait.returncode != 0:
        wait_error = (wait.stderr or wait.stdout).strip()
        lowered_wait = wait_error.lower()
        wait_absence = (
            "no matching resources found",
            # Same never-created-namespace case as the scale step above.
            f'namespaces "{namespace}" not found',
        )
        if not any(signature in lowered_wait for signature in wait_absence):
            return False, f"Failed waiting for health-monitor pods: {wait_error}"

    return True, "Health monitor quiesced"


def _cfn_chart_overrides(props: dict[str, Any]) -> dict[str, Any]:
    """Return a custom resource's ``Charts`` overrides with their JSON types.

    CloudFormation delivers custom-resource properties with every number and
    boolean as a string, so the regional stack sends ``Charts`` as one JSON
    string (decoded here); an object is taken as it is. Step Functions task
    events carry the orchestrator's already-decoded object and never pass
    through this.
    """
    charts = props.get("Charts", {})
    if isinstance(charts, str):
        try:
            charts = json.loads(charts)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Charts is not valid JSON: {exc}") from exc
    if not isinstance(charts, dict):
        raise ValueError("Charts must be a JSON object of per-chart overrides")
    return charts


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Deep merge two dictionaries.

    The rest of GCO merges cdk.json blocks with ``gco.config_blocks.deep_merge``.
    This image carries no ``gco`` package, so the installer keeps its own, which
    differs on purpose: it copies only the top level, so a nested value it does
    not merge stays shared with ``base`` or ``override`` (code that changes a
    merged result works on a copy), and ``None`` in ``override`` replaces like
    any other value (``none_keeps_mapping=False`` there).
    """
    result = base.copy()
    for key, value in override.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def run_kubectl(
    args: list[str],
    kubeconfig: str,
    command_timeout_seconds: int = KUBECTL_VALIDATION_COMMAND_TIMEOUT_SECONDS,
    log_output: bool = True,
) -> tuple[int, str, str]:
    """Run a bounded, argument-vector-only kubectl command for validation."""
    cmd = [
        "kubectl",
        "--kubeconfig",
        kubeconfig,
        f"--request-timeout={KUBECTL_VALIDATION_REQUEST_TIMEOUT}",
        *args,
    ]
    env = os.environ.copy()
    env["KUBECONFIG"] = kubeconfig
    logger.info(f"Running: {' '.join(cmd)}")

    try:
        result = (
            subprocess.run(  # nosemgrep: dangerous-subprocess-use-audit - argv only, no shell=True
                cmd,
                capture_output=True,
                text=True,
                env=env,
                timeout=command_timeout_seconds,
                check=False,
            )
        )
    except subprocess.TimeoutExpired as exc:
        logger.warning(f"kubectl subprocess timed out after {exc.timeout}s")
        return -1, "", f"timeout: kubectl command exceeded {exc.timeout}s"

    if log_output and result.stdout:
        logger.info(f"stdout: {_bounded_diagnostic(result.stdout, 4096)}")
    if log_output and result.stderr:
        logger.warning(f"stderr: {_bounded_diagnostic(result.stderr, 4096)}")
    return result.returncode, result.stdout, result.stderr


def _release_configurations(
    event: dict[str, Any],
) -> tuple[list[tuple[str, dict[str, Any]]], set[str]]:
    """Return ordered, deeply-merged release configs and the enabled set."""
    defaults = load_charts_config().get("charts", {})
    overrides = event.get("Charts", {})
    enabled_charts = event.get("EnabledCharts", [])
    if overrides is None:
        overrides = {}
    if enabled_charts is None:
        enabled_charts = []

    if not isinstance(defaults, dict):
        raise RuntimeError("charts.yaml field 'charts' must be a mapping")
    if not isinstance(overrides, dict):
        raise RuntimeError("Charts must be a mapping")
    if not isinstance(enabled_charts, list) or not all(
        isinstance(name, str) and name for name in enabled_charts
    ):
        raise RuntimeError("EnabledCharts must be a list of non-empty release names")

    merged: dict[str, dict[str, Any]] = {}
    for release, config in defaults.items():
        if not isinstance(release, str) or not release or not isinstance(config, dict):
            raise RuntimeError("charts.yaml contains an invalid release configuration")
        merged[release] = deep_merge({}, config)

    # Existing releases retain charts.yaml order. Runtime-only releases append
    # in the JSON mapping's insertion order, while known releases receive the
    # exact same recursive override semantics used by installation.
    for release, override in overrides.items():
        if not isinstance(release, str) or not release or not isinstance(override, dict):
            raise RuntimeError("Charts contains an invalid release override")
        merged[release] = deep_merge(merged.get(release, {}), override)

    unknown_enabled = [name for name in enabled_charts if name not in merged]
    if unknown_enabled:
        names = ", ".join(unknown_enabled[:5])
        raise RuntimeError(f"EnabledCharts has no chart configuration for: {names}")

    return list(merged.items()), set(enabled_charts)


def _release_metadata(release: str, config: dict[str, Any]) -> tuple[str, str, str]:
    """Extract the chart, version, and namespace needed for exact validation."""
    chart = config.get("chart")
    version = config.get("version")
    namespace = config.get("namespace", "default")
    if not isinstance(chart, str) or not chart:
        raise RuntimeError(f"release {release!r} has no valid chart name")
    if version is None or not str(version):
        raise RuntimeError(f"release {release!r} has no configured chart version")
    if not isinstance(namespace, str) or not namespace:
        raise RuntimeError(f"release {release!r} has no valid namespace")
    return chart, str(version), namespace


def _parse_json_object(output: str, description: str) -> dict[str, Any]:
    """Parse command output as a JSON object with a bounded failure message."""
    try:
        parsed = json.loads(output)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"{description} returned invalid JSON: {exc.msg}") from exc
    except TypeError as exc:
        raise RuntimeError(f"{description} returned invalid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise RuntimeError(f"{description} returned {type(parsed).__name__}, expected object")
    return parsed


def _flatten_resources(value: Any, description: str) -> list[dict[str, Any]]:
    """Flatten Kubernetes ``kind: List`` documents into individual objects."""
    documents = value if isinstance(value, list) else [value]

    resources: list[dict[str, Any]] = []
    for document in documents:
        if document is None:
            continue
        if not isinstance(document, dict):
            raise RuntimeError(f"{description} contains a non-object document")
        if document.get("kind") == "List":
            items = document.get("items")
            if not isinstance(items, list):
                raise RuntimeError(f"{description} contains kind List without an items list")
            resources.extend(_flatten_resources(items, description))
        else:
            resources.append(document)
    return resources


def _resource_core_identity(resource: dict[str, Any], description: str) -> tuple[str, str, str]:
    """Return the immutable API-version/kind/name portion of an identity."""
    api_version = resource.get("apiVersion")
    kind = resource.get("kind")
    metadata = resource.get("metadata")
    name = metadata.get("name") if isinstance(metadata, dict) else None
    if not isinstance(api_version, str) or not api_version:
        raise RuntimeError(f"{description} contains an object without apiVersion/kind/name")
    if not isinstance(kind, str) or not kind:
        raise RuntimeError(f"{description} contains an object without apiVersion/kind/name")
    if not isinstance(name, str) or not name:
        raise RuntimeError(f"{description} contains an object without apiVersion/kind/name")
    return api_version, kind, name


def _resource_namespace(resource: dict[str, Any]) -> str | None:
    metadata = resource.get("metadata")
    namespace = metadata.get("namespace") if isinstance(metadata, dict) else None
    return namespace if isinstance(namespace, str) and namespace else None


def _display_identity(identity: tuple[str, str, str], namespace: str | None = None) -> str:
    api_version, kind, name = identity
    object_name = f"{namespace}/{name}" if namespace else name
    return f"{api_version}/{kind} {object_name}"


def _compare_resource_identities(
    expected: list[dict[str, Any]],
    actual: list[dict[str, Any]],
    release: str,
    release_namespace: str,
) -> None:
    """Require exact counts and API/kind/name/namespace identities."""
    expected_core = Counter(
        _resource_core_identity(resource, f"manifest for {release}") for resource in expected
    )
    actual_core = Counter(
        _resource_core_identity(resource, f"kubectl output for {release}") for resource in actual
    )
    if len(expected) != len(actual) or expected_core != actual_core:
        missing = list((expected_core - actual_core).elements())[:5]
        unexpected = list((actual_core - expected_core).elements())[:5]
        details = []
        if missing:
            details.append("missing=" + ", ".join(_display_identity(item) for item in missing))
        if unexpected:
            details.append(
                "unexpected=" + ", ".join(_display_identity(item) for item in unexpected)
            )
        detail = "; ".join(details) or "duplicate resource identities differ"
        raise RuntimeError(
            f"release {release!r} rendered {len(expected)} resources but kubectl returned "
            f"{len(actual)} ({detail})"
        )

    # Explicit manifest namespaces must match exactly for namespaced kinds. A
    # namespace omitted by a namespaced Helm object is defaulted by
    # ``kubectl -n`` and must return from the release namespace; a
    # cluster-scoped object legitimately returns no namespace even when the
    # chart templates ``metadata.namespace`` onto it (for example kueue's
    # MutatingWebhookConfiguration) because the API server discards the field
    # on cluster-scoped kinds. Namespaced kinds always return with their
    # namespace, so accepting a cluster-scoped return never weakens the check
    # for them. Consume counters so duplicate identities are also exact.
    actual_namespaced = Counter(
        (_resource_core_identity(resource, "kubectl output"), _resource_namespace(resource))
        for resource in actual
    )
    for resource in expected:
        namespace = _resource_namespace(resource)
        if namespace is None:
            continue
        identity = _resource_core_identity(resource, "manifest")
        key = (identity, namespace)
        cluster_scoped_key = (identity, None)
        if actual_namespaced[key] > 0:
            actual_namespaced[key] -= 1
        elif actual_namespaced[cluster_scoped_key] > 0:
            actual_namespaced[cluster_scoped_key] -= 1
        else:
            wrong_namespaces = sorted(
                actual_namespace or "<cluster-scoped>"
                for (actual_identity, actual_namespace), count in actual_namespaced.items()
                if actual_identity == identity and count > 0
            )
            raise RuntimeError(
                f"release {release!r} returned the wrong namespace for "
                f"{_display_identity(identity, namespace)}: expected {namespace!r} or "
                f"cluster scope, got {wrong_namespaces}"
            )

    for resource in expected:
        if _resource_namespace(resource) is not None:
            continue
        identity = _resource_core_identity(resource, "manifest")
        namespaced_key = (identity, release_namespace)
        cluster_scoped_key = (identity, None)
        if actual_namespaced[namespaced_key] > 0:
            actual_namespaced[namespaced_key] -= 1
        elif actual_namespaced[cluster_scoped_key] > 0:
            actual_namespaced[cluster_scoped_key] -= 1
        else:
            wrong_namespaces = sorted(
                namespace or "<cluster-scoped>"
                for (actual_identity, namespace), count in actual_namespaced.items()
                if actual_identity == identity and count > 0
            )
            raise RuntimeError(
                f"release {release!r} returned the wrong namespace for "
                f"{_display_identity(identity)}: expected {release_namespace!r} or "
                f"cluster scope, got {wrong_namespaces}"
            )


def _condition_status(resource: dict[str, Any], condition_type: str) -> Any:
    status = resource.get("status")
    conditions = status.get("conditions", []) if isinstance(status, dict) else []
    if not isinstance(conditions, list):
        return None
    for condition in conditions:
        if isinstance(condition, dict) and condition.get("type") == condition_type:
            return condition.get("status")
    return None


def _is_true(value: Any) -> bool:
    return value is True or value == "True"


def _is_false(value: Any) -> bool:
    return value is False or value == "False" or value == "false"


def _replica_value(status: dict[str, Any], field: str) -> int | None:
    # Kubernetes omits optional integer counters when their value is zero.
    value = status.get(field, 0)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _require_observed_generation(resource: dict[str, Any], identity: str) -> None:
    metadata = resource.get("metadata", {})
    status = resource.get("status", {})
    generation = metadata.get("generation") if isinstance(metadata, dict) else None
    observed = status.get("observedGeneration") if isinstance(status, dict) else None
    if not isinstance(generation, int) or observed != generation:
        raise RuntimeError(
            f"{identity} has stale generation: observed={observed!r}, expected={generation!r}"
        )


def _require_replica_convergence(
    resource: dict[str, Any], identity: str, fields: tuple[str, ...]
) -> None:
    spec = resource.get("spec", {})
    status = resource.get("status", {})
    desired = spec.get("replicas", 1) if isinstance(spec, dict) else None
    if not isinstance(desired, int) or isinstance(desired, bool) or not isinstance(status, dict):
        raise RuntimeError(f"{identity} has invalid desired/status replica data")
    mismatches = {
        field: _replica_value(status, field)
        for field in fields
        if _replica_value(status, field) != desired
    }
    if mismatches:
        raise RuntimeError(f"{identity} is not converged: desired={desired}, replicas={mismatches}")


def _validate_resource_readiness(resource: dict[str, Any]) -> None:
    """Apply kind-specific readiness gates plus generic custom conditions."""
    core = _resource_core_identity(resource, "kubectl output")
    namespace = _resource_namespace(resource)
    identity = _display_identity(core, namespace)
    _, kind, _ = core
    metadata = resource.get("metadata", {})
    if isinstance(metadata, dict) and metadata.get("deletionTimestamp") is not None:
        raise RuntimeError(f"{identity} is terminating")
    status = resource.get("status", {})
    if not isinstance(status, dict):
        status = {}

    if kind == "Deployment":
        _require_observed_generation(resource, identity)
        _require_replica_convergence(
            resource,
            identity,
            ("replicas", "updatedReplicas", "readyReplicas", "availableReplicas"),
        )
        if not _is_true(_condition_status(resource, "Available")):
            raise RuntimeError(f"{identity} does not report Available=True")
    elif kind == "StatefulSet":
        _require_observed_generation(resource, identity)
        _require_replica_convergence(
            resource, identity, ("currentReplicas", "updatedReplicas", "readyReplicas")
        )
    elif kind == "DaemonSet":
        _require_observed_generation(resource, identity)
        if "desiredNumberScheduled" not in status:
            raise RuntimeError(f"{identity} has no desiredNumberScheduled")
        desired = _replica_value(status, "desiredNumberScheduled")
        if desired is None:
            raise RuntimeError(f"{identity} has invalid desiredNumberScheduled")
        mismatches = {
            field: _replica_value(status, field)
            for field in (
                "currentNumberScheduled",
                "updatedNumberScheduled",
                "numberReady",
                "numberAvailable",
            )
            if _replica_value(status, field) != desired
        }
        misscheduled = _replica_value(status, "numberMisscheduled")
        if misscheduled != 0:
            mismatches["numberMisscheduled"] = misscheduled
        if mismatches:
            raise RuntimeError(
                f"{identity} is not converged: desired={desired}, replicas={mismatches}"
            )
    elif kind == "Job":
        if not _is_true(_condition_status(resource, "Complete")):
            raise RuntimeError(f"{identity} does not report Complete=True")
    elif kind == "Pod":
        if not _is_true(_condition_status(resource, "Ready")):
            raise RuntimeError(f"{identity} does not report Ready=True")
    elif kind == "PersistentVolumeClaim":
        if status.get("phase") != "Bound":
            raise RuntimeError(f"{identity} is not Bound (phase={status.get('phase')!r})")
    elif kind == "PersistentVolume":
        if status.get("phase") not in ("Bound", "Available"):
            raise RuntimeError(
                f"{identity} is neither Bound nor Available (phase={status.get('phase')!r})"
            )
    elif kind == "Ingress":
        load_balancer = status.get("loadBalancer", {})
        ingress = load_balancer.get("ingress", []) if isinstance(load_balancer, dict) else []
        has_address = isinstance(ingress, list) and any(
            isinstance(item, dict) and (item.get("ip") or item.get("hostname")) for item in ingress
        )
        if not has_address:
            raise RuntimeError(f"{identity} has no load-balancer address")
    elif kind == "CustomResourceDefinition":
        if not _is_true(_condition_status(resource, "Established")):
            raise RuntimeError(f"{identity} does not report Established=True")
    elif kind == "APIService":
        if not _is_true(_condition_status(resource, "Available")):
            raise RuntimeError(f"{identity} does not report Available=True")
    elif kind == "HorizontalPodAutoscaler":
        _require_observed_generation(resource, identity)
        if not _is_true(_condition_status(resource, "AbleToScale")):
            raise RuntimeError(f"{identity} does not report AbleToScale=True")
        if not _is_true(_condition_status(resource, "ScalingActive")):
            raise RuntimeError(f"{identity} does not report ScalingActive=True")
    elif kind == "PodDisruptionBudget":
        _require_observed_generation(resource, identity)
        current = status.get("currentHealthy")
        desired = status.get("desiredHealthy")
        if (
            not isinstance(current, int)
            or isinstance(current, bool)
            or not isinstance(desired, int)
            or isinstance(desired, bool)
            or current < desired
        ):
            raise RuntimeError(
                f"{identity} is unhealthy: currentHealthy={current!r}, desiredHealthy={desired!r}"
            )

    conditions = status.get("conditions", [])
    if isinstance(conditions, list):
        for condition in conditions:
            if (
                isinstance(condition, dict)
                and condition.get("type") in ("Ready", "Available")
                and _is_false(condition.get("status"))
            ):
                raise RuntimeError(
                    f"{identity} reports {condition.get('type')}=False: "
                    f"{_bounded_diagnostic(condition.get('message', 'no message'), 300)}"
                )


def _service_has_ready_endpoint(
    name: str,
    namespace: str,
    display: str,
    kubeconfig: str,
    deadline: float,
) -> bool:
    """Return whether one ready, non-terminating endpoint backs the Service."""
    code, stdout, stderr = run_kubectl(
        [
            "get",
            "endpointslices.discovery.k8s.io",
            "-n",
            namespace,
            "-l",
            f"kubernetes.io/service-name={name}",
            "-o",
            "json",
        ],
        kubeconfig,
        command_timeout_seconds=_validation_command_timeout(
            deadline, KUBECTL_VALIDATION_COMMAND_TIMEOUT_SECONDS
        ),
        log_output=False,
    )
    if code == -1:
        raise _ValidationTimeout(f"{display} EndpointSlice query timed out")
    if code != 0:
        raise RuntimeError(
            f"{display} EndpointSlice query failed: {_bounded_diagnostic(stderr or stdout)}"
        )

    payload = _parse_json_object(stdout, f"EndpointSlice query for {display}")
    items = payload.get("items")
    # A list response is an EndpointSliceList; anything else is a single slice.
    slices = items if isinstance(items, list) else [payload]
    for endpoint_slice in slices:
        if not isinstance(endpoint_slice, dict):
            continue
        metadata = endpoint_slice.get("metadata", {})
        if isinstance(metadata, dict) and metadata.get("deletionTimestamp") is not None:
            continue
        endpoints = endpoint_slice.get("endpoints", [])
        if not isinstance(endpoints, list):
            continue
        for endpoint in endpoints:
            if not isinstance(endpoint, dict):
                continue
            conditions = endpoint.get("conditions", {})
            if not isinstance(conditions, dict):
                continue
            if _is_true(conditions.get("ready")) and not _is_true(conditions.get("terminating")):
                return True
    return False


def _validate_service_endpoints(
    resource: dict[str, Any],
    kubeconfig: str,
    release_namespace: str,
    deadline: float,
) -> None:
    """Wait, within the validation deadline, for one ready Service endpoint.

    Endpoint readiness is a convergence condition, not an instant contract:
    slow-starting workloads (for example Grafana running its first-boot
    database migrations on a fresh PersistentVolume) legitimately publish
    their ready endpoint minutes after installation. A single-shot check
    failed a healthy live deployment for exactly that reason, so poll until
    the shared validation deadline; a Service that never converges still
    fails with the exact object named. Query and parse failures are not
    convergence conditions and surface immediately.
    """
    spec = resource.get("spec", {})
    selector = spec.get("selector") if isinstance(spec, dict) else None
    if resource.get("kind") != "Service" or not isinstance(selector, dict) or not selector:
        return

    identity = _resource_core_identity(resource, "kubectl output")
    name = identity[2]
    namespace = _resource_namespace(resource) or release_namespace
    display = _display_identity(identity, namespace)

    while not _service_has_ready_endpoint(name, namespace, display, kubeconfig, deadline):
        if deadline - time.monotonic() <= ENDPOINT_READINESS_POLL_SECONDS:
            raise RuntimeError(f"{display} has no ready, non-terminating EndpointSlice endpoint")
        # nosemgrep: arbitrary-sleep - bounded convergence polling within the validation deadline
        time.sleep(ENDPOINT_READINESS_POLL_SECONDS)


def _remove_validation_file(path: str) -> None:
    """Remove validation material, ignoring only an already-absent path."""
    try:
        os.remove(path)
    except FileNotFoundError:
        return


@contextlib.contextmanager
def _secure_manifest_file(manifest: str) -> Iterator[str]:
    """Write a mode-0600 manifest in the system temporary directory and always remove it."""
    fd, path = tempfile.mkstemp(
        prefix="helm-validation-",
        suffix=".yaml",
        dir=tempfile.gettempdir(),
    )
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as manifest_file:
            manifest_file.write(manifest)
        yield path
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)
        _remove_validation_file(path)


class _CrdBundleDownloadError(RuntimeError):
    """A pinned bundle's URL answered with an HTTP status other than 200."""


def _download_crd_bundle(bundle: _PinnedManifestBundle) -> bytes:
    """GET one pinned bundle from its URL; the caller verifies the bytes."""
    # A failed request leaves nothing to release, so the connection guard
    # only needs to cover the checks that run once a response exists.
    response = urllib3.PoolManager().request(
        "GET",
        bundle.url,
        headers={"User-Agent": "gco-helm-installer/1"},
        timeout=urllib3.Timeout(
            connect=CRD_BUNDLE_HTTP_CONNECT_TIMEOUT_SECONDS,
            read=CRD_BUNDLE_HTTP_READ_TIMEOUT_SECONDS,
        ),
        retries=urllib3.Retry(
            total=CRD_BUNDLE_HTTP_MAX_REDIRECTS,
            connect=0,
            read=0,
            redirect=CRD_BUNDLE_HTTP_MAX_REDIRECTS,
            status=0,
            other=0,
            raise_on_redirect=True,
            raise_on_status=True,
        ),
        redirect=True,
    )
    try:
        if response.status != 200:
            raise _CrdBundleDownloadError(
                f"{bundle.name} download returned HTTP {response.status}, expected 200"
            )
        body = response.data
        if not isinstance(body, bytes):
            raise RuntimeError(f"{bundle.name} download returned a non-byte body")
    finally:
        response.release_conn()
    return body


def _baked_crd_bundle(bundle: _PinnedManifestBundle, directory: str) -> bytes:
    """Read one pinned bundle from the directory the image build wrote it to."""
    path = Path(directory) / f"{bundle.name}.yaml"
    try:
        return path.read_bytes()
    except OSError as exc:
        raise RuntimeError(
            f"{bundle.name} cannot be read from the installer image ({exc}). "
            f"{CRD_BUNDLE_DIRECTORY_ENV}={directory} says the image carries every pinned "
            "bundle, so the installer does not download it; rebuild the image from "
            "lambda/helm-installer/Dockerfile, whose build writes them there"
        ) from exc


def _crd_bundle_bytes(bundle: _PinnedManifestBundle) -> bytes:
    """The bundle's bytes, from the image when it carries them, else from its URL."""
    directory = os.environ.get(CRD_BUNDLE_DIRECTORY_ENV)
    if directory:
        return _baked_crd_bundle(bundle, directory)
    return _download_crd_bundle(bundle)


def _verify_crd_bundle(bundle: _PinnedManifestBundle, body: bytes) -> list[dict[str, Any]]:
    """Require ``body`` to be the pinned file and return the resources it holds.

    The size and SHA-256 must match, the bytes must parse as UTF-8 YAML with
    the pinned object and CRD counts and no identity twice, and every CRD
    must carry the pinned version annotation, if the bundle names one.
    """
    if len(body) != bundle.size:
        raise RuntimeError(f"{bundle.name} size mismatch: got {len(body)}, expected {bundle.size}")
    actual_sha256 = hashlib.sha256(body).hexdigest()
    if actual_sha256 != bundle.sha256:
        raise RuntimeError(
            f"{bundle.name} SHA-256 mismatch: got {actual_sha256}, expected {bundle.sha256}"
        )

    try:
        documents = _load_manifest_documents(body.decode("utf-8"))
        resources = _flatten_resources(documents, bundle.name)
    except (UnicodeDecodeError, yaml.YAMLError) as exc:
        raise RuntimeError(f"{bundle.name} is not valid UTF-8 YAML: {exc}") from exc

    identities = [_resource_core_identity(resource, bundle.name) for resource in resources]
    crd_count = sum(kind == "CustomResourceDefinition" for _, kind, _ in identities)
    if len(resources) != bundle.object_count or crd_count != bundle.crd_count:
        raise RuntimeError(
            f"{bundle.name} inventory mismatch: objects={len(resources)}/"
            f"{bundle.object_count}, CRDs={crd_count}/{bundle.crd_count}"
        )
    if len(identities) != len(set(identities)):
        raise RuntimeError(f"{bundle.name} contains duplicate object identities")
    if bundle.version_annotation is not None:
        _require_version_annotation(resources, bundle.version_annotation, bundle.name)
    return resources


@contextlib.contextmanager
def _verified_crd_bundle(
    bundle: _PinnedManifestBundle,
) -> Iterator[tuple[str, list[dict[str, Any]]]]:
    """Read one pinned bundle, verify exact bytes, and expose a mode-0600 file.

    The bytes come from the directory ``GCO_CRD_BUNDLE_DIR`` names when it is
    set (the installer image), and from the bundle's URL otherwise; either way
    they pass the same checks before the caller sees them.
    """
    body = _crd_bundle_bytes(bundle)
    resources = _verify_crd_bundle(bundle, body)

    fd, path = tempfile.mkstemp(
        prefix=f"{bundle.name}-",
        suffix=".yaml",
        dir=tempfile.gettempdir(),
    )
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as manifest_file:
            manifest_file.write(body)
        yield path, resources
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)
        _remove_validation_file(path)


def _download_crd_bundle_with_retries(bundle: _PinnedManifestBundle) -> bytes:
    """Download one pinned bundle, retrying a failed download a bounded number of times.

    Only the download is retried (an HTTP status other than 200, or a
    connection, TLS or read error): bytes that arrive and fail their checks
    are the wrong file, and fail at once.
    """
    attempt = 1
    delay = CRD_BUNDLE_BAKE_FIRST_RETRY_DELAY_SECONDS
    while True:
        try:
            return _download_crd_bundle(bundle)
        except (_CrdBundleDownloadError, urllib3.exceptions.HTTPError) as exc:
            if attempt >= CRD_BUNDLE_BAKE_ATTEMPTS:
                raise
            logger.warning(
                "%s download attempt %d of %d failed (%s); retrying in %.0fs",
                bundle.name,
                attempt,
                CRD_BUNDLE_BAKE_ATTEMPTS,
                exc,
                delay,
            )
            # nosemgrep: arbitrary-sleep - bounded build-time retry of a failed download
            time.sleep(delay)
            attempt += 1
            delay *= 2


def bake_crd_bundles(directory: str) -> list[Path]:
    """Write every pinned bundle to ``directory`` as ``<bundle name>.yaml``.

    The installer image's build runs this, and the image names ``directory``
    in ``GCO_CRD_BUNDLE_DIR`` so the installer reads the files from there.
    Each file is downloaded from its URL (a failed download is retried) and
    must pass the checks the installer runs on it at run time before it is
    written. The files are mode 0644 in a mode-0755 directory, so the image's
    non-root user can read them and not change them.
    """
    target = Path(directory)
    target.mkdir(parents=True, exist_ok=True)
    target.chmod(0o755)
    written: list[Path] = []
    for bundle in ALL_PINNED_CRD_BUNDLES:
        body = _download_crd_bundle_with_retries(bundle)
        _verify_crd_bundle(bundle, body)
        path = target / f"{bundle.name}.yaml"
        path.write_bytes(body)
        path.chmod(0o644)
        logger.info("Baked %s: %d bytes, SHA-256 %s", path, len(body), bundle.sha256)
        written.append(path)
    return written


def _require_version_annotation(
    resources: list[dict[str, Any]], annotation: tuple[str, str], description: str
) -> None:
    """Require ``annotation`` (name, value) on every CRD in ``resources``."""
    name, expected = annotation
    for resource in resources:
        if resource.get("kind") != "CustomResourceDefinition":
            continue
        annotations = resource.get("metadata", {}).get("annotations") or {}
        actual = annotations.get(name)
        if actual != expected:
            identity = _display_identity(_resource_core_identity(resource, description))
            raise RuntimeError(
                f"{description}: {identity} has {name}={actual!r}, expected {expected!r}"
            )


def _wait_for_established_crds(crd_names: list[str], kubeconfig: str) -> None:
    """Return once every named CRD is ``Established``; raise when one does not get there.

    A wait that starts before a new CRD has any status condition fails at once
    (see ``CRD_CONDITIONS_UNSET_ERROR``), so that one failure is tried again
    after a short delay, a bounded number of times. Every other failure is
    final, the wait's own timeout included.
    """
    attempt = 1
    while True:
        code, stdout, stderr = run_kubectl(
            [
                "wait",
                "--for=condition=Established",
                f"--timeout={CRD_ESTABLISHED_TIMEOUT}",
                *(f"crd/{name}" for name in crd_names),
            ],
            kubeconfig,
            command_timeout_seconds=CRD_ESTABLISHED_COMMAND_TIMEOUT_SECONDS,
        )
        if code == 0:
            return
        diagnostic = stderr or stdout
        if attempt >= CRD_ESTABLISHED_WAIT_ATTEMPTS or CRD_CONDITIONS_UNSET_ERROR not in diagnostic:
            raise RuntimeError(
                f"applied CRDs did not become Established: {_bounded_diagnostic(diagnostic)}"
            )
        logger.info(
            "The applied CRDs have no status conditions yet (wait %d of %d); "
            "waiting again in %.0fs",
            attempt,
            CRD_ESTABLISHED_WAIT_ATTEMPTS,
            CRD_ESTABLISHED_RETRY_DELAY_SECONDS,
        )
        # nosemgrep: arbitrary-sleep - bounded retry of a wait that ran before the CRD had a status
        time.sleep(CRD_ESTABLISHED_RETRY_DELAY_SECONDS)
        attempt += 1


def _apply_crd_bundles(
    bundles: tuple[_PinnedManifestBundle, ...],
    kubeconfig: str,
    *,
    wait_established: bool = False,
) -> list[dict[str, Any]]:
    """Server-side apply verified bundles in pinned order, owned by the installer.

    ``--force-conflicts`` takes over fields another manager set (Helm created
    the Prometheus Operator CRDs on the first install), as upstream documents
    for these CRDs. With ``wait_established`` the step returns only once every
    applied CRD is ``Established``, so the chart's custom resources can be
    created right after it.
    """
    evidence: list[dict[str, Any]] = []
    crd_names: list[str] = []
    for bundle in bundles:
        with _verified_crd_bundle(bundle) as (manifest_path, resources):
            code, stdout, stderr = run_kubectl(
                [
                    "apply",
                    "--server-side=true",
                    "--force-conflicts",
                    "--field-manager=gco-helm-installer",
                    "-f",
                    manifest_path,
                ],
                kubeconfig,
                command_timeout_seconds=CRD_BUNDLE_APPLY_COMMAND_TIMEOUT_SECONDS,
            )
            if code != 0:
                raise RuntimeError(
                    f"failed to apply {bundle.name}: {_bounded_diagnostic(stderr or stdout)}"
                )
            crd_names.extend(
                resource["metadata"]["name"]
                for resource in resources
                if resource["kind"] == "CustomResourceDefinition"
            )
            evidence.append(
                {
                    "bundle": bundle.name,
                    "object_count": len(resources),
                    "crd_count": bundle.crd_count,
                    "sha256": bundle.sha256,
                }
            )
    if wait_established and crd_names:
        _wait_for_established_crds(crd_names, kubeconfig)
    return evidence


def _apply_gateway_crds(kubeconfig: str) -> list[dict[str, Any]]:
    """Apply both verified Gateway API bundles before LBC install, and wait until Established.

    Controller v3.8.0 checks for the Gateway API CRDs once, at startup, and
    runs without its Gateway support when they are missing, so they must be
    served before the chart's Helm step starts the controller.
    """
    return _apply_crd_bundles(PINNED_GATEWAY_CRD_BUNDLES, kubeconfig, wait_established=True)


def _apply_prometheus_operator_crds(kubeconfig: str) -> list[dict[str, Any]]:
    """Apply the pinned Prometheus Operator CRDs and wait until they are Established."""
    return _apply_crd_bundles(
        PINNED_PROMETHEUS_OPERATOR_CRD_BUNDLES, kubeconfig, wait_established=True
    )


def _apply_jobset_crds(kubeconfig: str) -> list[dict[str, Any]]:
    """Apply the pinned JobSet CRD and wait until it is Established."""
    return _apply_crd_bundles(PINNED_JOBSET_CRD_BUNDLES, kubeconfig, wait_established=True)


def _apply_lbc_crds(kubeconfig: str) -> list[dict[str, Any]]:
    """Apply the chart's TargetGroupBinding and sibling CRDs and wait until Established."""
    return _apply_crd_bundles(PINNED_LBC_CRD_BUNDLES, kubeconfig, wait_established=True)


def _apply_kuberay_crds(kubeconfig: str) -> list[dict[str, Any]]:
    """Apply the pinned Ray CRDs and wait until they are Established."""
    return _apply_crd_bundles(PINNED_KUBERAY_CRD_BUNDLES, kubeconfig, wait_established=True)


def _owns_pinned_crds(chart_name: str, config: dict[str, Any]) -> bool:
    """Whether the installer applies (and validates) pinned CRDs for this release.

    The JobSet CRD belongs to the Trainer release only while it installs its
    JobSet subchart. With ``jobset.install: false`` (a cluster that runs its
    own JobSet, as the chart documents) Helm installs no JobSet, and applying
    the pinned CRD would overwrite that installation's.
    """
    if chart_name != KUBEFLOW_TRAINER_CHART_NAME:
        return True
    jobset_values = (config.get("values") or {}).get("jobset") or {}
    return jobset_values.get("install", True) is not False


def _apply_chart_crds(
    chart_name: str, kubeconfig: str, config: dict[str, Any] | None = None
) -> list[dict[str, Any]]:
    """Apply the CRDs the installer owns for ``chart_name``, before its Helm upgrade."""
    if chart_name == LBC_CHART_NAME:
        return [*_apply_gateway_crds(kubeconfig), *_apply_lbc_crds(kubeconfig)]
    if chart_name == KUBE_PROMETHEUS_STACK_CHART_NAME:
        return _apply_prometheus_operator_crds(kubeconfig)
    if chart_name == KUBEFLOW_TRAINER_CHART_NAME and _owns_pinned_crds(chart_name, config or {}):
        return _apply_jobset_crds(kubeconfig)
    if chart_name == KUBERAY_CHART_NAME:
        return _apply_kuberay_crds(kubeconfig)
    return []


def _validate_gateway_crds(kubeconfig: str, deadline: float) -> list[dict[str, Any]]:
    """Reverify the pinned Gateway bundles and prove exact live identities and Established=True."""
    return _validate_crd_bundles(PINNED_GATEWAY_CRD_BUNDLES, kubeconfig, deadline)


def _validate_prometheus_operator_crds(kubeconfig: str, deadline: float) -> list[dict[str, Any]]:
    """Prove the live Prometheus Operator CRDs are the pinned release and Established."""
    return _validate_crd_bundles(PINNED_PROMETHEUS_OPERATOR_CRD_BUNDLES, kubeconfig, deadline)


def _validate_jobset_crds(kubeconfig: str, deadline: float) -> list[dict[str, Any]]:
    """Prove the live JobSet CRD is the pinned file (by its marker) and Established."""
    return _validate_crd_bundles(PINNED_JOBSET_CRD_BUNDLES, kubeconfig, deadline)


def _validate_lbc_crds(kubeconfig: str, deadline: float) -> list[dict[str, Any]]:
    """Prove the live TargetGroupBinding and sibling CRDs match the pinned schemas."""
    return _validate_crd_bundles(PINNED_LBC_CRD_BUNDLES, kubeconfig, deadline)


def _validate_kuberay_crds(kubeconfig: str, deadline: float) -> list[dict[str, Any]]:
    """Prove the live Ray CRDs match the pinned schemas and are Established."""
    return _validate_crd_bundles(PINNED_KUBERAY_CRD_BUNDLES, kubeconfig, deadline)


def _canonical_schema_value(value: Any) -> Any:
    """``value`` with integral floats as ints, so YAML ``1.0`` and JSON ``1`` agree."""
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, dict):
        return {key: _canonical_schema_value(child) for key, child in value.items()}
    if isinstance(value, list):
        return [_canonical_schema_value(child) for child in value]
    return value


def _schema_shape(schema: Any, path: str) -> Iterator[str]:
    """Yield every keyword of every node of ``schema`` except its descriptions.

    Types and enum values, ``required`` lists, CEL rules
    (``x-kubernetes-validations``), defaults, patterns, formats, bounds and
    the ``x-kubernetes-*`` markers are all compared, so a release that only
    tightens validation is told apart from the one before it. Descriptions
    are documentation and left out.
    """
    if not isinstance(schema, dict):
        if schema is not None:
            # ``additionalProperties: false`` and similar boolean schemas.
            yield f"{path or '.'} ={json.dumps(schema)}"
        return
    # Every node yields its type, so a property with an empty schema counts.
    yield f"{path or '.'} type={schema.get('type')}"
    for key, value in sorted(schema.items()):
        if key in ("type", "description", "properties", "items", "additionalProperties"):
            continue
        if key in ("allOf", "anyOf", "oneOf") and isinstance(value, list):
            for index, child in enumerate(value):
                yield from _schema_shape(child, f"{path}<{key}{index}>")
            continue
        if key == "not":
            yield from _schema_shape(value, f"{path}<not>")
            continue
        canonical = json.dumps(_canonical_schema_value(value), sort_keys=True)
        yield f"{path or '.'} {key}={canonical}"
    for key, child in (schema.get("properties") or {}).items():
        yield from _schema_shape(child, f"{path}.{key}")
    yield from _schema_shape(schema.get("items"), f"{path}[]")
    yield from _schema_shape(schema.get("additionalProperties"), f"{path}{{}}")


def _crd_schema_shape(resource: dict[str, Any]) -> dict[str, tuple[bool, bool, frozenset[str]]]:
    """``{version: (served, storage, schema shape)}`` of one CRD.

    The API server stores a CRD's schemas as applied (it defaults the CRD's
    names and conversion strategy, not its schemas), so a live CRD has the
    shape of the file last applied to it. A CRD left from an earlier chart
    differs in the fields, enum values, validation rules or defaults the
    pinned file changes.
    """
    return {
        str(version.get("name")): (
            bool(version.get("served")),
            bool(version.get("storage")),
            frozenset(_schema_shape((version.get("schema") or {}).get("openAPIV3Schema"), "")),
        )
        for version in (resource.get("spec") or {}).get("versions") or []
    }


def _require_matching_schemas(
    expected: list[dict[str, Any]], live: list[dict[str, Any]], description: str
) -> None:
    """Require each live CRD to have its pinned file's versions and schema shape."""
    live_shapes = {
        resource["metadata"]["name"]: _crd_schema_shape(resource)
        for resource in live
        if resource.get("kind") == "CustomResourceDefinition"
    }
    for resource in expected:
        if resource.get("kind") != "CustomResourceDefinition":
            continue
        name = resource["metadata"]["name"]
        pinned = _crd_schema_shape(resource)
        actual = live_shapes[name]
        flags = {version: shape[:2] for version, shape in pinned.items()}
        live_flags = {version: shape[:2] for version, shape in actual.items()}
        if live_flags != flags:
            raise RuntimeError(
                f"{description}: {name} lists versions (served, storage) {live_flags}, "
                f"the pinned file {flags}"
            )
        for version, (_served, _storage, fields) in sorted(pinned.items()):
            missing = sorted(fields - actual[version][2])
            extra = sorted(actual[version][2] - fields)
            if missing or extra:
                example = f"lacks {missing[0]!r}" if missing else f"has {extra[0]!r}"
                raise RuntimeError(
                    f"{description}: {name} {version} schema differs from the pinned file "
                    f"({len(missing)} entries missing, {len(extra)} extra; it {example}), "
                    "so the CRD is not the pinned release"
                )


def _validate_crd_bundles(
    bundles: tuple[_PinnedManifestBundle, ...], kubeconfig: str, deadline: float
) -> list[dict[str, Any]]:
    """Reverify each pinned bundle and prove exact live identities plus Established=True CRDs."""
    evidence: list[dict[str, Any]] = []
    for bundle in bundles:
        with _verified_crd_bundle(bundle) as (manifest_path, expected):
            code, stdout, stderr = run_kubectl(
                ["get", "-f", manifest_path, "-o", "json"],
                kubeconfig,
                command_timeout_seconds=_validation_command_timeout(
                    deadline, KUBECTL_VALIDATION_COMMAND_TIMEOUT_SECONDS
                ),
                log_output=False,
            )
            if code == -1:
                raise _ValidationTimeout(f"kubectl get timed out for {bundle.name}")
            if code != 0:
                raise RuntimeError(
                    f"kubectl could not retrieve {bundle.name}: "
                    f"{_bounded_diagnostic(stderr or stdout)}"
                )
            live_payload = _parse_json_object(stdout, f"kubectl get for {bundle.name}")
            live_resources = _flatten_resources(live_payload, f"kubectl output for {bundle.name}")
            _compare_resource_identities(
                expected,
                live_resources,
                bundle.name,
                "default",
            )
            for resource in live_resources:
                _validate_resource_readiness(resource)
            if bundle.version_annotation is not None:
                _require_version_annotation(
                    live_resources, bundle.version_annotation, f"live {bundle.name}"
                )
            if bundle.match_live_schema:
                _require_matching_schemas(expected, live_resources, f"live {bundle.name}")
            evidence.append(
                {
                    "bundle": bundle.name,
                    "object_count": len(live_resources),
                    "crd_count": bundle.crd_count,
                    "sha256": bundle.sha256,
                }
            )
    return evidence


def _validate_enabled_release(
    release: str,
    chart: str,
    version: str,
    namespace: str,
    kubeconfig: str,
    deadline: float,
) -> int:
    code, stdout, stderr = run_helm(
        ["status", release, "-n", namespace, "-o", "json"],
        kubeconfig,
        command_timeout_seconds=_validation_command_timeout(
            deadline, HELM_VALIDATION_COMMAND_TIMEOUT_SECONDS
        ),
        log_output=False,
    )
    if code == -1:
        raise _ValidationTimeout(f"helm status timed out for release {release!r}")
    if code != 0:
        raise RuntimeError(f"helm status failed: {_bounded_diagnostic(stderr or stdout)}")
    status_payload = _parse_json_object(stdout, f"helm status for {release}")
    release_status = status_payload.get("info", {}).get("status")
    if release_status != "deployed":
        raise RuntimeError(f"helm status is {release_status!r}, expected exactly 'deployed'")

    # Release names are DNS labels, so '-' is literal outside a character
    # class. ``re.escape`` handles all regex metacharacters; undoing its
    # unnecessary hyphen escape keeps the expression valid for Helm's Go regex.
    escaped_release = re.escape(release).replace(r"\-", "-")
    code, stdout, stderr = run_helm(
        ["list", "-n", namespace, "--filter", f"^{escaped_release}$", "-o", "json"],
        kubeconfig,
        command_timeout_seconds=_validation_command_timeout(
            deadline, HELM_VALIDATION_COMMAND_TIMEOUT_SECONDS
        ),
        log_output=False,
    )
    if code == -1:
        raise _ValidationTimeout(f"helm list timed out for release {release!r}")
    if code != 0:
        raise RuntimeError(f"helm list failed: {_bounded_diagnostic(stderr or stdout)}")
    try:
        listed = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"helm list for {release} returned invalid JSON: {exc.msg}") from exc
    except TypeError as exc:
        raise RuntimeError(f"helm list for {release} returned invalid JSON: {exc}") from exc
    if not isinstance(listed, list) or len(listed) != 1 or not isinstance(listed[0], dict):
        count = len(listed) if isinstance(listed, list) else "non-list"
        raise RuntimeError(f"helm list returned {count} entries, expected exactly one")
    entry = listed[0]
    expected_chart = f"{chart}-{version}"
    mismatches = {
        field: (entry.get(field), expected)
        for field, expected in (
            ("name", release),
            ("namespace", namespace),
            ("status", "deployed"),
            ("chart", expected_chart),
        )
        if entry.get(field) != expected
    }
    if mismatches:
        raise RuntimeError(f"helm list metadata mismatch: {mismatches}")

    code, manifest, stderr = run_helm(
        ["get", "manifest", release, "-n", namespace],
        kubeconfig,
        command_timeout_seconds=_validation_command_timeout(
            deadline, HELM_VALIDATION_COMMAND_TIMEOUT_SECONDS
        ),
        log_output=False,
    )
    if code == -1:
        raise _ValidationTimeout(f"helm get manifest timed out for release {release!r}")
    if code != 0:
        raise RuntimeError(f"helm get manifest failed: {_bounded_diagnostic(stderr or manifest)}")
    if not manifest.strip():
        raise RuntimeError("helm get manifest returned empty output")
    try:
        rendered = _flatten_resources(list(yaml.safe_load_all(manifest)), f"manifest for {release}")
    except yaml.YAMLError as exc:
        raise RuntimeError(
            f"helm manifest is invalid YAML: {_bounded_diagnostic(exc, 400)}"
        ) from exc
    if not rendered:
        raise RuntimeError("helm get manifest yielded no Kubernetes objects")

    # Charts legitimately render objects into other namespaces (kube-system
    # auth-reader RoleBindings from KEDA/cert-manager/kueue, control-plane
    # metric Services from kube-prometheus-stack). kubectl refuses a single
    # ``-n`` covering mixed namespaces, so retrieval is grouped by each
    # object's effective namespace; objects without an explicit namespace
    # resolve to the release namespace, and kubectl ignores ``-n`` for
    # cluster-scoped kinds.
    grouped: dict[str, list[dict[str, Any]]] = {}
    for resource in rendered:
        grouped.setdefault(_resource_namespace(resource) or namespace, []).append(resource)
    live_resources: list[dict[str, Any]] = []
    for group_namespace in sorted(grouped):
        group_manifest = yaml.safe_dump_all(grouped[group_namespace], sort_keys=False)
        with _secure_manifest_file(group_manifest) as manifest_path:
            code, live_output, stderr = run_kubectl(
                ["get", "-f", manifest_path, "-n", group_namespace, "-o", "json"],
                kubeconfig,
                command_timeout_seconds=_validation_command_timeout(
                    deadline, KUBECTL_VALIDATION_COMMAND_TIMEOUT_SECONDS
                ),
                log_output=False,
            )
            if code == -1:
                raise _ValidationTimeout(f"kubectl get timed out for release {release!r}")
            if code != 0:
                raise RuntimeError(
                    "kubectl could not retrieve every rendered object: "
                    f"{_bounded_diagnostic(stderr or live_output)}"
                )
            live_payload = _parse_json_object(live_output, f"kubectl get for {release}")
            live_resources.extend(_flatten_resources(live_payload, f"kubectl output for {release}"))
    _compare_resource_identities(rendered, live_resources, release, namespace)

    for resource in live_resources:
        _validate_resource_readiness(resource)
        _validate_service_endpoints(resource, kubeconfig, namespace, deadline)
    return len(live_resources)


def _validate_disabled_release(
    release: str, namespace: str, kubeconfig: str, deadline: float
) -> None:
    code, stdout, stderr = run_helm(
        ["status", release, "-n", namespace, "-o", "json"],
        kubeconfig,
        command_timeout_seconds=_validation_command_timeout(
            deadline, HELM_VALIDATION_COMMAND_TIMEOUT_SECONDS
        ),
        log_output=False,
    )
    if code == -1:
        raise _ValidationTimeout(f"helm status timed out for disabled release {release!r}")
    if code == 0:
        raise RuntimeError("disabled release is still present")
    if stdout.strip() or stderr.strip() != _HELM_RELEASE_NOT_FOUND:
        raise RuntimeError(
            "disabled release absence is ambiguous; expected exact "
            f"{_HELM_RELEASE_NOT_FOUND!r}, got {_bounded_diagnostic(stderr or stdout)!r}"
        )


def validate_releases(event: dict[str, Any], kubeconfig: str) -> dict[str, Any]:
    """Validate exact Helm state and Kubernetes convergence for every release."""
    configurations, enabled_releases = _release_configurations(event)
    release_evidence: list[dict[str, Any]] = []
    failures: list[str] = []
    expected_resources = 0
    validated_resources = 0
    validated_releases = 0
    deadline = time.monotonic() + HELM_VALIDATION_TOTAL_TIMEOUT_SECONDS
    # CRDs the installer applies itself (see _apply_chart_crds), proven for
    # each enabled owning release before the release checks.
    pinned_crd_checks = (
        (LBC_CHART_NAME, "gateway_crd_bundles", "Gateway", _validate_gateway_crds),
        (
            KUBE_PROMETHEUS_STACK_CHART_NAME,
            "prometheus_operator_crd_bundles",
            "Prometheus Operator",
            _validate_prometheus_operator_crds,
        ),
        (KUBEFLOW_TRAINER_CHART_NAME, "jobset_crd_bundles", "JobSet", _validate_jobset_crds),
        (LBC_CHART_NAME, "lbc_crd_bundles", "Load Balancer Controller", _validate_lbc_crds),
        (KUBERAY_CHART_NAME, "kuberay_crd_bundles", "KubeRay", _validate_kuberay_crds),
    )
    release_configs = dict(configurations)
    crd_evidence: dict[str, list[dict[str, Any]]] = {}
    for owner, evidence_key, label, validate_crds in pinned_crd_checks:
        crd_evidence[evidence_key] = []
        if owner not in enabled_releases or not _owns_pinned_crds(
            owner, release_configs.get(owner, {})
        ):
            continue
        try:
            crd_evidence[evidence_key] = validate_crds(kubeconfig, deadline)
        except _ValidationTimeout:
            raise
        except Exception as exc:
            raise RuntimeError(
                f"pinned {label} CRD validation failed: {_bounded_diagnostic(exc, 800)}"
            ) from exc
        crd_resource_count = sum(item["object_count"] for item in crd_evidence[evidence_key])
        expected_resources += crd_resource_count
        validated_resources += crd_resource_count

    for release, config in configurations:
        enabled = release in enabled_releases
        try:
            chart, version, namespace = _release_metadata(release, config)
            if enabled:
                resource_count = _validate_enabled_release(
                    release, chart, version, namespace, kubeconfig, deadline
                )
                state = "deployed"
                expected_resources += resource_count
                validated_resources += resource_count
            else:
                _validate_disabled_release(release, namespace, kubeconfig, deadline)
                resource_count = 0
                state = "absent"
            release_evidence.append(
                {
                    "release": release,
                    "namespace": namespace,
                    "chart": chart,
                    "version": version,
                    "enabled": enabled,
                    "status": state,
                    "resource_count": resource_count,
                }
            )
            validated_releases += 1
        except _ValidationTimeout as exc:
            failures.append(f"{release}: {_bounded_diagnostic(exc, 600)}")
            # A timed-out control plane/storage backend is systemic. Continuing
            # would only consume the remaining Lambda budget and risk skipping
            # status recording and secure-file cleanup at the hard deadline.
            break
        except Exception as exc:
            failures.append(f"{release}: {_bounded_diagnostic(exc, 600)}")

    if failures:
        shown = failures[:8]
        if len(failures) > len(shown):
            shown.append(f"... and {len(failures) - len(shown)} more failure(s)")
        summary = f"validated {validated_releases}/{len(configurations)} releases; " + "; ".join(
            shown
        )
        raise RuntimeError(_bounded_diagnostic(summary))

    return {
        "status": "validated",
        "DeploymentToken": event.get("DeploymentToken"),
        "expected_release_count": len(configurations),
        "validated_release_count": validated_releases,
        "expected_resource_count": expected_resources,
        "validated_resource_count": validated_resources,
        "enabled_release_count": len(enabled_releases),
        "disabled_release_count": len(configurations) - len(enabled_releases),
        **crd_evidence,
        "releases": release_evidence,
    }


def _cleanup_stale_webhooks(kubeconfig: str) -> None:
    """Remove MutatingWebhookConfigurations whose service endpoints are unavailable.

    When a webhook's backing pod is down (evicted, pending, crashed), the webhook
    blocks all API mutations for the resources it intercepts. This function detects
    and temporarily removes such webhooks so other Helm charts can upgrade.
    The webhook will be recreated when its chart is successfully reinstalled.
    """
    try:
        # Use kubectl to check for stale webhooks (simpler than kubernetes
        # Python client). Everything below builds its own KUBECONFIG env; an
        # earlier revision also spawned a throwaway `helm --kubeconfig` here
        # "for the env" and discarded every result, which was one helm
        # process per cleanup for nothing.
        import subprocess

        env = os.environ.copy()
        env["KUBECONFIG"] = kubeconfig

        result = subprocess.run(
            [
                "kubectl",
                "get",
                "mutatingwebhookconfigurations",
                "-o",
                "jsonpath={range .items[*]}{.metadata.name}{'\\n'}{end}",
            ],
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
            check=False,
        )
        if result.returncode != 0:
            logger.warning(f"Failed to list webhooks: {result.stderr}")
            return

        for webhook_name in result.stdout.strip().split("\n"):
            if not webhook_name:
                continue

            # Check if the webhook's service has ready endpoints
            svc_result = subprocess.run(
                [
                    "kubectl",
                    "get",
                    "mutatingwebhookconfiguration",
                    webhook_name,
                    "-o",
                    "jsonpath={.webhooks[0].clientConfig.service.namespace}/{.webhooks[0].clientConfig.service.name}",
                ],
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
                check=False,
            )
            if svc_result.returncode != 0 or "/" not in svc_result.stdout:
                continue

            ns, svc = svc_result.stdout.strip().split("/", 1)

            # Check if the service has ready endpoints
            ep_result = subprocess.run(
                [
                    "kubectl",
                    "get",
                    "endpoints",
                    svc,
                    "-n",
                    ns,
                    "-o",
                    "jsonpath={.subsets[*].addresses[*].ip}",
                ],
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
                check=False,
            )

            if not ep_result.stdout.strip():
                logger.warning(
                    f"Webhook {webhook_name} has no ready endpoints "
                    f"(service {ns}/{svc}), temporarily removing..."
                )
                subprocess.run(
                    ["kubectl", "delete", "mutatingwebhookconfiguration", webhook_name],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=15,
                    check=False,
                )

    except Exception as e:
        logger.warning(f"Webhook cleanup failed (non-fatal): {e}")


def handle_task(event: dict[str, Any]) -> dict[str, Any]:
    """Step Functions task entrypoint: install or uninstall a single chart.

    Each chart is its own state-machine task, so this performs exactly one
    helm operation per invocation and raises on failure — retries and ordering
    are owned by the state machine, not this function. That keeps every
    invocation comfortably under the Lambda timeout and gives per-chart retry
    and observability in the Step Functions console.

    Event shape (from the state machine task payload)::

        {
          "Action": "install_chart" | "uninstall_chart" |
                    "quiesce_health_monitor" | "validate_releases",
          "Chart": "<chart name as keyed in charts.yaml>",  # omitted for quiesce/validate
          "ClusterName": "...", "Region": "...",
          "EnabledCharts": ["keda", ...],
          "KedaOperatorRoleArn": "arn:...",   # optional
          "Charts": { "<name>": { ...overrides... } }  # optional
        }

    Returns a small status dict on success; raises on failure so the state
    machine's Retry/Catch handles it.
    """
    action = event["Action"]
    cluster_name = event.get("ClusterName") or os.environ["CLUSTER_NAME"]
    region = event.get("Region") or os.environ["REGION"]

    if action == "quiesce_health_monitor":
        kubeconfig = configure_kubeconfig(cluster_name, region)
        try:
            success, message = quiesce_health_monitor(kubeconfig)
            if not success:
                raise RuntimeError(f"health-monitor quiesce failed: {message}")
            return {"status": "quiesced", "message": message}
        finally:
            with contextlib.suppress(Exception):
                os.remove(kubeconfig)

    if action == "validate_releases":
        try:
            kubeconfig = configure_kubeconfig(cluster_name, region)
            try:
                evidence = validate_releases(event, kubeconfig)
            finally:
                # Validation must not report success while credentials remain
                # in a reusable warm Lambda filesystem. An unlink failure is a
                # validation failure and is recorded by the outer handler.
                _remove_validation_file(kubeconfig)
        except Exception as exc:
            diagnostic = _bounded_diagnostic(exc)
            _record_addon_status("helm-validation", "failed", diagnostic)
            raise RuntimeError(f"helm release validation failed: {diagnostic}") from exc

        message = (
            f"validated {evidence['validated_release_count']}/"
            f"{evidence['expected_release_count']} releases and "
            f"{evidence['validated_resource_count']}/"
            f"{evidence['expected_resource_count']} resources"
        )
        _record_addon_status("helm-validation", "validated", message)
        return evidence

    chart_name = event["Chart"]
    enabled_charts = event.get("EnabledCharts") or []
    chart_overrides = event.get("Charts") or {}
    keda_operator_role_arn = event.get("KedaOperatorRoleArn")

    default_config = load_charts_config().get("charts", {})
    config = dict(default_config.get(chart_name, {}))
    if chart_name in chart_overrides:
        config = deep_merge(config, chart_overrides[chart_name])

    is_enabled = chart_name in enabled_charts

    # Inject the KEDA operator IAM role ARN for IRSA, mirroring the legacy
    # custom-resource path.
    if chart_name == "keda" and keda_operator_role_arn:
        keda_values = config.setdefault("values", {})
        service_account = keda_values.setdefault("serviceAccount", {})
        operator = service_account.setdefault("operator", {})
        annotations = operator.setdefault("annotations", {})
        annotations["eks.amazonaws.com/role-arn"] = keda_operator_role_arn

    namespace = config.get("namespace", "default")
    kubeconfig = configure_kubeconfig(cluster_name, region)
    try:
        disabled_install = action == "install_chart" and not is_enabled
        if action == "install_chart" and is_enabled:
            try:
                _apply_chart_crds(chart_name, kubeconfig, config)
            except Exception as exc:
                # Record it like a failed Helm step, so `gco stacks
                # addons-status` does not keep showing the last good install
                # while Step Functions retries the task.
                _record_addon_status(
                    chart_name, "failed", f"CRD step failed: {_bounded_diagnostic(exc)}"
                )
                raise
        if action == "uninstall_chart" or disabled_install:
            # Disabled chart on an install pass: ensure it's gone (idempotent).
            # Helm's explicit "release: not found" is already reported as
            # success by uninstall_chart; every other error must escape so
            # CloudFormation teardown cannot continue against a live release.
            success, message = uninstall_chart(chart_name, namespace, kubeconfig)
            if not success:
                _record_addon_status(chart_name, "failed", message)
                raise RuntimeError(f"helm uninstall {chart_name} failed: {message}")
            if disabled_install:
                message = f"uninstalled (disabled): {message}"
            _record_addon_status(chart_name, "uninstalled", message)
            return {
                "chart": chart_name,
                "status": "uninstalled",
                "message": message,
            }

        if action == "install_chart":
            value_overrides = chart_overrides.get(chart_name, {}).get("values", {})
            success, message = install_chart(chart_name, config, kubeconfig, value_overrides)
            if not success:
                _record_addon_status(chart_name, "failed", message)
                # Raise so the state machine retries this single chart with
                # backoff rather than failing the whole deploy.
                raise RuntimeError(f"helm install {chart_name} failed: {message}")
            _record_addon_status(chart_name, "installed", message)
            return {"chart": chart_name, "status": "installed", "message": message}

        raise ValueError(f"Unknown Action: {action!r}")
    finally:
        with contextlib.suppress(Exception):
            os.remove(kubeconfig)


def lambda_handler(event: dict[str, Any], context: Any) -> Any:
    """Main Lambda handler.

    Two entrypoints share this function:

    - **Step Functions task** (the current install path): the event carries an
      ``Action`` key and is dispatched to :func:`handle_task`, which operates on
      a single chart and raises on failure.
    - **CloudFormation custom resource** (legacy/fallback): the event carries a
      ``RequestType`` and the whole-chart-set loop below runs.
    """
    if event.get("Action"):
        logger.info(
            "Task event: action=%s chart=%s cluster=%s region=%s",
            event.get("Action"),
            event.get("Chart"),
            event.get("ClusterName"),
            event.get("Region"),
        )
        return handle_task(event)

    logger.info(f"Received event: {json.dumps(event)}")

    request_type = event["RequestType"]
    physical_id = event.get("PhysicalResourceId", f"helm-{event['LogicalResourceId']}")

    try:
        props = event["ResourceProperties"]
        cluster_name = props["ClusterName"]
        region = props["Region"]

        # Load default config and merge with overrides
        default_config = load_charts_config()
        charts_config = default_config.get("charts", {})

        # Apply chart overrides from CloudFormation, which the regional stack
        # sends as one JSON string so their types survive (see
        # _cfn_chart_overrides).
        chart_overrides = _cfn_chart_overrides(props)
        for chart_name, overrides in chart_overrides.items():
            if chart_name in charts_config:
                charts_config[chart_name] = deep_merge(charts_config[chart_name], overrides)
            else:
                charts_config[chart_name] = overrides

        # Apply enabled charts list
        enabled_charts = props.get("EnabledCharts", [])
        if enabled_charts:
            for chart_name in charts_config:
                charts_config[chart_name]["enabled"] = chart_name in enabled_charts

        # Inject KEDA operator IAM role ARN for IRSA if provided
        keda_operator_role_arn = props.get("KedaOperatorRoleArn")
        if keda_operator_role_arn and "keda" in charts_config:
            logger.info(f"Injecting KEDA operator role ARN: {keda_operator_role_arn}")
            keda_values = charts_config["keda"].setdefault("values", {})
            service_account = keda_values.setdefault("serviceAccount", {})
            operator = service_account.setdefault("operator", {})
            annotations = operator.setdefault("annotations", {})
            annotations["eks.amazonaws.com/role-arn"] = keda_operator_role_arn

        # Configure kubeconfig
        kubeconfig = configure_kubeconfig(cluster_name, region)

        results = {}
        failed = []
        uninstall_failed = []

        if request_type in ("Create", "Update"):
            # Install/upgrade enabled charts with retry for transient failures
            # (e.g., webhook not ready yet, API server temporarily unavailable).
            # Tunables at the top of this module.
            max_retries = HELM_INSTALL_MAX_RETRIES
            retry_delay = HELM_INSTALL_RETRY_DELAY_SECONDS

            # First pass: uninstall disabled charts that were previously installed.
            # A genuine uninstall error is a failed convergence operation; only
            # Helm's explicit "not found" result is idempotent success.
            for chart_name, config in charts_config.items():
                if not config.get("enabled", False):
                    namespace = config.get("namespace", "default")
                    logger.info(f"Chart {chart_name} is disabled, checking if installed...")
                    success, message = uninstall_chart(chart_name, namespace, kubeconfig)
                    if success:
                        message = f"uninstalled (disabled): {message}"
                    results[chart_name] = message
                    if not success:
                        uninstall_failed.append(chart_name)

            # Second pass: install/upgrade enabled charts
            for chart_name, config in charts_config.items():
                if not config.get("enabled", False):
                    continue

                _apply_chart_crds(chart_name, kubeconfig, config)
                value_overrides = chart_overrides.get(chart_name, {}).get("values", {})
                success, message = install_chart(chart_name, config, kubeconfig, value_overrides)
                results[chart_name] = message

                if not success:
                    failed.append(chart_name)

            # Retry failed charts — transient issues (webhook races, API timeouts)
            # often resolve after other charts finish installing
            for attempt in range(1, max_retries + 1):
                if not failed:
                    break

                # If failures look like webhook issues, temporarily remove stale
                # MutatingWebhookConfigurations whose endpoints are unavailable.
                # This breaks the deadlock where a down webhook blocks all upgrades.
                if any(
                    "webhook" in results.get(c, "").lower()
                    or "no endpoints" in results.get(c, "").lower()
                    for c in failed
                ):
                    logger.info("Detected webhook-related failures, cleaning stale webhooks...")
                    _cleanup_stale_webhooks(kubeconfig)

                logger.info(
                    f"Retrying {len(failed)} failed chart(s) "
                    f"(attempt {attempt}/{max_retries}, waiting {retry_delay}s)..."
                )
                import time

                time.sleep(retry_delay)

                retry_list = failed.copy()
                failed = []
                for chart_name in retry_list:
                    config = charts_config[chart_name]
                    value_overrides = chart_overrides.get(chart_name, {}).get("values", {})
                    success, message = install_chart(
                        chart_name, config, kubeconfig, value_overrides
                    )
                    results[chart_name] = message
                    if not success:
                        failed.append(chart_name)
                    else:
                        logger.info(f"Retry succeeded for {chart_name}")

            if failed:
                logger.warning(f"Charts still failing after {max_retries} retries: {failed}")

            # Keep uninstall failures out of the install retry loop: retrying
            # one as an install would recreate the disabled release. They still
            # participate in the final FAILED response.
            failed.extend(uninstall_failed)

        elif request_type == "Delete":
            # Uninstall charts (in reverse order)
            for chart_name, config in reversed(list(charts_config.items())):
                if not config.get("enabled", False):
                    continue

                namespace = config.get("namespace", "default")
                success, message = uninstall_chart(chart_name, namespace, kubeconfig)
                results[chart_name] = message

                if not success:
                    failed.append(chart_name)

        # Clean up kubeconfig
        import contextlib

        with contextlib.suppress(Exception):
            os.remove(kubeconfig)

        # Prepare response
        response_data = {
            "Results": json.dumps(results),
            "InstalledCharts": ",".join(
                [k for k, v in results.items() if "Successfully" in str(v)]
            ),
            "FailedCharts": ",".join(failed),
        }

        if failed:
            send_response(
                event,
                context,
                FAILED,
                response_data,
                physical_id,
                f"Failed charts: {', '.join(failed)}",
            )
        else:
            send_response(event, context, SUCCESS, response_data, physical_id)

    except Exception as e:
        logger.error(f"Error: {e}", exc_info=True)
        # Delete errors are intentionally failures. Reporting success here lets
        # CloudFormation remove the EKS/access resources while Helm releases
        # (and their external load balancers/webhooks) are still live.
        send_response(event, context, FAILED, {}, physical_id, str(e))
