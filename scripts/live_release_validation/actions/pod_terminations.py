"""pod-terminations: prove how Job pods ended stays on their Jobs once the pods are gone."""

from __future__ import annotations

from typing import Any

from ..checks.cluster import cluster_kubectl
from ..checks.pod_terminations import run_pod_terminations_probe
from ..models import RunContext


def action_pod_terminations(ctx: RunContext) -> dict[str, Any]:
    """Kill one Job pod at its memory limit and evict another, then read their records back.

    Both Jobs run in the first Region through the GCO API. Once neither pod
    exists, Get Job and Get Job Pods must report the first as ``OOMKilled``
    with exit code 137 and the evicted one with the ``DisruptionTarget``
    reason ``EvictionByEvictionAPI``, each on the EC2 instance it ran on
    (:mod:`..checks.pod_terminations`). The tunnelled kubectl session deletes
    and evicts the pods.
    """
    with cluster_kubectl(ctx, ctx.deployment_regions[0]) as kubectl:
        evidence = run_pod_terminations_probe(ctx, kubectl)
    ctx.checkpoint.state["pod_terminations_validation"] = evidence
    ctx.persist()
    return evidence
