"""Infrastructure stack management MCP tools."""

from __future__ import annotations

import asyncio
from typing import Any

# FastMCP's Progress / Context dependencies are optional from this
# module's perspective — when ``fastmcp[tasks]`` is reachable they
# inject real instances per call; otherwise the gated long-running
# tools still register but rely on caller-provided fakes (the test path).
from fastmcp.server.dependencies import CurrentContext, Progress

# TaskConfig opts the gated stack-lifecycle tools into the MCP tasks
# extension (SEP-2663, registered in gco_mcp/server.py) with
# ``mode="optional"`` — clients that support the task protocol receive a
# task ID immediately and poll for progress, while clients without
# task-protocol support fall back to inline execution with progress
# streamed through FastMCP's Progress dependency. Required-mode would lock
# out clients that don't speak the task protocol (e.g. the GCO MCP
# orchestrator's ``call_tool`` proxy), and these tools are useful enough
# that the inline fallback is worth keeping.
from fastmcp.utilities.tasks import TaskConfig

from .. import cli_runner
from ..audit import audit_logged
from ..feature_flags import (
    FLAG_CONFIG_MANAGEMENT,
    FLAG_INFRASTRUCTURE_DEPLOY,
    FLAG_INFRASTRUCTURE_DESTROY,
    is_enabled,
)
from ..server import mcp
from ._long_task import _run_long_task

_TASK_CONFIG_OPTIONAL = TaskConfig(mode="optional")


def _expected_stack_count_for_all() -> int | None:
    """Return the number of stacks ``deploy-all`` / ``destroy-all`` will touch.

    Reads ``cdk.json``'s ``context.deployment_regions`` and counts the
    fixed-position stacks (gco-global, gco-api-gateway, gco-monitoring)
    plus one per regional region. Returns ``None`` when the config is
    unreadable or empty so the caller falls back to indeterminate
    progress instead of an inaccurate total.

    The count drives ``progress.set_total(...)`` so MCP clients render
    a real percentage during a multi-stack deploy or destroy.
    """
    try:
        from cli.config import _load_cdk_json
    except Exception:  # best-effort
        return None
    try:
        cdk_regions = _load_cdk_json()
    except Exception:  # best-effort
        return None
    # _load_cdk_json only ever returns a dict (it falls back to ``{}`` when
    # the file is missing or the block is not a mapping), so a shape check
    # here would be dead code; the keys are what need checking.
    if "regional" not in cdk_regions:
        return None
    regional = cdk_regions["regional"]
    if not isinstance(regional, list):
        return None
    # Three fixed stacks (global / api-gateway / monitoring) plus one
    # per regional region. Analytics is opt-in and omitted from the
    # baseline count — when enabled it adds one more stack but
    # under-reporting is preferable to over-reporting (the progress
    # bar rolls over rather than stopping at 95 %).
    return 3 + len(regional)


@mcp.tool(tags={"safe", "stacks"})
@audit_logged
def list_stacks() -> str:
    """List all GCO CDK stacks."""
    return cli_runner._run_cli("stacks", "list")


@mcp.tool(tags={"safe", "stacks"})
@audit_logged
def stack_status(stack_name: str, region: str) -> str:
    """Get detailed status of a CloudFormation stack.

    Args:
        stack_name: Stack name (e.g. gco-us-east-1).
        region: AWS region.
    """
    return cli_runner._run_cli("stacks", "status", stack_name, "-r", region)


@mcp.tool(tags={"low-risk", "stacks"})
@audit_logged
def setup_cluster_access(cluster: str | None = None, region: str | None = None) -> str:
    """Configure kubectl access to a GCO EKS cluster.

    Updates kubeconfig, creates an EKS access entry for your IAM principal,
    and associates the cluster admin policy. Handles assumed roles automatically.

    Returns ``cluster``, ``region``, ``principal_arn``,
    ``api_server_reachable``, ``node_count``, ``kubectl_error`` and
    ``warning``. An API server this host cannot reach is not an error:
    ``api_server_reachable`` is false and ``warning`` says why, because the
    access still applies from inside the cluster's network.

    Args:
        cluster: Cluster name (default: <project_name>-{region}).
        region: AWS region (default: first deployment region from cdk.json).
    """
    args = ["stacks", "access"]
    if cluster:
        args.extend(["-c", cluster])
    if region:
        args.extend(["-r", region])
    return cli_runner._run_cli(*args)


@mcp.tool(tags={"safe", "stacks"})
@audit_logged
def fsx_status() -> str:
    """Check FSx for Lustre configuration status."""
    return cli_runner._run_cli("stacks", "fsx", "status")


# =============================================================================
# Read-only inspection tools (async)
# =============================================================================


@mcp.tool(tags={"safe", "stacks"})
@audit_logged
async def stack_diff(stack_name: str | None = None) -> str:
    """`gco stacks diff` — show CloudFormation diff for a stack.

    Args:
        stack_name: Stack to diff. If omitted, diffs all stacks.
    """
    args = ["stacks", "diff"]
    if stack_name:
        args.append(stack_name)
    return await asyncio.to_thread(cli_runner._run_cli, *args)


@mcp.tool(tags={"safe", "stacks"})
@audit_logged
async def stack_outputs(stack_name: str, region: str) -> str:
    """`gco stacks outputs` — fetch CloudFormation outputs for a stack.

    Args:
        stack_name: Stack name (e.g. gco-us-east-1).
        region: AWS region.
    """
    return await asyncio.to_thread(
        cli_runner._run_cli, "stacks", "outputs", stack_name, "-r", region
    )


@mcp.tool(tags={"safe", "stacks"})
@audit_logged
async def stack_synth(stack_name: str | None = None, quiet: bool = True) -> str:
    """`gco stacks synth` — synthesize CloudFormation templates from CDK.

    Args:
        stack_name: Stack to synthesize. If omitted, synthesizes all stacks.
        quiet: When True, pass ``--quiet`` to suppress verbose CDK output;
            when False, pass ``--no-quiet`` to return it, such as the named
            stack's template.
    """
    args = ["stacks", "synth"]
    if stack_name:
        args.append(stack_name)
    args.append("--quiet" if quiet else "--no-quiet")
    return await asyncio.to_thread(cli_runner._run_cli, *args)


@mcp.tool(tags={"safe", "stacks"})
@audit_logged
async def addons_status(region: str | None = None, all_regions: bool = False) -> str:
    """`gco stacks addons status` — show per-chart Helm add-on status from SSM.

    Returns the ``{region, name, status, message}`` rows. When a Region
    cannot be read or any add-on is not healthy, the result is an error
    envelope (``error``, ``exit_code``) with the rows under ``output``.

    Args:
        region: Region to inspect. Omit for the first deployment region.
        all_regions: Inspect every configured deployment region.
    """
    args = ["stacks", "addons", "status"]
    if all_regions:
        args.append("--all-regions")
    elif region:
        args += ["-r", region]
    return await asyncio.to_thread(cli_runner._run_cli, *args)


@mcp.tool(tags={"safe", "stacks"})
@audit_logged
async def valkey_status() -> str:
    """`gco stacks valkey status` — show Valkey cache stack status."""
    return await asyncio.to_thread(cli_runner._run_cli, "stacks", "valkey", "status")


@mcp.tool(tags={"safe", "stacks"})
@audit_logged
async def aurora_status() -> str:
    """`gco stacks aurora status` — show Aurora database stack status."""
    return await asyncio.to_thread(cli_runner._run_cli, "stacks", "aurora", "status")


@mcp.tool(tags={"safe", "stacks"})
@audit_logged
async def eks_capabilities_status(region: str | None = None, all_regions: bool = False) -> str:
    """`gco stacks capabilities status` — configured vs. live EKS Capabilities.

    Reports, per AWS-managed capability type (ACK, kro), whether cdk.json
    ``eks_capabilities`` enables it for the region, whether it is attached to
    the cluster, its status/version, and any drift between configuration and
    the cluster. When a Region drifts or cannot be described, the result is
    an error envelope with the status document(s) under ``output``.

    Args:
        region: Region to inspect. Omit for the first deployment region.
        all_regions: Inspect every configured deployment region.
    """
    args = ["stacks", "capabilities", "status"]
    if all_regions:
        args.append("--all-regions")
    elif region:
        args += ["-r", region]
    return await asyncio.to_thread(cli_runner._run_cli, *args)


@mcp.tool(tags={"safe", "stacks"})
@audit_logged
async def hyperpod_status(region: str | None = None, all_regions: bool = False) -> str:
    """`gco stacks hyperpod status` — configured and deployed SageMaker HyperPod state.

    Reads the validated cdk.json ``hyperpod`` block (cluster name, node
    recovery, zone, instance groups, Kueue quotas, removal policy) and, when
    the regional stack is deployed with HyperPod on, the cluster SageMaker
    describes under the stack's published name: its status and every
    instance group's current and target counts. See docs/HYPERPOD.md. When
    the cluster is not healthy, the result is an error envelope with the
    status document(s) under ``output``.

    Args:
        region: Region to inspect. Omit for the first deployment region.
        all_regions: Inspect every configured deployment region.
    """
    args = ["stacks", "hyperpod", "status"]
    if all_regions:
        args.append("--all-regions")
    elif region:
        args += ["-r", region]
    return await asyncio.to_thread(cli_runner._run_cli, *args)


@mcp.tool(tags={"safe", "stacks"})
@audit_logged
async def hyperpod_preflight(region: str | None = None, all_regions: bool = False) -> str:
    """`gco stacks hyperpod preflight` — check the account before a deploy with HyperPod on.

    Read-only AWS checks per region: HyperPod publishes a health-monitoring
    agent image there, the account's "<instance type> for cluster usage"
    Service Quotas cover every instance group, each group's instance type is
    one botocore's SageMaker model offers HyperPod (a warning otherwise; the
    check names the accelerator label and health-monitoring agent its nodes
    get), each training plan exists and fits its group, the configured zone
    exists, the EKS cluster (once deployed) is ACTIVE with access entries,
    and the cluster name is free or already this project's. An AWS error
    while checking is a warning; only a fact that would break the deploy
    fails. ``deploy_stack`` and ``deploy_all`` run the same checks unless
    told to skip them. When a check fails, the result is an error envelope
    with the summary under ``output``.

    Args:
        region: Region to check. Omit for the first deployment region.
        all_regions: Check every configured deployment region.
    """
    args = ["stacks", "hyperpod", "preflight"]
    if all_regions:
        args.append("--all-regions")
    elif region:
        args += ["-r", region]
    return await asyncio.to_thread(cli_runner._run_cli, *args)


# =============================================================================
# Mutating cdk.json toggles (low-risk)
# =============================================================================


@mcp.tool(tags={"low-risk", "stacks"})
@audit_logged
async def enable_fsx() -> str:
    """`gco stacks fsx enable` — flip FSx Lustre on in cdk.json.

    Note: this only edits the cdk.json toggle. The change does not take effect
    until ``gco stacks deploy-all`` runs to provision the FSx file system.
    """
    return await asyncio.to_thread(cli_runner._run_cli, "stacks", "fsx", "enable", "-y")


@mcp.tool(tags={"low-risk", "stacks"})
@audit_logged
async def disable_fsx() -> str:
    """`gco stacks fsx disable` — flip FSx Lustre off in cdk.json.

    Note: this only edits the cdk.json toggle. The change does not take effect
    until ``gco stacks deploy-all`` runs to remove the FSx file system.
    """
    return await asyncio.to_thread(cli_runner._run_cli, "stacks", "fsx", "disable", "-y")


@mcp.tool(tags={"low-risk", "stacks"})
@audit_logged
async def enable_valkey() -> str:
    """`gco stacks valkey enable` — flip Valkey Serverless on in cdk.json.

    Note: this only edits the cdk.json toggle. The change does not take effect
    until ``gco stacks deploy-all`` runs to provision the Valkey cache.
    """
    return await asyncio.to_thread(cli_runner._run_cli, "stacks", "valkey", "enable", "-y")


@mcp.tool(tags={"low-risk", "stacks"})
@audit_logged
async def disable_valkey() -> str:
    """`gco stacks valkey disable` — flip Valkey Serverless off in cdk.json.

    Note: this only edits the cdk.json toggle. The change does not take effect
    until ``gco stacks deploy-all`` runs to remove the Valkey cache.
    """
    return await asyncio.to_thread(cli_runner._run_cli, "stacks", "valkey", "disable", "-y")


@mcp.tool(tags={"low-risk", "stacks"})
@audit_logged
async def enable_aurora() -> str:
    """`gco stacks aurora enable` — flip Aurora pgvector on in cdk.json.

    Note: this only edits the cdk.json toggle. The change does not take effect
    until ``gco stacks deploy-all`` runs to provision the Aurora cluster.
    """
    return await asyncio.to_thread(cli_runner._run_cli, "stacks", "aurora", "enable", "-y")


@mcp.tool(tags={"low-risk", "stacks"})
@audit_logged
async def disable_aurora() -> str:
    """`gco stacks aurora disable` — flip Aurora pgvector off in cdk.json.

    Note: this only edits the cdk.json toggle. The change does not take effect
    until ``gco stacks deploy-all`` runs to remove the Aurora cluster.
    """
    return await asyncio.to_thread(cli_runner._run_cli, "stacks", "aurora", "disable", "-y")


# =============================================================================
# Long-running stack lifecycle tools — gated by GCO_ENABLE_INFRASTRUCTURE_DEPLOY
# =============================================================================
#
# deploy_stack / deploy_all / bootstrap_cdk drive CDK lifecycle operations
# that exceed the short-running ``cli_runner._run_cli`` 120-second timeout.
# They run via ``_run_long_task`` so progress streams back through the
# FastMCP Progress dependency and clients can poll task status through
# the standard MCP task protocol.

if is_enabled(FLAG_INFRASTRUCTURE_DEPLOY):

    @mcp.tool(tags={"infrastructure", "stacks"})
    @audit_logged
    async def addons_install(region: str | None = None, all_regions: bool = False) -> str:
        """[gated by GCO_ENABLE_INFRASTRUCTURE_DEPLOY] infrastructure mutation.

        `gco stacks addons install` — start an idempotent Helm add-on
        re-convergence from the deployment input persisted in SSM. The command
        starts each region's installer state machine and returns immediately;
        inspect progress with ``addons_status``.

        Args:
            region: Region to re-converge. Omit for the first deployment region.
            all_regions: Re-converge every configured deployment region.
        """
        args = ["stacks", "addons", "install"]
        if all_regions:
            args.append("--all-regions")
        elif region:
            args += ["-r", region]
        return await asyncio.to_thread(cli_runner._run_cli, *args)

    @mcp.tool(tags={"infrastructure", "stacks"}, task=_TASK_CONFIG_OPTIONAL)
    @audit_logged
    async def deploy_stack(
        stack_name: str,
        yes: bool = True,
        outputs_file: str | None = None,
        tags: list[str] | None = None,
        skip_pcs_preflight: bool = False,
        skip_hyperpod_preflight: bool = False,
        *,
        ctx: Any = CurrentContext(),
        progress: Any = Progress(),
    ) -> str:
        """[gated by GCO_ENABLE_INFRASTRUCTURE_DEPLOY] long-running.

        `gco stacks deploy` — deploy a single CDK stack to AWS.

        Typical wall-clock: 15-30 minutes per regional stack. Clients that
        speak FastMCP's task protocol can receive a task ID immediately
        and poll `tasks://gco/{task_id}` for progress; clients that don't
        run the tool inline with progress streamed through the FastMCP
        Progress dependency. Cancellation sends SIGTERM to the running
        CDK process and partial CloudFormation state may remain — inspect
        via stack_status or the AWS console.

        A regional stack whose Region has AWS PCS or SageMaker HyperPod on
        is preflighted first (the same checks as ``hyperpod_preflight`` /
        `gco stacks pcs preflight`); a failed check stops the deploy before
        CloudFormation starts, with the findings in the output.

        Args:
            stack_name: Stack to deploy (e.g. ``gco-us-east-1``).
            yes: Skip approval prompts (passes ``-y``). Defaults to True.
            outputs_file: Optional path to write stack outputs JSON, relative
                to the project root (an absolute path must also be inside it).
            tags: Optional list of ``key=value`` tag strings applied to the stack.
            skip_pcs_preflight: Deploy without the AWS PCS preflight.
            skip_hyperpod_preflight: Deploy without the SageMaker HyperPod preflight.
        """
        rejected = cli_runner.reject_paths_outside_project_root(outputs_file=outputs_file)
        if rejected is not None:
            return rejected
        argv = [
            "gco",
            "stacks",
            "deploy",
            stack_name,
        ]
        if yes:
            argv.append("-y")
        if outputs_file:
            argv += ["--outputs-file", outputs_file]
        for tag in tags or []:
            argv += ["--tag", tag]
        if skip_pcs_preflight:
            argv.append("--skip-pcs-preflight")
        if skip_hyperpod_preflight:
            argv.append("--skip-hyperpod-preflight")
        return await _run_long_task(
            argv,
            ctx=ctx,
            progress=progress,
            is_stack_op=True,
            total_units=1,
        )

    @mcp.tool(tags={"infrastructure", "stacks"}, task=_TASK_CONFIG_OPTIONAL)
    @audit_logged
    async def deploy_all(
        yes: bool = True,
        outputs_file: str | None = None,
        tags: list[str] | None = None,
        parallel: bool = False,
        max_workers: int | None = None,
        skip_pcs_preflight: bool = False,
        skip_hyperpod_preflight: bool = False,
        *,
        ctx: Any = CurrentContext(),
        progress: Any = Progress(),
    ) -> str:
        """[gated by GCO_ENABLE_INFRASTRUCTURE_DEPLOY] long-running.

        `gco stacks deploy-all` — deploy every CDK stack in dependency order.

        Typical wall-clock: 30-60 minutes for a fresh multi-region deploy.
        Clients that speak FastMCP's task protocol can receive a task ID
        immediately and poll `tasks://gco/{task_id}` for progress; clients
        that don't run the tool inline with progress streamed through the
        FastMCP Progress dependency. Cancellation sends SIGTERM to the
        running CDK process and partial CloudFormation state may remain —
        inspect via stack_status or the AWS console.

        Regions with AWS PCS or SageMaker HyperPod on are preflighted first
        (the same checks as ``hyperpod_preflight`` / `gco stacks pcs
        preflight`); a failed check stops the deploy before CloudFormation
        starts, with the findings in the output.

        Args:
            yes: Skip approval prompts (passes ``-y``). Defaults to True.
            outputs_file: Optional path to write stack outputs JSON, relative
                to the project root (an absolute path must also be inside it).
            tags: Optional list of ``key=value`` tag strings applied to every stack.
            parallel: Deploy regional stacks concurrently when True.
            max_workers: Cap on parallel deployments when ``parallel=True``.
            skip_pcs_preflight: Deploy without the AWS PCS preflight.
            skip_hyperpod_preflight: Deploy without the SageMaker HyperPod preflight.
        """
        rejected = cli_runner.reject_paths_outside_project_root(outputs_file=outputs_file)
        if rejected is not None:
            return rejected
        argv = [
            "gco",
            "stacks",
            "deploy-all",
        ]
        if yes:
            argv.append("-y")
        if outputs_file:
            argv += ["--outputs-file", outputs_file]
        for tag in tags or []:
            argv += ["--tag", tag]
        if parallel:
            argv.append("--parallel")
        if max_workers is not None:
            argv += ["--max-workers", str(max_workers)]
        if skip_pcs_preflight:
            argv.append("--skip-pcs-preflight")
        if skip_hyperpod_preflight:
            argv.append("--skip-hyperpod-preflight")
        return await _run_long_task(
            argv,
            ctx=ctx,
            progress=progress,
            is_stack_op=True,
            total_units=_expected_stack_count_for_all(),
        )

    @mcp.tool(tags={"infrastructure", "stacks"}, task=_TASK_CONFIG_OPTIONAL)
    @audit_logged
    async def bootstrap_cdk(
        region: str,
        account: str | None = None,
        *,
        ctx: Any = CurrentContext(),
        progress: Any = Progress(),
    ) -> str:
        """[gated by GCO_ENABLE_INFRASTRUCTURE_DEPLOY] long-running.

        `gco stacks bootstrap` — bootstrap CDK in an AWS account/region.

        Typical wall-clock: 2-5 minutes. Required before any stack can be
        deployed to a new account/region. Clients that speak FastMCP's
        task protocol can receive a task ID immediately and poll
        `tasks://gco/{task_id}` for progress; clients that don't run the
        tool inline with progress streamed through the FastMCP Progress
        dependency. Cancellation sends SIGTERM to the running CDK process
        and partial CloudFormation state may remain — inspect via
        stack_status or the AWS console.

        Args:
            region: Target AWS region.
            account: Optional AWS account ID. Defaults to the caller's account.
        """
        argv = ["gco", "stacks", "bootstrap", "--region", region]
        if account:
            argv += ["--account", account]
        return await _run_long_task(
            argv,
            ctx=ctx,
            progress=progress,
            is_stack_op=True,
            total_units=1,
        )


# =============================================================================
# Long-running stack lifecycle tools — gated by GCO_ENABLE_INFRASTRUCTURE_DESTROY
# =============================================================================

if is_enabled(FLAG_INFRASTRUCTURE_DESTROY):

    @mcp.tool(tags={"infrastructure", "stacks"}, task=_TASK_CONFIG_OPTIONAL)
    @audit_logged
    async def destroy_stack(
        stack_name: str,
        yes: bool = True,
        retain_volumes: bool = False,
        *,
        ctx: Any = CurrentContext(),
        progress: Any = Progress(),
    ) -> str:
        """[gated by GCO_ENABLE_INFRASTRUCTURE_DESTROY] long-running.

        `gco stacks destroy` — destroy a single CDK stack.

        Typical wall-clock: 5-20 minutes per stack. Clients that speak
        FastMCP's task protocol can receive a task ID immediately and
        poll `tasks://gco/{task_id}` for progress; clients that don't
        run the tool inline with progress streamed through the FastMCP
        Progress dependency. Cancellation sends SIGTERM to the running
        CDK process and partial CloudFormation state may remain —
        inspect via stack_status or the AWS console before retrying.

        Args:
            stack_name: Stack to destroy (e.g. ``gco-us-east-1``).
            yes: Skip the confirmation prompt (passes ``-y``). Defaults to True.
                The MCP server gives ``gco`` no stdin, so with ``yes=False``
                the prompt reads end-of-file and the CLI aborts before
                destroying anything.
            retain_volumes: Report the cluster's orphaned EBS volumes instead
                of deleting them (passes ``--retain-volumes``). Defaults to
                False, matching the CLI: deleting an EKS cluster does not
                delete the volumes its CSI driver provisioned, so they bill
                indefinitely with nothing able to reattach them.
        """
        argv = ["gco", "stacks", "destroy", stack_name]
        if yes:
            argv.append("-y")
        if retain_volumes:
            argv.append("--retain-volumes")
        return await _run_long_task(
            argv,
            ctx=ctx,
            progress=progress,
            is_stack_op=True,
            total_units=1,
        )

    @mcp.tool(tags={"infrastructure", "stacks"}, task=_TASK_CONFIG_OPTIONAL)
    @audit_logged
    async def destroy_all(
        yes: bool = True,
        parallel: bool = False,
        max_workers: int | None = None,
        retain_volumes: bool = False,
        keep_control_plane: bool = False,
        *,
        ctx: Any = CurrentContext(),
        progress: Any = Progress(),
    ) -> str:
        """[gated by GCO_ENABLE_INFRASTRUCTURE_DESTROY] long-running.

        `gco stacks destroy-all` — destroy every CDK stack in reverse dependency order,
        or with keep_control_plane=True only the workload tier (scale to zero Regions).

        Typical wall-clock: 20-40 minutes for a multi-region teardown.
        Clients that speak FastMCP's task protocol can receive a task
        ID immediately and poll `tasks://gco/{task_id}` for progress;
        clients that don't run the tool inline with progress streamed
        through the FastMCP Progress dependency. Cancellation sends
        SIGTERM to the running CDK process and partial CloudFormation
        state may remain — inspect via stack_status or the AWS console
        before retrying.

        Args:
            yes: Skip the confirmation prompt (passes ``-y``). Defaults to True.
                The MCP server gives ``gco`` no stdin, so with ``yes=False``
                the prompt reads end-of-file and the CLI aborts before
                destroying anything.
            parallel: Destroy regional stacks concurrently when True.
            max_workers: Cap on parallel destructions when ``parallel=True``.
            retain_volumes: Report each cluster's orphaned EBS volumes instead
                of deleting them (passes ``--retain-volumes``). Defaults to
                False, matching the CLI.
            keep_control_plane: Destroy only the regional API bridges and
                regional stacks and leave the global, API Gateway and
                monitoring stacks standing (passes ``--keep-control-plane``).
                Regional data (EFS/FSx, Valkey, Aurora, in-cluster volumes) is
                still deleted. Defaults to False, matching the CLI.
        """
        argv = ["gco", "stacks", "destroy-all"]
        if yes:
            argv.append("-y")
        if parallel:
            argv.append("--parallel")
        if max_workers is not None:
            argv += ["--max-workers", str(max_workers)]
        if retain_volumes:
            argv.append("--retain-volumes")
        if keep_control_plane:
            argv.append("--keep-control-plane")
        return await _run_long_task(
            argv,
            ctx=ctx,
            progress=progress,
            is_stack_op=True,
            total_units=_expected_stack_count_for_all(),
        )


# =============================================================================
# Managed deployment configuration — disabled by default.
# Set GCO_ENABLE_CONFIG_MANAGEMENT=true to enable.
# =============================================================================
# These tools edit cdk.json on the MCP host through the managed-config
# engine (cli/managed_config.py): validated against the same rules CDK
# synth enforces, atomic, idempotent, and audited. They never deploy —
# an explicit deploy_stack / deploy_all call (separately gated by
# GCO_ENABLE_INFRASTRUCTURE_DEPLOY) is still required for a topology
# change to reach AWS. Installed (uvx/pip) servers resolve a read-only
# packaged cdk.json; the engine refuses those with guidance rather than
# half-working, so these tools are useful from a GCO checkout.

if is_enabled(FLAG_CONFIG_MANAGEMENT):

    @mcp.tool(tags={"safe", "stacks"})
    @audit_logged
    def list_deployment_regions() -> str:
        """[gated by GCO_ENABLE_CONFIG_MANAGEMENT]

        Show the deployment-region topology configured in cdk.json.

        Reports the global/api_gateway/monitoring Regions, the workload
        (regional) Region list, the resolved AWS partition, and the cdk.json
        path backing the answer. Works on a broken configuration too — the
        partition_error field explains what CDK synth would reject.
        """
        return cli_runner._run_cli("stacks", "regions", "list")

    @mcp.tool(tags={"low-risk", "stacks"})
    @audit_logged
    def add_deployment_region(region: str) -> str:
        """[gated by GCO_ENABLE_CONFIG_MANAGEMENT]

        Add a workload Region to cdk.json deployment_regions.regional.

        Config-only and idempotent: the Region must be SDK-known and share
        the AWS partition of the already-configured Regions; re-adding a
        present Region is a reported no-op. No stack is deployed — follow
        up with deploy_all to apply the topology (a deploy_stack of
        only the new regional stack skips its API bridge and the monitoring
        update). Existing inference endpoints keep their Region lists; add
        the new Region to one with add_inference_region.

        Args:
            region: AWS Region name to add (e.g. us-west-2).
        """
        return cli_runner._run_cli("stacks", "regions", "add", region, "-y")

    @mcp.tool(tags={"low-risk", "stacks"})
    @audit_logged
    def remove_deployment_region(region: str) -> str:
        """[gated by GCO_ENABLE_CONFIG_MANAGEMENT]

        Remove a workload Region from cdk.json deployment_regions.regional.

        Config-only and idempotent: the resulting list must stay valid
        (SDK-known, unique Regions in one AWS partition). Removing the last
        Region is allowed and leaves a control-plane-only topology (global,
        API Gateway, and monitoring stacks with no workload cluster);
        removing an absent Region is a reported no-op.
        A deployed stack for the removed Region is NOT destroyed, and once
        the Region leaves cdk.json it is outside the CDK app, where
        destroy_stack cannot reach it. Retire a deployed Region first with the
        procedure in docs/CUSTOMIZATION.md (Removing a Region).

        Args:
            region: AWS Region name to remove (e.g. us-west-2).
        """
        return cli_runner._run_cli("stacks", "regions", "remove", region, "-y")

    @mcp.tool(tags={"low-risk", "stacks"})
    @audit_logged
    def set_deployment_region(role: str, region: str) -> str:
        """[gated by GCO_ENABLE_CONFIG_MANAGEMENT]

        Set a control-plane Region scalar in cdk.json deployment_regions.

        Config-only and idempotent: the Region must be SDK-known and keep
        the whole topology (all three scalars plus the workload list) in one
        AWS partition. Already-deployed stacks are not moved or destroyed —
        the next deploy creates the stack in the new Region.

        Args:
            role: Which scalar to set: "global", "api_gateway", or "monitoring".
            region: AWS Region name (e.g. us-east-2).
        """
        return cli_runner._run_cli("stacks", "regions", "set", role, region, "-y")

    @mcp.tool(tags={"low-risk", "stacks"})
    @audit_logged
    def set_eks_endpoint_access(mode: str, cidrs: list[str] | None = None) -> str:
        """[gated by GCO_ENABLE_CONFIG_MANAGEMENT]

        Set cdk.json eks_cluster.endpoint_access (the EKS API endpoint mode).

        Config-only and synth-time: no stack is deployed, and `gco stacks
        status` reports the configured-vs-live endpoint as drift until a
        deploy converges it. PUBLIC_AND_PRIVATE requires an explicit CIDR
        allowlist — the CLI refuses to widen control-plane access without
        one, and an internet-open endpoint must be spelled out as 0.0.0.0/0.
        PRIVATE needs no CIDRs (use cluster_tunnel_command / `gco cluster
        tunnel` for laptop access, plus an access entry via `gco stacks
        access`).

        Args:
            mode: "PRIVATE" or "PUBLIC_AND_PRIVATE".
            cidrs: CIDR allowlist entries for the public endpoint
                (e.g. ["203.0.113.7/32"]). Required for PUBLIC_AND_PRIVATE.
        """
        args = ["stacks", "eks", "endpoint", "set", mode]
        for cidr in cidrs or []:
            args.extend(["--cidr", cidr])
        args.append("-y")
        return cli_runner._run_cli(*args)

    @mcp.tool(tags={"low-risk", "stacks"})
    @audit_logged
    def set_mission_default_model(model_id: str) -> str:
        """[gated by GCO_ENABLE_CONFIG_MANAGEMENT]

        Set cdk.json bedrock.mission_default_model_id (Mission sampling).

        Config-only and idempotent. The capacity advisor and gco autopilot
        have their own keys (set_capacity_advisor_default_model and
        set_claude_code_default_model). Model and inference-profile IDs are
        free-form (custom profiles, marketplace models); validation mirrors
        the runtime reader (non-empty, no surrounding whitespace). Sibling
        settings (bedrock.generation_reasoning, the other model keys) are preserved;
        explicit --bedrock-model-id / env overrides still take precedence
        at run time.

        Args:
            model_id: Bedrock model or inference-profile ID
                (e.g. us.amazon.nova-2-lite-v1:0).
        """
        return cli_runner._run_cli("stacks", "bedrock", "set-mission-model", model_id, "-y")

    @mcp.tool(tags={"low-risk", "stacks"})
    @audit_logged
    def set_capacity_advisor_default_model(model_id: str) -> str:
        """[gated by GCO_ENABLE_CONFIG_MANAGEMENT]

        Set cdk.json bedrock.capacity_advisor_default_model_id.

        The default model for gco capacity ai-recommend and gco capacity
        predict. Config-only and idempotent; Mission sampling and gco
        autopilot have their own keys (set_mission_default_model and
        set_claude_code_default_model). Validation mirrors the runtime
        reader (non-empty, no surrounding whitespace). Sibling settings
        (bedrock.generation_reasoning, the other model keys) are preserved; explicit
        --model overrides still take precedence at run time.

        Args:
            model_id: Bedrock model or inference-profile ID
                (e.g. us.amazon.nova-2-lite-v1:0).
        """
        return cli_runner._run_cli(
            "stacks", "bedrock", "set-capacity-advisor-model", model_id, "-y"
        )

    @mcp.tool(tags={"low-risk", "stacks"})
    @audit_logged
    def set_claude_code_default_model(model_id: str) -> str:
        """[gated by GCO_ENABLE_CONFIG_MANAGEMENT]

        Set cdk.json bedrock.claude_code_default_model_id (autopilot model).

        The session model gco autopilot hands to Claude Code, independent of
        the mission_default_model_id and capacity_advisor_default_model_id
        knobs consumed by Mission sampling and the capacity advisor.
        Config-only and idempotent; validation mirrors the runtime reader
        (non-empty, no surrounding whitespace). Sibling settings are
        preserved; explicit --model / GCO_AUTOPILOT_MODEL overrides still
        take precedence at launch time.

        Args:
            model_id: Bedrock model or inference-profile ID
                (e.g. us.anthropic.claude-sonnet-4-6).
        """
        return cli_runner._run_cli("stacks", "bedrock", "set-claude-code-model", model_id, "-y")

    @mcp.tool(tags={"low-risk", "stacks"})
    @audit_logged
    def set_codex_default_model(model_id: str) -> str:
        """[gated by GCO_ENABLE_CONFIG_MANAGEMENT]

        Set cdk.json bedrock.codex_default_model_id.

        Config-only and idempotent. The reviewed
        bedrock.codex.reasoning_effort sibling is preserved; review the pair
        together when changing model families. Explicit --model,
        GCO_AUTOPILOT_CODEX_MODEL, and GCO_AUTOPILOT_MODEL overrides still
        take precedence at launch.

        Args:
            model_id: Bedrock model or inference-profile ID
                (e.g. global.openai.<model-id>).
        """
        return cli_runner._run_cli("stacks", "bedrock", "set-codex-model", model_id, "-y")

    @mcp.tool(tags={"low-risk", "stacks"})
    @audit_logged
    def set_codex_reasoning_effort(reasoning_effort: str) -> str:
        """[gated by GCO_ENABLE_CONFIG_MANAGEMENT]

        Set cdk.json bedrock.codex.reasoning_effort.

        Allowed values are minimal, low, medium, high, and xhigh. The setting
        applies only to the canonical Codex model; explicit model overrides
        intentionally omit canonical reasoning.

        Args:
            reasoning_effort: Reviewed canonical Codex reasoning effort.
        """
        return cli_runner._run_cli(
            "stacks",
            "bedrock",
            "set-codex-reasoning-effort",
            reasoning_effort,
            "-y",
        )

    @mcp.tool(tags={"low-risk", "stacks"})
    @audit_logged
    def set_opencode_default_model(model_id: str) -> str:
        """[gated by GCO_ENABLE_CONFIG_MANAGEMENT]

        Set cdk.json bedrock.opencode_default_model_id.

        Config-only and idempotent. OpenCode has no engine-owned reasoning
        sibling, so this single key is the whole default. Explicit --model,
        GCO_AUTOPILOT_OPENCODE_MODEL, and GCO_AUTOPILOT_MODEL overrides still
        take precedence at launch.

        Args:
            model_id: Bedrock model or inference-profile ID
                (e.g. global.moonshotai.<model-id>).
        """
        return cli_runner._run_cli("stacks", "bedrock", "set-opencode-model", model_id, "-y")
