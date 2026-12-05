"""The ordered live-validation action registry.

This is the single source of truth for which actions exist, what each one
promises, the order they run in, and which actions must precede them. The
runner derives selection, dependency expansion, and ``--actions all`` from
this mapping alone, and ``tests/test_live_release_validation_structure.py``
holds it in lockstep with the contract table in
``docs/LIVE_RELEASE_VALIDATION.md``.

Registering a new action is one entry here plus one module under
``actions/``; see ``scripts/live_release_validation/README.md``.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .actions import (
    action_analytics,
    action_api_lifecycle,
    action_baseline,
    action_central_queue_lifecycle,
    action_convergence,
    action_deploy,
    action_destroy,
    action_eks_capabilities,
    action_final_inventory,
    action_hyperpod,
    action_inference,
    action_keep_warm,
    action_network_posture,
    action_opencost,
    action_platform_workloads,
    action_pod_terminations,
    action_policy,
    action_preflight,
    action_sandboxes,
    action_schedulers,
    action_sqs_lifecycle,
    action_topology,
    action_tracing,
)
from .models import RunContext

ActionHandler = Callable[[RunContext], dict[str, Any]]


@dataclass(frozen=True)
class ActionDefinition:
    """One selectable action and its safety dependencies."""

    name: str
    description: str
    dependencies: tuple[str, ...]
    handler: ActionHandler


def build_action_registry() -> dict[str, ActionDefinition]:
    """Return actions in dependency-safe execution order."""
    definitions = (
        ActionDefinition(
            "preflight",
            "Verify exact git, account, configuration, and ownership identity",
            (),
            action_preflight,
        ),
        ActionDefinition(
            "baseline",
            "Capture protected CloudFormation, ECR, and Transaction Search baselines",
            ("preflight",),
            action_baseline,
        ),
        ActionDefinition(
            "deploy",
            "Deploy the configured GCO topology",
            ("baseline",),
            action_deploy,
        ),
        ActionDefinition(
            "topology",
            "Verify stacks, EKS, API endpoints, queues, and DynamoDB",
            ("deploy",),
            action_topology,
        ),
        ActionDefinition(
            "inference",
            "Run the vLLM/SGLang/Triton matrix (incl. the Mooncake store), then prove stable absence",
            ("topology",),
            action_inference,
        ),
        ActionDefinition(
            "policy",
            "Require all three admission layers to be readable per Region",
            ("topology",),
            action_policy,
        ),
        ActionDefinition(
            "api",
            "Run the authenticated API Job lifecycle",
            ("topology",),
            action_api_lifecycle,
        ),
        ActionDefinition(
            "sqs",
            "Run the direct regional SQS Job lifecycle",
            ("topology",),
            action_sqs_lifecycle,
        ),
        ActionDefinition(
            "central-queue",
            "Run the idempotent DynamoDB-backed queue lifecycle",
            ("topology",),
            action_central_queue_lifecycle,
        ),
        ActionDefinition(
            "schedulers",
            "Prove every enabled batch scheduler against a scheduling-gated workload",
            ("topology",),
            action_schedulers,
        ),
        ActionDefinition(
            "hyperpod",
            "Prove the SageMaker HyperPod instance group joined the cluster and runs work",
            ("topology",),
            action_hyperpod,
        ),
        ActionDefinition(
            "sandboxes",
            "Prove a Kueue-queued Job runs inside an AWS Nitro Sandbox",
            ("topology",),
            action_sandboxes,
        ),
        ActionDefinition(
            "keep-warm",
            "Prove back-to-back keep-warm GPU Jobs share one node and their idle time is recorded",
            ("topology",),
            action_keep_warm,
        ),
        ActionDefinition(
            "pod-terminations",
            "Prove an OOM-killed and an evicted Job pod keep how they ended on their Jobs "
            "once the pods are gone",
            ("topology",),
            action_pod_terminations,
        ),
        ActionDefinition(
            "opencost",
            "Require healthy, data-returning OpenCost and a working cost report pipeline",
            ("topology",),
            action_opencost,
        ),
        ActionDefinition(
            "convergence",
            "Require stable SQS/DLQ and DynamoDB convergence",
            ("topology",),
            action_convergence,
        ),
        ActionDefinition(
            "tracing",
            "Require every traced service's spans in Transaction Search, with a joined "
            "cost-monitor span",
            ("topology",),
            action_tracing,
        ),
        ActionDefinition(
            "analytics",
            "Prove Studio sign-in, profile ownership, the EFS home and user removal in the "
            "analytics environment",
            ("topology",),
            action_analytics,
        ),
        # The two cluster-facing checks run after every workload action on
        # purpose: a zero restart count and an intact policy posture mean more
        # once the services have carried real Job, queue, and inference traffic.
        ActionDefinition(
            "platform-workloads",
            "Require converged, restart-free, drain-safe platform services with the "
            "configured autoscalers",
            ("topology",),
            action_platform_workloads,
        ),
        ActionDefinition(
            "network-posture",
            "Prove the shipped NetworkPolicies decide traffic on the live cluster",
            ("topology",),
            action_network_posture,
        ),
        ActionDefinition(
            "eks-capabilities",
            "Require every configured EKS Capability (ACK, kro) attached, ACTIVE and drift-free",
            ("topology",),
            action_eks_capabilities,
        ),
        ActionDefinition(
            "destroy",
            "Destroy all run-owned infrastructure in dependency order",
            ("deploy",),
            action_destroy,
        ),
        ActionDefinition(
            "final-inventory",
            "Verify zero residual resources and exact baseline preservation",
            ("destroy",),
            action_final_inventory,
        ),
    )
    return {definition.name: definition for definition in definitions}
