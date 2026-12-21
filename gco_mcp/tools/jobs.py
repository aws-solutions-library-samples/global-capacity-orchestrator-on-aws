"""Job management MCP tools."""

import asyncio
import contextlib
from typing import Literal

from .. import cli_runner
from ..audit import audit_logged
from ..feature_flags import FLAG_DESTRUCTIVE_OPERATIONS, is_enabled
from ..server import mcp


async def _ctx_warning(message: str) -> None:
    """Emit ``ctx.warning(...)`` from inside a tool body, no-op when no Context.

    The destructive ``delete_job`` tool runs short — we don't need the
    full long-task progress stack, just an audited warning back to the
    operator (and the audit log via the middleware spy).
    """
    try:
        from fastmcp.server.dependencies import get_context

        ctx = get_context()
    except Exception:
        return
    with contextlib.suppress(Exception):
        await ctx.warning(message)


@mcp.tool(tags={"safe", "jobs"})
@audit_logged
def list_jobs(
    region: str | None = None,
    namespace: str | None = None,
    status: Literal["pending", "running", "succeeded", "failed"] | None = None,
) -> str:
    """List jobs across GCO clusters.

    Args:
        region: AWS region (e.g. us-east-1). If omitted, lists across all regions;
            a region that cannot be read is listed under ``errors`` and fails
            the call, with the other regions' jobs returned under ``output``.
        namespace: Filter by Kubernetes namespace.
        status: Filter by job status: pending, running, succeeded, or failed
            (the values ``gco jobs list --status`` accepts).
    """
    args = ["jobs", "list"]
    if region:
        args += ["-r", region]
    else:
        args += ["--all-regions"]
    if namespace:
        args += ["-n", namespace]
    if status:
        args += ["-s", status]
    return cli_runner._run_cli(*args)


@mcp.tool(tags={"low-risk", "jobs"})
@audit_logged
def submit_job_sqs(
    manifest_path: str,
    region: str | None = None,
    namespace: str | None = None,
    priority: int | None = None,
    sandbox: Literal["isolated"] | None = None,
    keep_warm: bool = False,
    local_zone: str | None = None,
    allow_local_zones: bool = False,
    auto_region: bool = False,
) -> str:
    """Submit a job via SQS queue (recommended for production).

    The job is queued in ``region`` and runs there; the result's ``region``
    names it. The tool never falls back to a default Region: without
    ``region``, ``auto_region`` or a ``local_zone`` it returns
    ``code: region_required``.

    Args:
        manifest_path: Path to the YAML manifest file, relative to the
            project root (an absolute path must also be inside it).
        region: Target AWS region for the SQS queue.
        auto_region: Have GCO pick the Region instead: it reads the manifest
            and ranks the deployed Regions on capacity for the GPUs it
            requests, and a manifest routed to SageMaker HyperPod is ranked
            only among the Regions running HyperPod (the call fails when none
            does). Ignored with ``region`` or ``local_zone``. To weigh where
            the job's input data is, call recommend_region with ``data`` or
            ``datasets`` and pass its Region here.
        namespace: Override the namespace in the manifest.
        priority: Job priority (0-100, higher = more important).
        sandbox: "isolated" runs every pod in an AWS Nitro Sandbox (EKS 1.36+,
            CPU only; see docs/NITRO_SANDBOXES.md).
        keep_warm: Run the GPU pods on the keep-warm pool, whose empty nodes
            are kept for cdk.json gpu_keep_warm.window so the next keep-warm
            GPU Job reuses the node (see docs/GPU_KEEP_WARM.md).
        local_zone: Run every pod in this AWS Local Zone of the Region, such
            as us-west-2-lax-1a (cdk.json local_zones; see docs/LOCAL_ZONES.md).
        allow_local_zones: Let the pods run in the Region's Local Zones when
            its Availability Zones cannot place them.
    """
    rejected = cli_runner.reject_paths_outside_project_root(manifest_path=manifest_path)
    if rejected is not None:
        return rejected
    rejected = cli_runner.reject_missing_region(region, auto_region, local_zone)
    if rejected is not None:
        return rejected
    args = ["jobs", "submit-sqs", manifest_path]
    if region:
        args += ["-r", region]
    if auto_region:
        args.append("--auto-region")
    if namespace:
        args += ["-n", namespace]
    if priority is not None:
        args += ["--priority", str(priority)]
    if sandbox:
        args += ["--sandbox", sandbox]
    if keep_warm:
        args.append("--keep-warm")
    if local_zone:
        args += ["--local-zone", local_zone]
    if allow_local_zones:
        args.append("--allow-local-zones")
    return cli_runner._run_cli(*args)


@mcp.tool(tags={"low-risk", "jobs"})
@audit_logged
def submit_job_api(
    manifest_path: str,
    region: str | None = None,
    namespace: str | None = None,
    sandbox: Literal["isolated"] | None = None,
    keep_warm: bool = False,
    local_zone: str | None = None,
    allow_local_zones: bool = False,
) -> str:
    """Submit a job via the authenticated API Gateway (SigV4).

    The response's ``region`` names the Region that took the job.

    Args:
        manifest_path: Path to the YAML manifest file, relative to the
            project root (an absolute path must also be inside it).
        region: Region to run the job in; the request goes to that Region's
            API. Without it the request goes to the global API, where Global
            Accelerator picks the nearest healthy Region by network health
            and proximity, not accelerator capacity. Name the Region for work
            that must stay in one, or choose one first with recommend_region.
        namespace: Override the namespace in the manifest.
        sandbox: "isolated" runs every pod in an AWS Nitro Sandbox (EKS 1.36+,
            CPU only; see docs/NITRO_SANDBOXES.md).
        keep_warm: Run the GPU pods on the keep-warm pool, whose empty nodes
            are kept for cdk.json gpu_keep_warm.window so the next keep-warm
            GPU Job reuses the node (see docs/GPU_KEEP_WARM.md).
        local_zone: Run every pod in this AWS Local Zone of the Region, such
            as us-west-2-lax-1a (cdk.json local_zones; see docs/LOCAL_ZONES.md).
        allow_local_zones: Let the pods run in the Region's Local Zones when
            its Availability Zones cannot place them.
    """
    rejected = cli_runner.reject_paths_outside_project_root(manifest_path=manifest_path)
    if rejected is not None:
        return rejected
    args = ["jobs", "submit", manifest_path]
    if region:
        args += ["-r", region]
    if namespace:
        args += ["-n", namespace]
    if sandbox:
        args += ["--sandbox", sandbox]
    if keep_warm:
        args.append("--keep-warm")
    if local_zone:
        args += ["--local-zone", local_zone]
    if allow_local_zones:
        args.append("--allow-local-zones")
    return cli_runner._run_cli(*args)


@mcp.tool(tags={"safe", "jobs"})
@audit_logged
def get_job(job_name: str, region: str, namespace: str = "gco-jobs") -> str:
    """Get details of a specific job, including where its pods were scheduled.

    Reports ``node_name``, ``node_instance_type`` and ``node_capacity_type``
    (spot vs on-demand) for the node the job's pod landed on, plus a ``nodes``
    list covering every node involved. A job authorized to run on a set of
    interchangeable instance types therefore reports the one it actually used,
    not just what the manifest permitted. The fields are unset — never guessed
    — when nothing is scheduled yet or the pods have been garbage-collected.

    ``status`` is the Job's verdict and stays ``running`` while an unplaced
    pod exists, so read the pod state next to it: ``pod_phase`` (the phase all
    pods share; ``null`` when they disagree), ``pod_phases`` (count per
    phase), ``scheduled_pods`` / ``unscheduled_pods``, and ``unscheduled`` —
    one entry per pod with no node, carrying the ``PodScheduled`` condition's
    ``reason`` and ``message`` ("0/6 nodes are available ...", a taint nobody
    tolerates, Karpenter still nominating capacity). A Job whose only pod sits
    in ``unscheduled`` is waiting on capacity, not training, and needs no
    ``get_job_events`` call to learn why. Counts are ``null`` (unknown), not
    ``0``, when the region runs a bridge that predates them.

    ``pod_terminations`` is how each pod that did not simply succeed ended,
    kept on the Job by the health monitor so it outlasts the pods, their
    nodes and their events: ``{"pods": [...], "omitted": n}``, oldest first.
    Each record has the pod ``name``, ``uid``, ``phase``, ``node`` and its
    ``instance_id`` / ``instance_type`` / ``capacity_type`` / ``zone``,
    ``ended_at``, ``deleted_at``, ``disruption_target`` (``reason``,
    ``message``, ``since``), the pod-level ``reason`` / ``message``
    (``Evicted``), and ``containers`` / ``init_containers`` with ``reason``,
    ``exitCode``, ``signal``, ``startedAt``, ``finishedAt``, ``restartCount``
    and ``lastState``. ``null`` when nothing was recorded, or when the region
    runs a health monitor that predates the records.

    ``terminal_condition`` is why Kubernetes ended the Job, which ``status``
    alone does not say: the ``Failed`` or ``Complete`` condition as
    ``type``, ``reason``, ``message`` and ``lastTransitionTime``. A failed
    Job's ``reason`` is ``BackoffLimitExceeded`` (more pods failed than
    ``backoff_limit`` allows), ``PodFailurePolicy`` (a ``FailJob`` rule
    matched; the message names the pod, the container and the exit code) or
    ``DeadlineExceeded``, among others. It stays on the Job after its events
    expire, so it needs no ``get_job_events`` call. ``null`` while the Job
    has not ended. ``backoff_limit`` is the Job's ``spec.backoffLimit``, next
    to ``failed_pods``; ``null`` for a TrainJob.

    Args:
        job_name: Name of the job.
        region: AWS region where the job is running.
        namespace: Kubernetes namespace.
    """
    rejected = cli_runner.reject_traversal_segments(job_name=job_name, namespace=namespace)
    if rejected is not None:
        return rejected
    return cli_runner._run_cli("jobs", "get", job_name, "-r", region, "-n", namespace)


@mcp.tool(tags={"safe", "jobs"})
@audit_logged
def get_job_logs(job_name: str, region: str, namespace: str = "gco-jobs", tail: int = 100) -> str:
    """Get logs from a job.

    Args:
        job_name: Name of the job.
        region: AWS region.
        namespace: Kubernetes namespace.
        tail: Number of log lines to return.
    """
    rejected = cli_runner.reject_traversal_segments(job_name=job_name, namespace=namespace)
    if rejected is not None:
        return rejected
    return cli_runner._run_cli(
        "jobs", "logs", job_name, "-r", region, "-n", namespace, "--tail", str(tail)
    )


if is_enabled(FLAG_DESTRUCTIVE_OPERATIONS):

    @mcp.tool(tags={"destructive", "jobs"})
    @audit_logged
    async def delete_job(job_name: str, region: str, namespace: str = "gco-jobs") -> str:
        """[gated by GCO_ENABLE_DESTRUCTIVE_OPERATIONS] destructive.

        Delete a job. Cannot be undone — the Kubernetes Job and its pods
        are removed and any pod logs not yet shipped to CloudWatch are lost.

        Args:
            job_name: Name of the job to delete.
            region: AWS region.
            namespace: Kubernetes namespace.
        """
        rejected = cli_runner.reject_traversal_segments(job_name=job_name, namespace=namespace)
        if rejected is not None:
            return rejected
        await _ctx_warning(
            f"Deleting job {job_name!r} in {region}/{namespace} — this cannot be undone."
        )
        return await asyncio.to_thread(
            cli_runner._run_cli, "jobs", "delete", job_name, "-r", region, "-n", namespace, "-y"
        )


@mcp.tool(tags={"safe", "jobs"})
@audit_logged
def get_job_events(job_name: str, region: str, namespace: str = "gco-jobs") -> str:
    """Get Kubernetes events for a job, its pods, and the nodes they ran on.

    Returns the job's own events, the events of every pod it has had within
    the cluster's event TTL (including pods an eviction already deleted), and
    the events of each pod's Node and Karpenter NodeClaim, where the cause of
    a node's departure is recorded: ``SpotInterrupted``,
    ``InstanceTerminating``, ``TerminatingOnInterruption``,
    ``InstanceUnhealthy``, or ``DisruptionTerminating`` ("Disrupting Node:
    Underutilized" / "Drifted") for consolidation and drift. Each event names
    its ``involvedObject`` kind and name; ``scope`` lists the pods, deleted
    pods, nodes and NodeClaims covered and any lookup that failed.

    Args:
        job_name: Name of the job.
        region: AWS region.
        namespace: Kubernetes namespace.
    """
    rejected = cli_runner.reject_traversal_segments(job_name=job_name, namespace=namespace)
    if rejected is not None:
        return rejected
    return cli_runner._run_cli("jobs", "events", job_name, "-r", region, "-n", namespace)


@mcp.tool(tags={"safe", "jobs"})
@audit_logged
def get_job_pods(job_name: str, region: str, namespace: str = "gco-jobs") -> str:
    """Get pod details, placement, and container status for a job.

    Each pod carries a ``node`` block with the instance type and spot/on-demand
    capacity type of the node it landed on. A pod in the middle of an eviction
    carries ``metadata.deletionTimestamp`` and, when a disruption is what is
    deleting it, ``status.disruptionTarget`` with the mechanism's reason
    (``EvictionByEvictionAPI`` for a Karpenter / EKS Auto Mode drain) — use
    ``get_job_events`` for the node-level cause.

    Each entry of ``status.containerStatuses`` (and ``initContainerStatuses``)
    has a ``state`` of ``running`` (with ``startedAt``), ``waiting`` (with
    ``reason`` and ``message``), or ``terminated`` (with ``exitCode``,
    ``reason``, ``signal``, ``message``, ``startedAt`` and ``finishedAt``).
    ``finishedAt`` is when the container exited: an event from
    ``get_job_events`` later than it happened after the exit and did not cause
    it. ``lastState`` holds the previous termination, in the ``terminated``
    shape, of a container the kubelet restarted in place, and is null
    otherwise.

    ``pod_terminations`` covers the pods ``pods`` no longer lists: how each
    pod that did not simply succeed ended (``OOMKilled`` with ``exitCode``
    137, an eviction's ``disruption_target``), recorded on the Job by the
    health monitor and in the shape ``get_job`` describes;
    ``pod_terminations_error`` says why it is ``null`` when the Job could
    not be read.

    Args:
        job_name: Name of the owning Kubernetes Job.
        region: AWS region where the job is running.
        namespace: Kubernetes namespace.
    """
    rejected = cli_runner.reject_traversal_segments(job_name=job_name, namespace=namespace)
    if rejected is not None:
        return rejected
    return cli_runner._run_cli("jobs", "pods", job_name, "-r", region, "-n", namespace)


@mcp.tool(tags={"safe", "jobs"})
@audit_logged
def get_pod_logs(
    job_name: str,
    pod_name: str,
    region: str,
    namespace: str = "gco-jobs",
    tail: int = 100,
    container: str | None = None,
) -> str:
    """Get a bounded log tail from one specific pod belonging to a job.

    Args:
        job_name: Name of the owning Kubernetes Job.
        pod_name: Exact pod name returned by ``get_job_pods``.
        region: AWS region where the pod is running.
        namespace: Kubernetes namespace.
        tail: Maximum number of log lines to return.
        container: Container name for a multi-container pod.
    """
    rejected = cli_runner.reject_traversal_segments(
        job_name=job_name, pod_name=pod_name, namespace=namespace
    )
    if rejected is not None:
        return rejected
    args = [
        "jobs",
        "pod-logs",
        job_name,
        pod_name,
        "-r",
        region,
        "-n",
        namespace,
        "--tail",
        str(tail),
    ]
    if container:
        args += ["--container", container]
    return cli_runner._run_cli(*args)


@mcp.tool(tags={"safe", "jobs"})
@audit_logged
def get_job_metrics(job_name: str, region: str, namespace: str = "gco-jobs") -> str:
    """Get CPU and memory usage for all pods in a job.

    Requires metrics-server in the target cluster.

    Args:
        job_name: Name of the Kubernetes Job.
        region: AWS region where the job is running.
        namespace: Kubernetes namespace.
    """
    rejected = cli_runner.reject_traversal_segments(job_name=job_name, namespace=namespace)
    if rejected is not None:
        return rejected
    return cli_runner._run_cli("jobs", "metrics", job_name, "-r", region, "-n", namespace)


@mcp.tool(tags={"low-risk", "jobs"})
@audit_logged
def retry_job(job_name: str, region: str, namespace: str = "gco-jobs") -> str:
    """Retry a failed job by creating a new Job while preserving the original.

    Args:
        job_name: Failed Kubernetes Job to retry.
        region: AWS region where the job ran.
        namespace: Kubernetes namespace.
    """
    rejected = cli_runner.reject_traversal_segments(job_name=job_name, namespace=namespace)
    if rejected is not None:
        return rejected
    return cli_runner._run_cli("jobs", "retry", job_name, "-r", region, "-n", namespace, "--yes")


@mcp.tool(tags={"safe", "jobs"})
@audit_logged
def cluster_health(region: str | None = None) -> str:
    """Get health status of GCO clusters.

    Args:
        region: Specific region, or omit for all regions.
    """
    args = ["jobs", "health"]
    if region:
        args += ["-r", region]
    else:
        args += ["--all-regions"]
    return cli_runner._run_cli(*args)


@mcp.tool(tags={"safe", "jobs"})
@audit_logged
def get_job_validation_policy(region: str) -> str:
    """Get the job validation policy a region actually enforces, as deployed.

    Use this before submitting to check whether a manifest will be admitted,
    rather than paying to provision a region and discovering the conflict at
    submit time. Returns the per-manifest cpu/memory/gpu caps,
    allowed_namespaces, allowed_kinds, trusted_registries, the pod-security
    block_* flags, and the namespace's live ResourceQuota / LimitRange
    ceilings and per-container GPU cap.

    This reads the deployed cluster, not a local cdk.json. The two diverge
    whenever a stack was deployed from a different checkout, and CDK augments
    trusted_registries with the project's own ECR hostnames at synth time, so
    the effective allowlist is strictly larger than the configured one.

    A manifest must clear all three layers: the front-door policy, the
    per-container ceilings (the LimitRange for CPU and memory, the
    gco-jobs-container-gpu-limit admission policy for GPUs), and the
    aggregate ResourceQuota.

    Args:
        region: AWS region (e.g. us-east-1).
    """
    return cli_runner._run_cli("jobs", "policy", "-r", region)


@mcp.tool(tags={"safe", "jobs"})
@audit_logged
def check_job_policy(
    manifest_path: str,
    regions: list[str] | None = None,
    namespace: str | None = None,
    offline: bool = False,
) -> str:
    """Check which regions would admit a manifest, and whether regions agree.

    Answers two questions get_job_validation_policy leaves to the caller.

    Which regions would take this job: the same manifest is evaluated against
    each region's deployed policy using the code the manifest processor runs,
    so a job that is admissible in one region and over-cap in another is
    reported as such instead of being discovered by submitting.

    Whether the regions still agree: there are no per-region policy overrides,
    so any field that differs across regions means a region was deployed from a
    different checkout of cdk.json. That is invisible until a manifest that
    worked yesterday is refused. trusted_registries is compared with ECR
    hostnames stripped, since CDK adds those per deployment.

    Advisory. The cluster is the authoritative gate and this reads a snapshot
    of its policy, so a reject here is a strong signal, not a verdict.

    Args:
        manifest_path: Path to a manifest file or a directory of them,
            relative to the project root (an absolute path must also be
            inside it).
        regions: Regions to check. Omit for every configured region.
        namespace: Namespace to assume for manifests that don't declare one.
        offline: Read cdk.json instead of calling AWS. Needs no credentials,
            but reports the CONFIGURED policy rather than the deployed one, and
            a deployed region trusts ECR registries cdk.json never mentions --
            so an image rejection may be a false positive.
    """
    rejected = cli_runner.reject_paths_outside_project_root(manifest_path=manifest_path)
    if rejected is not None:
        return rejected
    args = ["jobs", "check-policy", manifest_path]
    for region in regions or []:
        args += ["-r", region]
    if namespace:
        args += ["-n", namespace]
    if offline:
        args.append("--offline")
    return cli_runner._run_cli(*args)


@mcp.tool(tags={"safe", "jobs"})
@audit_logged
def queue_status(region: str | None = None) -> str:
    """View SQS queue status (pending, in-flight, DLQ counts).

    Args:
        region: Specific region, or omit for all regions; a region that cannot
            be read is named in ``error`` and fails the call, with the other
            regions' statuses returned under ``output``.
    """
    args = ["jobs", "queue-status"]
    if region:
        args += ["-r", region]
    else:
        args += ["--all-regions"]
    return cli_runner._run_cli(*args)
