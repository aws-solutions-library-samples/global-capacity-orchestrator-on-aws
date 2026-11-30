"""Karpenter NodePool management MCP tools.

``nodepools_list``, ``nodepools_describe`` and ``delete_nodepool`` talk to the
cluster's EKS API endpoint, which GCO deploys private by default. These tools
never provision a bastion (that launches a billable EC2 instance), so they
work from inside the VPC or when the operator has a tunnel open; otherwise
``cluster_tunnel_command`` describes the route and the ``gco nodepools``
commands take ``--via-ssm auto`` themselves. The two generators only read
EKS and EC2 and return a manifest.
"""

import asyncio

from .. import cli_runner
from ..audit import audit_logged
from ..server import mcp


@mcp.tool(tags={"safe", "nodepools"})
@audit_logged
async def nodepools_list(region: str | None = None, cluster: str | None = None) -> str:
    """`gco nodepools list` — list Karpenter NodePools in a cluster.

    Needs the cluster's EKS API endpoint to be reachable (it is private by
    default; see ``cluster_tunnel_command``).

    Args:
        region: AWS region to query.
        cluster: EKS cluster name (defaults to ``gco-<region>``).
    """
    args = ["nodepools", "list"]
    if region:
        args += ["-r", region]
    if cluster:
        args += ["--cluster", cluster]
    return await asyncio.to_thread(cli_runner._run_cli, *args)


@mcp.tool(tags={"safe", "nodepools"})
@audit_logged
async def nodepools_describe(nodepool_name: str, region: str, cluster: str | None = None) -> str:
    """`gco nodepools describe` — describe a single NodePool.

    Args:
        nodepool_name: NodePool name.
        region: AWS region.
        cluster: EKS cluster name (defaults to ``gco-<region>``).
    """
    args = ["nodepools", "describe", nodepool_name, "-r", region]
    if cluster:
        args += ["--cluster", cluster]
    return await asyncio.to_thread(cli_runner._run_cli, *args)


# =============================================================================
# Mutating tools (low-risk)
# =============================================================================


@mcp.tool(tags={"low-risk", "nodepools"})
@audit_logged
async def nodepools_create_odcr(
    name: str,
    region: str,
    capacity_reservation_id: str,
    instance_type: list[str] | None = None,
    max_nodes: int = 100,
    fallback_on_demand: bool = False,
    efa: bool = False,
    cluster: str | None = None,
) -> str:
    """`gco nodepools create-odcr` — generate a NodePool manifest tied to an ODCR.

    Returns an EKS Auto Mode NodeClass that binds an On-Demand Capacity
    Reservation through ``capacityReservationSelectorTerms`` (with the
    cluster's own node role, subnets and security group) plus a NodePool
    that launches reserved capacity through it. Nothing is applied: apply
    the returned YAML with kubectl, and target the pool from a pod with
    ``nodeSelector karpenter.sh/nodepool: <name>``.

    Args:
        name: NodePool name.
        region: AWS region.
        capacity_reservation_id: EC2 Capacity Reservation ID (``cr-...``).
        instance_type: Instance types the NodePool may provision (one per entry).
        max_nodes: Maximum nodes in the pool.
        fallback_on_demand: Fall back to on-demand when the ODCR is exhausted.
        efa: Enable EFA support (adds EFA taint and labels).
        cluster: EKS cluster name (defaults to ``gco-<region>``).
    """
    args = [
        "nodepools",
        "create-odcr",
        "-n",
        name,
        "-r",
        region,
        "-c",
        capacity_reservation_id,
        "--max-nodes",
        str(max_nodes),
    ]
    for it in instance_type or []:
        args += ["-i", it]
    if fallback_on_demand:
        args.append("--fallback-on-demand")
    if efa:
        args.append("--efa")
    if cluster:
        args += ["--cluster", cluster]
    return await asyncio.to_thread(cli_runner._run_cli, *args)


@mcp.tool(tags={"low-risk", "nodepools"})
@audit_logged
async def nodepools_create_capacity_block(
    name: str,
    region: str,
    capacity_reservation_id: str,
    instance_type: list[str] | None = None,
    max_nodes: int = 100,
    fallback_on_demand: bool = False,
    efa: bool = False,
    cluster: str | None = None,
) -> str:
    """`gco nodepools create-capacity-block` — NodePool manifest for a Capacity Block.

    The Capacity Block counterpart to ``nodepools_create_odcr``. Purchasing a
    Capacity Block yields an EC2 Capacity Reservation id (``cr-...``), which the
    returned EKS Auto Mode NodeClass binds through
    ``capacityReservationSelectorTerms``. Because a block is prepaid for a
    fixed term, the NodePool holds the capacity rather than consolidating it
    early. Nothing is applied: apply the returned YAML with kubectl.

    Args:
        name: NodePool name.
        region: AWS region.
        capacity_reservation_id: Capacity Reservation ID (``cr-...``) of the block.
        instance_type: Instance types the NodePool may provision (one per entry).
        max_nodes: Maximum nodes in the pool.
        fallback_on_demand: Fall back to on-demand when the block is exhausted/expired.
        efa: Enable EFA support (adds EFA taint and labels).
        cluster: EKS cluster name (defaults to ``gco-<region>``).
    """
    args = [
        "nodepools",
        "create-capacity-block",
        "-n",
        name,
        "-r",
        region,
        "-c",
        capacity_reservation_id,
        "--max-nodes",
        str(max_nodes),
    ]
    for it in instance_type or []:
        args += ["-i", it]
    if fallback_on_demand:
        args.append("--fallback-on-demand")
    if efa:
        args.append("--efa")
    if cluster:
        args += ["--cluster", cluster]
    return await asyncio.to_thread(cli_runner._run_cli, *args)


# =============================================================================
# Destructive tools — gated by GCO_ENABLE_DESTRUCTIVE_OPERATIONS
# =============================================================================


import contextlib  # noqa: E402

from ..feature_flags import FLAG_DESTRUCTIVE_OPERATIONS, is_enabled  # noqa: E402


async def _ctx_warning(message: str) -> None:
    """Emit ``ctx.warning(...)`` from inside a tool body, no-op when no Context."""
    try:
        from fastmcp.server.dependencies import get_context

        ctx = get_context()
    except Exception:
        return
    with contextlib.suppress(Exception):
        await ctx.warning(message)


if is_enabled(FLAG_DESTRUCTIVE_OPERATIONS):

    @mcp.tool(tags={"destructive", "nodepools"})
    @audit_logged
    async def delete_nodepool(nodepool_name: str, region: str, cluster: str | None = None) -> str:
        """[gated by GCO_ENABLE_DESTRUCTIVE_OPERATIONS] destructive.

        `gco nodepools delete` — delete a Karpenter NodePool.
        Cannot be undone — the NodePool, its paired ``<name>-nodeclass``
        NodeClass, and any nodes currently provisioned through it are removed.

        Args:
            nodepool_name: NodePool name.
            region: AWS region.
            cluster: EKS cluster name (defaults to ``gco-<region>``).
        """
        await _ctx_warning(
            f"Deleting NodePool {nodepool_name!r} in {region} — this cannot be undone."
        )
        args = ["nodepools", "delete", nodepool_name, "-r", region, "-y"]
        if cluster:
            args += ["--cluster", cluster]
        return await asyncio.to_thread(cli_runner._run_cli, *args)
