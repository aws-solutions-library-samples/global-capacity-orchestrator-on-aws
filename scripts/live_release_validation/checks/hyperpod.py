"""SageMaker HyperPod: the regional stack's instance group joins the EKS cluster and runs work.

Every release run turns HyperPod on through the run-scoped ``hyperpod_overrides``
CDK context (:data:`RELEASE_HYPERPOD_OVERRIDES`): one small GPU instance group
and one small CPU-only group, whose nodes join the regional EKS cluster during
the deploy. The probe then proves the path the feature exists for:

1. SageMaker describes the cluster the stack published as ``InService`` with
   every instance group at its target count, and lists every instance
   ``Running``;
2. every HyperPod node carries the ``gco.aws/accelerator`` label its instance
   type classifies as (so HyperPod applied the instance group's labels), is
   selected by exactly one DaemonSet of 51-hyperpod-health-monitoring-agent.yaml
   (each DaemonSet's node affinity evaluated against the node's labels, so
   the check knows nothing of which label the manifest selects on), and runs
   one agent pod from it, ``Ready`` on the pinned image tag with no container
   restarts;
3. a Job labelled for the ``gco-hyperpod`` Kueue queue, requesting one GPU,
   completes through the GCO API (the same crash-safe lifecycle every
   scheduler probe uses), which proves the queue admitted it onto the
   HyperPod flavor and the device plugin pinned to those nodes advertised the
   GPU;
4. the API's placement report says the pod ran on a ``hyperpod`` node.

The account preflight that runs before the deploy (``actions/preflight.py``)
checks the same block with ``cli.hyperpod_preflight``.
"""

from __future__ import annotations

import json
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

from cli.hyperpod_preflight import raw_hyperpod_config
from gco.hyperpod_accelerators import ACCELERATOR_LABEL, accelerator_class
from gco.hyperpod_config import (
    CAPACITY_PROVIDER_HYPERPOD,
    CAPACITY_PROVIDER_LABEL,
    HEALTH_MONITORING_AGENT_TAG,
    HYPERPOD_NAMESPACE,
    HYPERPOD_OVERRIDES_CONTEXT_KEY,
    HyperpodConfigError,
    apply_hyperpod_overrides,
    cluster_name,
    hyperpod_enabled,
    validate_hyperpod_config,
)

from ..models import RunContext
from .cluster import KubectlRunner, cluster_kubectl, kubectl_json
from .jobs import _run_api_transport_lifecycle

#: The ``hyperpod_overrides`` context every release-run CDK invocation carries:
#: the cheapest GPU type the HyperPod ``for cluster usage`` quotas commonly
#: allow, one instance, plus one CPU-only instance (the type HyperPod's own
#: agent release was tested on), so every agent DaemonSet but the Neuron one
#: is proven on a real node for the cost of two small nodes.
#: Deep health checks stay off, and explicitly so rather than by the block's
#: default: SageMaker refuses ``InstanceConnectivity`` for ``ml.g4dn.xlarge``
#: (``CreateCluster`` failed the second #502 release attempt with the list of
#: families it accepts), and the checks hold a new instance for about two
#: hours, which a release run proving the node path has no use for.
RELEASE_HYPERPOD_OVERRIDES: dict[str, Any] = {
    "enabled": True,
    "instance_groups": [
        {
            "name": "gco-hyperpod",
            "instance_type": "ml.g4dn.xlarge",
            "instance_count": 1,
            "deep_health_checks": [],
        },
        {
            "name": "gco-hyperpod-cpu",
            "instance_type": "ml.m5.xlarge",
            "instance_count": 1,
            "deep_health_checks": [],
        },
    ],
}
#: GCO's copy of HyperPod's health-monitoring agent chart, relative to the repo.
AGENT_MANIFEST = Path(
    "lambda/kubectl-applier-simple/manifests/51-hyperpod-health-monitoring-agent.yaml"
)
#: How long the agent pods get to be Ready on every HyperPod node.
_AGENT_TIMEOUT_SECONDS = 600
_INSTANCE_TYPE_LABEL = "node.kubernetes.io/instance-type"
#: The node-affinity operators the selector evaluation knows. Kubernetes also
#: has Gt and Lt, which the agent manifest has no use for; a DaemonSet that
#: uses one fails the check instead of being guessed at.
_AFFINITY_OPERATORS = frozenset({"In", "NotIn", "Exists", "DoesNotExist"})

#: SageMaker's healthy states for the cluster and its instances.
_CLUSTER_READY = "InService"
_INSTANCE_READY = "Running"
_MANIFEST = "hyperpod-smoke-job.yaml"
_PATH = "hyperpod"


class HyperpodValidationError(RuntimeError):
    """The deployed HyperPod cluster did not behave as the block configured."""


def hyperpod_overrides_json() -> str:
    """Canonical JSON for the ``hyperpod_overrides`` context and the resume identity."""
    return json.dumps(RELEASE_HYPERPOD_OVERRIDES, sort_keys=True, separators=(",", ":"))


def effective_hyperpod_config(ctx: RunContext, region: str) -> dict[str, Any]:
    """The validated ``hyperpod`` block the deploy used for ``region``.

    cdk.json's block with the Region's ``hyperpod_regions`` overlay, then the
    run's ``hyperpod_overrides`` (from the settings, so a sibling harness that
    sets none sees cdk.json alone), validated the way the regional stack
    validates it.
    """
    overrides = ctx.settings.hyperpod_overrides_json or None
    try:
        raw = apply_hyperpod_overrides(raw_hyperpod_config(ctx.cdk_context, region), overrides)
        return validate_hyperpod_config(raw)
    except HyperpodConfigError as exc:
        raise HyperpodValidationError(f"{region}: the hyperpod block is invalid: {exc}") from exc


def effective_hyperpod_enablement(ctx: RunContext) -> dict[str, Any]:
    """Whether the run deploys HyperPod in its probe Region, and what decided it."""
    region = ctx.deployment_regions[0]
    config = effective_hyperpod_config(ctx, region)
    enabled = hyperpod_enabled(config)
    overrides = ctx.settings.hyperpod_overrides_json
    if overrides and json.loads(overrides).get("enabled"):
        source = f"run-override ({HYPERPOD_OVERRIDES_CONTEXT_KEY})"
    else:
        source = "cdk.json hyperpod"
    return {
        "enabled": enabled,
        "source": source,
        "region": region,
        "cluster_name": cluster_name(config, ctx.config.project_name),
        "instance_groups": [
            {
                "name": group["name"],
                "instance_type": group["instance_type"],
                "instance_count": group["instance_count"],
            }
            for group in config["instance_groups"]
        ],
    }


def _check_cluster(ctx: RunContext, region: str, config: dict[str, Any]) -> dict[str, Any]:
    """SageMaker's view of the deployed cluster: InService, every group full, every node Running."""
    name = cluster_name(config, ctx.config.project_name)
    sagemaker = ctx.session.client("sagemaker", region_name=region)
    cluster = sagemaker.describe_cluster(ClusterName=name)
    status = str(cluster.get("ClusterStatus") or "")
    problems: list[str] = []
    if status != _CLUSTER_READY:
        failure = str(cluster.get("FailureMessage") or "")
        problems.append(
            f"cluster {name} is {status or 'unknown'}, not {_CLUSTER_READY}"
            + (f" ({failure})" if failure else "")
        )
    expected = {str(g["name"]): int(g["instance_count"]) for g in config["instance_groups"]}
    groups: list[dict[str, Any]] = []
    seen: set[str] = set()
    for group in cluster.get("InstanceGroups") or []:
        group_name = str(group.get("InstanceGroupName") or "")
        current = int(group.get("CurrentCount") or 0)
        target = int(group.get("TargetCount") or 0)
        seen.add(group_name)
        groups.append(
            {
                "name": group_name,
                "instance_type": group.get("InstanceType"),
                "current": current,
                "target": target,
                "status": group.get("Status"),
            }
        )
        wanted = expected.get(group_name)
        if wanted is None:
            problems.append(f"instance group {group_name} is not in the block")
        elif current != wanted or target != wanted:
            problems.append(
                f"instance group {group_name} has {current} of {target} instances, "
                f"the block asks for {wanted}"
            )
    for missing in sorted(set(expected) - seen):
        problems.append(f"instance group {missing} is missing from the cluster")

    nodes: list[dict[str, Any]] = []
    for page in sagemaker.get_paginator("list_cluster_nodes").paginate(ClusterName=name):
        for node in page.get("ClusterNodeSummaries") or []:
            node_status = str((node.get("InstanceStatus") or {}).get("Status") or "")
            nodes.append(
                {
                    "instance_id": node.get("InstanceId"),
                    "instance_group": node.get("InstanceGroupName"),
                    "instance_type": node.get("InstanceType"),
                    "status": node_status,
                }
            )
            if node_status != _INSTANCE_READY:
                problems.append(
                    f"instance {node.get('InstanceId')} in {node.get('InstanceGroupName')} is "
                    f"{node_status or 'unknown'}, not {_INSTANCE_READY}"
                )
    if len(nodes) != sum(expected.values()):
        problems.append(
            f"SageMaker lists {len(nodes)} instance(s), the block asks for {sum(expected.values())}"
        )
    if problems:
        raise HyperpodValidationError(f"{region}: " + "; ".join(problems))
    return {
        "name": name,
        "arn": cluster.get("ClusterArn"),
        "status": status,
        "node_recovery": cluster.get("NodeRecovery"),
        "instance_groups": groups,
        "nodes": nodes,
    }


def agent_selectors(repo_root: Path) -> dict[str, dict[str, Any]]:
    """``{DaemonSet: its pod spec}`` for every DaemonSet of the agent manifest, in file order.

    Read from the manifest the deploy applied, so the check follows the copy:
    :func:`daemonset_selects` evaluates each pod spec's node selection against
    a node's labels.
    """
    selectors: dict[str, dict[str, Any]] = {}
    for document in yaml.safe_load_all((repo_root / AGENT_MANIFEST).read_text("utf-8")):
        if isinstance(document, dict) and document.get("kind") == "DaemonSet":
            selectors[str(document["metadata"]["name"])] = dict(
                document["spec"]["template"]["spec"]
            )
    if not selectors:
        raise HyperpodValidationError(f"{AGENT_MANIFEST} names no agent DaemonSet")
    return selectors


def _requirement_matches(
    daemonset: str, requirement: Mapping[str, Any], labels: Mapping[str, str]
) -> bool:
    """One ``matchExpressions`` entry against a node's labels, as Kubernetes evaluates it.

    ``NotIn`` and ``DoesNotExist`` match a node without the label.
    """
    key = str(requirement.get("key") or "")
    operator = str(requirement.get("operator") or "")
    values = {str(value) for value in requirement.get("values") or []}
    if operator not in _AFFINITY_OPERATORS:
        raise HyperpodValidationError(
            f"{AGENT_MANIFEST}: {daemonset} selects nodes with operator {operator or 'none'} "
            f"on {key}, which the check does not evaluate"
        )
    if operator == "In":
        return key in labels and labels[key] in values
    if operator == "NotIn":
        return key not in labels or labels[key] not in values
    return (key in labels) == (operator == "Exists")


def daemonset_selects(
    daemonset: str, pod_spec: Mapping[str, Any], labels: Mapping[str, str]
) -> bool:
    """Whether the scheduler would place ``daemonset``'s pod on a node with ``labels``.

    The pod's ``nodeSelector`` (every pair) and its required node affinity:
    the ``nodeSelectorTerms`` are ORed and each term's ``matchExpressions``
    ANDed; a term without expressions matches no node, as in Kubernetes.
    Taints are not evaluated: every agent DaemonSet tolerates them all.
    Every expression is evaluated, so an operator the check does not know, or
    ``matchFields`` (node fields rather than labels), fails it on the first
    node rather than only on the nodes that reach it.
    """
    node_selector = pod_spec.get("nodeSelector") or {}
    selected = all(labels.get(str(key)) == str(value) for key, value in node_selector.items())
    affinity = (pod_spec.get("affinity") or {}).get("nodeAffinity") or {}
    required = affinity.get("requiredDuringSchedulingIgnoredDuringExecution")
    if required is None:
        return selected
    matched = False
    for term in required.get("nodeSelectorTerms") or []:
        if term.get("matchFields"):
            raise HyperpodValidationError(
                f"{AGENT_MANIFEST}: {daemonset} selects nodes by matchFields, which the check "
                "does not evaluate"
            )
        results = [
            _requirement_matches(daemonset, expression, labels)
            for expression in term.get("matchExpressions") or []
        ]
        matched = matched or (bool(results) and all(results))
    return selected and matched


def _agent_problems(
    nodes: list[dict[str, Any]],
    pods: list[dict[str, Any]],
    selectors: Mapping[str, Mapping[str, Any]],
    expected_nodes: int,
) -> tuple[list[str], list[dict[str, Any]]]:
    """What keeps each HyperPod node from running exactly its one healthy agent."""
    problems: list[str] = []
    if len(nodes) != expected_nodes:
        problems.append(
            f"{len(nodes)} node(s) carry {CAPACITY_PROVIDER_LABEL}={CAPACITY_PROVIDER_HYPERPOD}, "
            f"SageMaker lists {expected_nodes}"
        )
    node_names = {str(node["metadata"]["name"]) for node in nodes}
    by_node: dict[str, list[dict[str, Any]]] = {}
    for pod in pods:
        if str((pod.get("metadata", {}).get("labels") or {}).get("app") or "") not in selectors:
            continue
        node_name = str(pod.get("spec", {}).get("nodeName") or "")
        if node_name and node_name not in node_names:
            problems.append(
                f"agent pod {pod['metadata']['name']} runs on {node_name}, which is not a HyperPod node"
            )
        by_node.setdefault(node_name, []).append(pod)
    evidence: list[dict[str, Any]] = []
    for node in nodes:
        name = str(node["metadata"]["name"])
        labels = {
            str(key): str(value) for key, value in (node["metadata"].get("labels") or {}).items()
        }
        instance_type = labels.get(_INSTANCE_TYPE_LABEL, "")
        # The label is GCO's (each instance group's KubernetesConfig.Labels),
        # so a node whose value is not its type's class runs without the
        # labels the deploy gave its group.
        accelerator = labels.get(ACCELERATOR_LABEL)
        wanted = accelerator_class(instance_type)
        if accelerator != wanted:
            found = (
                f"{ACCELERATOR_LABEL}={accelerator}"
                if accelerator is not None
                else f"no {ACCELERATOR_LABEL} label"
            )
            problems.append(
                f"node {name} ({instance_type}) has {found}, expected {wanted}: HyperPod has not "
                "applied the instance group's labels"
            )
        selecting = [
            daemonset
            for daemonset, pod_spec in selectors.items()
            if daemonset_selects(daemonset, pod_spec, labels)
        ]
        if len(selecting) != 1:
            problems.append(
                f"node {name} ({instance_type}) is selected by {len(selecting)} agent DaemonSet(s)"
                f" ({', '.join(selecting) or 'none'}), expected exactly one"
            )
            continue
        expected = selecting[0]
        running = by_node.get(name, [])
        if len(running) != 1:
            problems.append(
                f"node {name} ({instance_type}) runs {len(running)} agent pod(s), expected one of {expected}"
            )
            continue
        pod = running[0]
        pod_name = str(pod["metadata"]["name"])
        daemonset = str(pod["metadata"]["labels"]["app"])
        status = pod.get("status") or {}
        ready = status.get("phase") == "Running" and any(
            condition.get("type") == "Ready" and condition.get("status") == "True"
            for condition in status.get("conditions") or []
        )
        restarts = sum(
            int(c.get("restartCount") or 0) for c in status.get("containerStatuses") or []
        )
        images = [str(c.get("image") or "") for c in pod.get("spec", {}).get("containers") or []]
        if daemonset != expected:
            problems.append(f"node {name} ({instance_type}) runs {daemonset}, expected {expected}")
        if not ready:
            problems.append(
                f"agent pod {pod_name} on {name} is not Ready ({status.get('phase') or 'no phase'})"
            )
        if restarts:
            problems.append(f"agent pod {pod_name} on {name} restarted {restarts} time(s)")
        if not images or any(
            not image.endswith(f":{HEALTH_MONITORING_AGENT_TAG}") for image in images
        ):
            problems.append(
                f"agent pod {pod_name} on {name} does not run tag {HEALTH_MONITORING_AGENT_TAG}"
            )
        evidence.append(
            {
                "node": name,
                "instance_type": instance_type,
                "accelerator": accelerator,
                "daemonset": daemonset,
                "pod": pod_name,
                "ready": ready,
                "restarts": restarts,
                "image_tag": HEALTH_MONITORING_AGENT_TAG,
                "labels": labels,
            }
        )
    return problems, evidence


def check_health_agents(
    ctx: RunContext, region: str, kubectl: KubectlRunner, *, expected_nodes: int
) -> list[dict[str, Any]]:
    """Every HyperPod node runs exactly one healthy agent; raises :class:`HyperpodValidationError`.

    Polls for up to :data:`_AGENT_TIMEOUT_SECONDS`, because the agent pods
    start once each node joins; a restart counts as a failure, so a container
    that crashed on the locked-down pod spec cannot pass.
    """
    selectors = agent_selectors(ctx.settings.repo_root)
    agents = sorted(selectors)
    record: dict[str, Any] = {}
    deadline = time.monotonic() + _AGENT_TIMEOUT_SECONDS
    while True:
        nodes = (
            kubectl_json(
                kubectl,
                record,
                "get",
                "nodes",
                "--selector",
                f"{CAPACITY_PROVIDER_LABEL}={CAPACITY_PROVIDER_HYPERPOD}",
                timeout=60,
            )
            or {}
        )
        pods = (
            kubectl_json(
                kubectl,
                record,
                "get",
                "pods",
                "--namespace",
                HYPERPOD_NAMESPACE,
                "--selector",
                f"app in ({','.join(agents)})",
                timeout=60,
            )
            or {}
        )
        problems, evidence = _agent_problems(
            list(nodes.get("items") or []), list(pods.get("items") or []), selectors, expected_nodes
        )
        if not problems:
            return evidence
        if time.monotonic() >= deadline:
            raise HyperpodValidationError(f"{region}: " + "; ".join(problems))
        time.sleep(ctx.settings.poll_interval_seconds)


def probe_hyperpod(ctx: RunContext) -> dict[str, Any]:
    """Prove the deployed HyperPod capacity end to end; raises :class:`HyperpodValidationError`."""
    region = ctx.deployment_regions[0]
    config = effective_hyperpod_config(ctx, region)
    evidence: dict[str, Any] = {
        "region": region,
        "cluster": _check_cluster(ctx, region, config),
    }
    with cluster_kubectl(ctx, region) as kubectl:
        evidence["agents"] = check_health_agents(
            ctx, region, kubectl, expected_nodes=len(evidence["cluster"]["nodes"])
        )
    lifecycle = _run_api_transport_lifecycle(
        ctx, manifest_filename=_MANIFEST, path=_PATH, marker_prefix=_PATH.upper()
    )
    scheduling = lifecycle.get("scheduling") or {}
    capacity_type = scheduling.get("node_capacity_type")
    if capacity_type != "hyperpod":
        raise HyperpodValidationError(
            f"{region}: the hyperpod probe Job ran on a {capacity_type or 'unknown'} node "
            f"({scheduling.get('node_name') or 'no node reported'}), not a HyperPod node"
        )
    evidence["job"] = lifecycle
    return evidence
