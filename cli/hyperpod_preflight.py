"""Preflight for the ``hyperpod`` block: what would make the deploy fail or the nodes never join.

``gco stacks hyperpod preflight`` and the hook on ``gco stacks deploy`` run
these checks for every Region whose block turns HyperPod on. Like the PCS
preflight (:mod:`cli.pcs_preflight`, whose check/report shapes this module
shares): an AWS error while checking is a warning, and only a fact that would
break the deploy is a failure.

Checks, per Region:

- ``agent-image``: SageMaker HyperPod publishes a health-monitoring agent
  image for the Region (the regional stack refuses to synthesize otherwise).
- ``kubernetes-version``: SageMaker HyperPod's ``CreateCluster`` accepts the
  EKS minor the cluster will run, and HyperPod publishes a node AMI for it.
  HyperPod picks the AMI from the cluster's version then; a minor without one
  (the newest EKS minor, until HyperPod catches up) fails the deploy an hour
  in. The AMI is read from the public SSM tree
  ``/aws/service/sagemaker-hyperpod/ami/x86_64/eks-<minor>-...``. The tree is
  not the whole answer: it can list a minor before ``CreateCluster`` accepts
  it, and no API lists the minors ``CreateCluster`` accepts, so a minor above
  :data:`HYPERPOD_CREATE_CLUSTER_NEWEST_K8S` fails without reading it. Before
  the first deploy that minor is cdk.json ``kubernetes_version``; once the
  cluster exists it is the version the cluster reports, because a cluster
  upgraded outside the deploy no longer matches cdk.json. A cdk.json minor
  below the running one fails (EKS cannot downgrade), as does one more than a
  minor above it (EKS upgrades one minor at a time); one minor above is the
  in-place upgrade the deploy runs before HyperPod is created, so that minor is
  the one checked.
- ``instance-types``: every instance group's ``<type> for cluster usage``
  Service Quota covers its ``instance_count``: the account's applied value,
  else AWS's default for a quota never changed; a type with neither is not a
  HyperPod type in this Region.
- ``health-agent``: per instance group, the ``gco.aws/accelerator`` value its
  type gets from the accelerator catalog, and so which health-monitoring
  agent DaemonSet its nodes run (:mod:`gco.hyperpod_accelerators`). A type
  the installed botocore's SageMaker model does not list in
  ``ClusterInstanceType`` (a typo, or a type HyperPod does not offer, such as
  ``ml.inf2.*``) is a warning: ``CreateCluster`` would refuse it an hour into
  the deploy, but a botocore older than the service can lag a new type.
- ``training-plans``: every ``training_plan_arn`` names a plan that exists,
  is usable by a HyperPod cluster, is ``Active`` or ``Scheduled``, reserves
  the group's instance type and sits in the configured zone.
- ``availability-zone``: a configured zone exists in the Region.
- ``eks-cluster``: the regional EKS cluster, once deployed, is ``ACTIVE`` and
  authenticates with access entries (the nodes join through one).
- ``cluster-name``: no HyperPod cluster of the same name that this project
  does not own already exists in the Region.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import boto3
import botocore
from botocore.exceptions import BotoCoreError, ClientError

from gco.config_blocks import deep_merge
from gco.hyperpod_accelerators import (
    ACCELERATOR_LABEL,
    AGENT_DAEMONSETS,
    AcceleratorCatalogError,
    accelerator_class,
    hyperpod_instance_types,
)
from gco.hyperpod_config import (
    HEALTH_MONITORING_AGENT_ACCOUNTS,
    HYPERPOD_FEATURE_KEY,
    HYPERPOD_OVERRIDES_CONTEXT_KEY,
    HYPERPOD_REGIONS_KEY,
    HyperpodConfigError,
    apply_hyperpod_overrides,
    cluster_name,
    validate_hyperpod_config,
)

from .pcs_preflight import (
    FAIL,
    PASS,
    SKIP,
    WARN,
    Check,
    ClientFactory,
    PcsPreflightError,
    _cdk_context,
    _Checker,
    _error_text,
    project_name,
)

__all__ = [
    "FAIL",
    "HYPERPOD_AMI_PARAMETER_ROOT",
    "HYPERPOD_CREATE_CLUSTER_NEWEST_K8S",
    "PASS",
    "SKIP",
    "WARN",
    "Check",
    "HyperpodPreflightError",
    "HyperpodPreflightReport",
    "load_hyperpod_config",
    "load_kubernetes_version",
    "preflight_kwargs",
    "project_name",
    "raw_hyperpod_config",
    "render_report",
    "run_preflight",
    "summarize",
]

#: Training-plan states an instance group can launch into.
_USABLE_PLAN_STATES = frozenset({"Active", "Scheduled"})
_HYPERPOD_TARGET = "hyperpod-cluster"

#: The public SSM tree of HyperPod node AMIs for EKS orchestration, one leaf per
#: EKS minor (``.../eks-1.36-amazon-linux-2023/latest/ami-id``). Which minors
#: appear is which ones HyperPod has node AMIs for; neither the tree nor the
#: docs page says which minors ``CreateCluster`` accepts (see below).
HYPERPOD_AMI_PARAMETER_ROOT = "/aws/service/sagemaker-hyperpod/ami/x86_64"
_HYPERPOD_AMI_MINOR = re.compile(r"/eks-(\d+\.\d+)-amazon-linux-(?:2|2023)/latest/ami-id$")

#: The newest EKS minor SageMaker HyperPod's ``CreateCluster`` is known to
#: accept. The AMI tree above can run ahead of it: on 2026-11-23 the tree carried
#: ``eks-1.37`` while ``CreateCluster`` refused 1.37 an hour into a deploy
#: ("Specified EKS cluster version is not supported. Supported versions are
#: 1.29, ... 1.36"). So can the HyperPod EKS prerequisites page: on
#: 2026-12-01 it listed 1.31 through 1.37, and a release run with this pin
#: raised to 1.37 was refused the same way in us-east-1. ``CreateCluster`` has
#: no dry run and no API lists the minors it accepts, so the preflight fails a
#: minor above this one. Raise it once a release run (``gco release validate
#: --kubernetes-version <minor>``) has created a HyperPod cluster at the next
#: minor; the monthly dependency scan reports when the AMI tree reaches past it.
#: 1.37 since 2026-12-23, when a release run created a HyperPod cluster at EKS
#: 1.37 in us-east-1.
HYPERPOD_CREATE_CLUSTER_NEWEST_K8S = "1.37"


class HyperpodPreflightError(RuntimeError):
    """The block could not be read or validated; nothing was checked."""


@dataclass
class HyperpodPreflightReport:
    """Every check for one Region's block."""

    region: str
    enabled: bool
    cluster: str
    checks: list[Check] = field(default_factory=list)

    @property
    def failures(self) -> list[Check]:
        return [check for check in self.checks if check.status == FAIL]

    @property
    def ok(self) -> bool:
        return not self.failures

    def to_dict(self) -> dict[str, Any]:
        return {
            "region": self.region,
            "enabled": self.enabled,
            "cluster": self.cluster,
            "ok": self.ok,
            "checks": [check.to_dict() for check in self.checks],
        }


# ---------------------------------------------------------------------------
# cdk.json
# ---------------------------------------------------------------------------


def raw_hyperpod_config(context: Mapping[str, Any], region: str) -> object:
    """The ``hyperpod`` block for ``region`` as the loader layers it (overlay, then overrides)."""
    global_raw = context.get(HYPERPOD_FEATURE_KEY)
    overlays = context.get(HYPERPOD_REGIONS_KEY)
    overrides = context.get(HYPERPOD_OVERRIDES_CONTEXT_KEY)
    if isinstance(overlays, Mapping) and isinstance(overlays.get(region), Mapping):
        base: Mapping[str, Any] = global_raw if isinstance(global_raw, Mapping) else {}
        return apply_hyperpod_overrides(
            deep_merge(base, overlays[region], none_keeps_mapping=False), overrides
        )
    return apply_hyperpod_overrides(global_raw, overrides)


def load_hyperpod_config(
    region: str, *, cdk_json_path: Path | None = None, force_enabled: bool = False
) -> dict[str, Any]:
    """The validated ``hyperpod`` block for ``region`` as the regional stack will read it.

    ``force_enabled`` mirrors the run-scoped ``--enable hyperpod`` override.
    """
    try:
        context = _cdk_context(cdk_json_path)
    except PcsPreflightError as exc:  # a missing or unparsable cdk.json
        raise HyperpodPreflightError(str(exc)) from exc
    try:
        config = validate_hyperpod_config(raw_hyperpod_config(context, region))
    except HyperpodConfigError as exc:
        raise HyperpodPreflightError(
            f"cdk.json hyperpod block is invalid for {region}: {exc}"
        ) from exc
    if force_enabled:
        config["enabled"] = True
    return config


def load_kubernetes_version(*, cdk_json_path: Path | None = None) -> str:
    """cdk.json ``context.kubernetes_version``, the minor the regional clusters run.

    The config loader requires the key, so a cdk.json without it (or with a
    non-string) is a broken checkout rather than something to default.
    """
    try:
        context = _cdk_context(cdk_json_path)
    except PcsPreflightError as exc:  # a missing or unparsable cdk.json
        raise HyperpodPreflightError(str(exc)) from exc
    version = context.get("kubernetes_version")
    if not isinstance(version, str) or not version.strip():
        raise HyperpodPreflightError(
            "cdk.json context.kubernetes_version is missing or not a string"
        )
    return version.strip()


def preflight_kwargs(*, cdk_json_path: Path | None = None) -> dict[str, Any]:
    """The keyword arguments :func:`run_preflight` needs beyond the block: the cluster minor.

    ``gco stacks hyperpod preflight`` and the deploy hook call this through
    the generic preflight-feature wiring in ``cli/commands/stacks_cmd.py``.
    """
    return {"kubernetes_version": load_kubernetes_version(cdk_json_path=cdk_json_path)}


# ---------------------------------------------------------------------------
# Live checks
# ---------------------------------------------------------------------------


def _minor_key(minor: str) -> tuple[int, ...]:
    return tuple(int(part) for part in minor.split("."))


def _hyperpod_eks_minors(checker: _Checker) -> list[str] | None:
    """The EKS minors HyperPod publishes a node AMI for in the Region, ascending."""

    def collect() -> list[str]:
        minors: set[str] = set()
        paginator = checker.client("ssm").get_paginator("get_parameters_by_path")
        for page in paginator.paginate(Path=HYPERPOD_AMI_PARAMETER_ROOT, Recursive=True):
            for parameter in page.get("Parameters") or []:
                match = _HYPERPOD_AMI_MINOR.search(str(parameter.get("Name") or ""))
                if match:
                    minors.add(match.group(1))
        return sorted(minors, key=_minor_key)

    result = checker.guarded("kubernetes-version", collect)
    return list(result) if isinstance(result, list) else None


@dataclass(frozen=True)
class _ClusterLookup:
    """One ``DescribeCluster`` of the regional EKS cluster, shared by two checks.

    ``cluster`` is ``None`` before the first deploy and when the call failed;
    ``error`` says which, so ``eks-cluster`` can warn about a failed call while
    ``kubernetes-version`` falls back to cdk.json in both cases.
    """

    cluster: dict[str, Any] | None
    error: str | None = None

    @property
    def version(self) -> str | None:
        version = (self.cluster or {}).get("version")
        return version.strip() if isinstance(version, str) and version.strip() else None


def _describe_eks_cluster(checker: _Checker, eks_cluster_name: str) -> _ClusterLookup:
    try:
        response = checker.client("eks").describe_cluster(name=eks_cluster_name)
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ResourceNotFoundException":
            return _ClusterLookup(cluster=None)
        return _ClusterLookup(cluster=None, error=_error_text(exc))
    except BotoCoreError as exc:
        return _ClusterLookup(cluster=None, error=_error_text(exc))
    return _ClusterLookup(cluster=dict(response.get("cluster") or {}))


def _effective_minor(
    checker: _Checker, configured: str, running: str | None, eks_cluster_name: str
) -> tuple[str | None, str]:
    """The minor HyperPod's ``CreateCluster`` would see, and how it was decided.

    Returns ``(None, "")`` when the deploy itself would fail on the version,
    after recording that failure.
    """
    if running is None:
        return configured, "cdk.json kubernetes_version"
    if running == configured:
        return configured, f"{eks_cluster_name} runs it"
    try:
        run_key, want_key = _minor_key(running), _minor_key(configured)
    except ValueError:
        return configured, f"cdk.json kubernetes_version; {eks_cluster_name} reports {running!r}"
    if want_key < run_key:
        checker.add(
            "kubernetes-version",
            FAIL,
            f"cdk.json kubernetes_version {configured} is below the {running} {eks_cluster_name} "
            f"already runs, and EKS cannot downgrade a cluster, so the deploy would fail; set "
            f"kubernetes_version to {running}",
        )
        return None, ""
    one_minor_up = len(run_key) == len(want_key) == 2 and want_key == (
        run_key[0],
        run_key[1] + 1,
    )
    if not one_minor_up:
        checker.add(
            "kubernetes-version",
            FAIL,
            f"cdk.json kubernetes_version {configured} is more than one minor above the "
            f"{running} {eks_cluster_name} runs, and EKS upgrades one minor at a time, so the "
            "deploy would fail; step kubernetes_version up one minor per deploy",
        )
        return None, ""
    return configured, f"the deploy upgrades {eks_cluster_name} from {running} before HyperPod"


def _above_create_cluster_ceiling(minor: str) -> bool:
    """Whether ``minor`` is newer than :data:`HYPERPOD_CREATE_CLUSTER_NEWEST_K8S`.

    A minor that does not parse is left to the AMI-tree check, which reports
    it as a minor without an AMI.
    """
    try:
        return _minor_key(minor) > _minor_key(HYPERPOD_CREATE_CLUSTER_NEWEST_K8S)
    except ValueError:
        return False


def _check_kubernetes_version(
    checker: _Checker, kubernetes_version: str, lookup: _ClusterLookup, eks_cluster_name: str
) -> None:
    minor, source = _effective_minor(checker, kubernetes_version, lookup.version, eks_cluster_name)
    if minor is None:
        return  # the failure is already recorded
    if _above_create_cluster_ceiling(minor):
        ceiling = HYPERPOD_CREATE_CLUSTER_NEWEST_K8S
        refused = (
            f"EKS {minor} ({source}): SageMaker HyperPod's CreateCluster accepts EKS minors up "
            f"to {ceiling} (HYPERPOD_CREATE_CLUSTER_NEWEST_K8S; its node AMI tree can list a "
            "newer minor first), so CreateCluster would fail; "
        )
        if lookup.version is not None and minor == lookup.version:
            remedy = (
                "EKS cannot downgrade a running cluster, so HyperPod can join this one only "
                f"once CreateCluster accepts {minor}"
            )
        else:
            remedy = (
                f"deploy the cluster at {ceiling} (cdk.json kubernetes_version, or "
                "--kubernetes-version on gco release validate) — EKS cannot downgrade a running "
                "cluster"
            )
        checker.add("kubernetes-version", FAIL, refused + remedy)
        return
    minors = _hyperpod_eks_minors(checker)
    if minors is None:
        return  # the warning is already recorded
    if not minors:
        checker.add(
            "kubernetes-version",
            WARN,
            f"no HyperPod node AMI parameters under {HYPERPOD_AMI_PARAMETER_ROOT} in "
            f"{checker.region}; cannot confirm HyperPod supports EKS {minor}",
        )
    elif minor in minors:
        checker.add(
            "kubernetes-version",
            PASS,
            f"EKS {minor} ({source}): HyperPod publishes a node AMI (newest {minors[-1]})",
        )
    elif lookup.version is not None and minor == lookup.version:
        checker.add(
            "kubernetes-version",
            FAIL,
            f"EKS {minor} ({source}): SageMaker HyperPod publishes no node AMI for this minor "
            f"in {checker.region} (it does for {', '.join(minors)}), so CreateCluster would "
            "fail; EKS cannot downgrade a running cluster, so HyperPod can join this one only "
            "once HyperPod publishes the AMI",
        )
    else:
        checker.add(
            "kubernetes-version",
            FAIL,
            f"EKS {minor} ({source}): SageMaker HyperPod publishes no node AMI for this minor "
            f"in {checker.region} (it does for {', '.join(minors)}), so CreateCluster would "
            "fail; deploy the cluster at a supported minor (cdk.json kubernetes_version, or "
            "--kubernetes-version on gco release validate) — EKS cannot downgrade a running "
            "cluster",
        )


def _check_agent_image(checker: _Checker) -> None:
    if checker.region in HEALTH_MONITORING_AGENT_ACCOUNTS:
        checker.add("agent-image", PASS, "health-monitoring agent image published for this Region")
        return
    checker.add(
        "agent-image",
        FAIL,
        f"SageMaker HyperPod publishes no health-monitoring agent for {checker.region}; "
        f"supported: {', '.join(sorted(HEALTH_MONITORING_AGENT_ACCOUNTS))}",
    )


_CLUSTER_USAGE_SUFFIX = " for cluster usage"


def _cluster_usage_quotas(checker: _Checker, operation: str) -> dict[str, float] | None:
    """``instance type -> quota`` for every ``<type> for cluster usage`` quota ``operation`` lists.

    ``operation`` is ``list_service_quotas`` (the account's applied values) or
    ``list_aws_default_service_quotas`` (AWS's defaults). An AWS error records
    a warning and returns ``None``.
    """

    def collect() -> dict[str, float]:
        quotas: dict[str, float] = {}
        paginator = checker.client("service-quotas").get_paginator(operation)
        for page in paginator.paginate(ServiceCode="sagemaker"):
            for quota in page.get("Quotas") or []:
                name = str(quota.get("QuotaName") or "")
                if name.endswith(_CLUSTER_USAGE_SUFFIX):
                    quotas[name.removesuffix(_CLUSTER_USAGE_SUFFIX)] = float(
                        quota.get("Value") or 0
                    )
        return quotas

    result = checker.guarded("instance-types", collect)
    return dict(result) if isinstance(result, dict) else None


def _check_instance_types(checker: _Checker, config: Mapping[str, Any]) -> None:
    groups = list(config["instance_groups"])
    if not groups:
        checker.add("instance-types", SKIP, "no instance groups")
        return
    applied = _cluster_usage_quotas(checker, "list_service_quotas")
    if applied is None:
        return  # the warning is already recorded
    wanted: dict[str, int] = {}
    for group in groups:
        wanted[str(group["instance_type"])] = wanted.get(str(group["instance_type"]), 0) + int(
            group["instance_count"]
        )
    # ListServiceQuotas omits a quota that has no applied value (the account
    # never had it changed), so such a type is looked up among the defaults.
    defaults: dict[str, float] | None = {}
    if any(instance_type not in applied for instance_type in wanted):
        defaults = _cluster_usage_quotas(checker, "list_aws_default_service_quotas")
    for instance_type, count in wanted.items():
        note = ""
        if instance_type in applied:
            quota = applied[instance_type]
        elif defaults is None:
            continue  # its default could not be read; the warning is recorded
        elif instance_type in defaults:
            quota = defaults[instance_type]
            note = " (the default; no increase applied)"
        else:
            checker.add(
                "instance-types",
                FAIL,
                f"{instance_type}: no '{instance_type}{_CLUSTER_USAGE_SUFFIX}' quota in "
                f"{checker.region}; not a HyperPod instance type here",
            )
            continue
        if count > quota:
            checker.add(
                "instance-types",
                FAIL,
                f"{instance_type}: instance groups ask for {count}, the account's "
                f"'for cluster usage' quota is {quota:g}{note}; request an increase",
            )
        else:
            checker.add(
                "instance-types",
                PASS,
                f"{instance_type}: {count} of {quota:g} quota for cluster usage{note}",
            )


def _check_health_agents(checker: _Checker, config: Mapping[str, Any]) -> None:
    """Per instance group: its type's accelerator class, so the agent its nodes run.

    The class is the ``gco.aws/accelerator`` value the regional stack labels
    the group's nodes with, and the agent DaemonSet that selects it follows.
    A type botocore's SageMaker model does not offer HyperPod warns instead.
    """
    groups = list(config["instance_groups"])
    if not groups:
        checker.add("health-agent", SKIP, "no instance groups")
        return
    try:
        classes = {
            str(g["instance_type"]): accelerator_class(str(g["instance_type"])) for g in groups
        }
    except AcceleratorCatalogError as exc:
        checker.add(
            "health-agent",
            FAIL,
            f"{exc}; the regional stack labels HyperPod nodes from it, so synthesis would fail",
        )
        return
    offered: frozenset[str] | None
    try:
        offered, unread = hyperpod_instance_types(), ""
    except Exception as exc:  # a botocore without the SageMaker model or the shape
        offered, unread = None, _error_text(exc)
    for group in groups:
        name, instance_type = str(group["name"]), str(group["instance_type"])
        if offered is not None and instance_type not in offered:
            checker.add(
                "health-agent",
                WARN,
                f"{name}: {instance_type} is not in botocore {botocore.__version__}'s SageMaker "
                "ClusterInstanceType list: a typo, or a type HyperPod does not offer, which "
                "CreateCluster would refuse (or a type newer than this botocore)",
            )
            continue
        accelerator = classes[instance_type]
        detail = (
            f"{name}: {instance_type} is {ACCELERATOR_LABEL}={accelerator}, so its nodes run "
            f"{AGENT_DAEMONSETS[accelerator]}"
        )
        if offered is None:
            checker.add(
                "health-agent",
                WARN,
                f"{detail}; could not read the HyperPod instance types from botocore: {unread}",
            )
        else:
            checker.add("health-agent", PASS, detail)


def _plan_name(arn: str) -> str:
    return arn.rsplit("/", 1)[-1]


def _check_training_plans(checker: _Checker, config: Mapping[str, Any]) -> None:
    groups = [g for g in config["instance_groups"] if g.get("training_plan_arn")]
    if not groups:
        checker.add("training-plans", SKIP, "no instance group names a training plan")
        return
    sagemaker = checker.client("sagemaker")
    zone = config.get("availability_zone")
    for group in groups:
        arn = str(group["training_plan_arn"])
        name = _plan_name(arn)

        def describe(plan: str = name) -> dict[str, Any] | None:
            try:
                return dict(sagemaker.describe_training_plan(TrainingPlanName=plan))
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") in (
                    "ResourceNotFound",
                    "ResourceNotFoundException",
                ):
                    return None
                raise

        recorded = len(checker.checks)
        plan = checker.guarded("training-plans", describe)
        if plan is None:
            if len(checker.checks) == recorded:  # no warning recorded: the plan is absent
                checker.add(
                    "training-plans", FAIL, f"{group['name']}: training plan {name} does not exist"
                )
            continue
        problems: list[str] = []
        status = str(plan.get("Status") or "")
        if status not in _USABLE_PLAN_STATES:
            problems.append(f"status {status or 'unknown'}")
        targets = [str(t) for t in plan.get("TargetResources") or []]
        if _HYPERPOD_TARGET not in targets:
            problems.append(f"targets {', '.join(targets) or 'nothing'}, not {_HYPERPOD_TARGET}")
        summaries = [dict(s) for s in plan.get("ReservedCapacitySummaries") or []]
        types = {str(s.get("InstanceType")) for s in summaries}
        if types and str(group["instance_type"]) not in types:
            problems.append(f"reserves {', '.join(sorted(types))}, not {group['instance_type']}")
        zones = {str(s.get("AvailabilityZone")) for s in summaries if s.get("AvailabilityZone")}
        if zone and zones and str(zone) not in zones:
            problems.append(f"sits in {', '.join(sorted(zones))}, not {zone}")
        if problems:
            checker.add("training-plans", FAIL, f"{group['name']}: {name} " + "; ".join(problems))
        else:
            checker.add(
                "training-plans",
                PASS,
                f"{group['name']}: {name} {status}, {group['instance_type']}"
                + (f" in {', '.join(sorted(zones))}" if zones else ""),
            )


def _check_availability_zone(checker: _Checker, config: Mapping[str, Any]) -> None:
    zone = config.get("availability_zone")
    if not zone:
        checker.add("availability-zone", SKIP, "none configured: the first EKS-supported subnet")
        return

    def describe() -> list[dict[str, Any]]:
        response = checker.client("ec2").describe_availability_zones(
            ZoneNames=[str(zone)], AllAvailabilityZones=False
        )
        return [dict(z) for z in response.get("AvailabilityZones") or []]

    try:
        zones = describe()
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "InvalidParameterValue":
            checker.add("availability-zone", FAIL, f"{zone} is not a zone of {checker.region}")
            return
        checker.add("availability-zone", WARN, f"could not check: {_error_text(exc)}")
        return
    except Exception as exc:  # BotoCoreError and friends
        checker.add("availability-zone", WARN, f"could not check: {_error_text(exc)}")
        return
    state = str(zones[0].get("State") or "") if zones else ""
    if state == "available":
        checker.add("availability-zone", PASS, f"{zone} is available")
    else:
        checker.add("availability-zone", FAIL, f"{zone}: {state or 'not found'}")


def _check_eks_cluster(checker: _Checker, eks_cluster_name: str, lookup: _ClusterLookup) -> None:
    if lookup.error is not None:
        checker.add("eks-cluster", WARN, f"could not check: {lookup.error}")
        return
    cluster = lookup.cluster
    if cluster is None:
        checker.add(
            "eks-cluster",
            SKIP,
            f"{eks_cluster_name} is not deployed yet; the deploy creates it and HyperPod joins it",
        )
        return
    status = str(cluster.get("status") or "")
    mode = str(((cluster.get("accessConfig") or {}).get("authenticationMode")) or "")
    if status != "ACTIVE":
        checker.add("eks-cluster", FAIL, f"{eks_cluster_name} is {status or 'unknown'}, not ACTIVE")
    elif mode not in ("API", "API_AND_CONFIG_MAP"):
        checker.add(
            "eks-cluster",
            FAIL,
            f"{eks_cluster_name} authenticates with {mode or 'unknown'}; HyperPod nodes join "
            "through an access entry (API or API_AND_CONFIG_MAP)",
        )
    else:
        checker.add("eks-cluster", PASS, f"{eks_cluster_name} ACTIVE, access entries {mode}")


def _check_cluster_name(checker: _Checker, name: str, project: str) -> None:
    sagemaker = checker.client("sagemaker")

    def find() -> dict[str, Any] | None:
        paginator = sagemaker.get_paginator("list_clusters")
        for page in paginator.paginate(NameContains=name):
            for summary in page.get("ClusterSummaries") or []:
                if str(summary.get("ClusterName")) == name:
                    return dict(summary)
        return None

    summary = checker.guarded("cluster-name", find)
    if summary is None:
        if not any(c.name == "cluster-name" for c in checker.checks):
            checker.add("cluster-name", PASS, f"{name} is free")
        return
    arn = str(summary.get("ClusterArn") or "")

    def tags() -> dict[str, str]:
        found: dict[str, str] = {}
        for page in sagemaker.get_paginator("list_tags").paginate(ResourceArn=arn):
            found.update({str(t.get("Key")): str(t.get("Value")) for t in page.get("Tags") or []})
        return found

    owned = checker.guarded("cluster-name", tags)
    if owned is None:
        return
    if owned.get("gco:project") == project:
        checker.add(
            "cluster-name",
            PASS,
            f"{name} exists ({summary.get('ClusterStatus')}) and belongs to this project",
        )
    else:
        checker.add(
            "cluster-name",
            FAIL,
            f"{name} already exists in {checker.region} and this project does not own it; "
            "set hyperpod.cluster_name",
        )


def run_preflight(
    region: str,
    config: Mapping[str, Any],
    *,
    project: str,
    kubernetes_version: str,
    client_factory: ClientFactory = boto3.client,
) -> HyperpodPreflightReport:
    """Check the validated ``hyperpod`` block for ``region`` against the live account.

    ``kubernetes_version`` is the minor the deploy asks for (cdk.json
    ``kubernetes_version``, or the run's override). The regional cluster is
    described once, first: its own version decides the ``kubernetes-version``
    check once it exists, and its status the ``eks-cluster`` one.
    """
    checker = _Checker(region, client_factory)
    name = cluster_name(config, project)
    eks_cluster_name = f"{project}-{region}"
    lookup = _describe_eks_cluster(checker, eks_cluster_name)
    _check_agent_image(checker)
    _check_kubernetes_version(checker, kubernetes_version, lookup, eks_cluster_name)
    _check_instance_types(checker, config)
    _check_health_agents(checker, config)
    _check_training_plans(checker, config)
    _check_availability_zone(checker, config)
    _check_eks_cluster(checker, eks_cluster_name, lookup)
    _check_cluster_name(checker, name, project)
    return HyperpodPreflightReport(
        region=region, enabled=bool(config.get("enabled")), cluster=name, checks=checker.checks
    )


_MARKS = {PASS: "✓", FAIL: "✗", WARN: "!", SKIP: "-"}


def render_report(report: HyperpodPreflightReport) -> str:
    """The report as the terminal shows it."""
    lines = [
        f"\n  SageMaker HyperPod preflight — {report.region} "
        f"({'enabled' if report.enabled else 'disabled in cdk.json'}): {report.cluster}",
        "  " + "-" * 70,
    ]
    for check in report.checks:
        lines.append(f"  {_MARKS[check.status]} {check.name:<18} {check.detail}")
    if not report.checks:
        lines.append("  (nothing to check)")
    failures = report.failures
    lines.append("")
    lines.append(f"  {len(failures)} failure(s)" if failures else "  ready: no failures")
    return "\n".join(lines)


def summarize(reports: Iterable[HyperpodPreflightReport]) -> dict[str, Any]:
    """The machine-readable document ``--output json`` prints."""
    items = [report.to_dict() for report in reports]
    return {"ok": all(item["ok"] for item in items), "regions": items}
