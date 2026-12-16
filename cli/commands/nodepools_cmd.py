"""NodePool commands."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import click

from ..config import GCOConfig
from ..ephemeral_bastion import DEFAULT_TTL_MINUTES
from ..errors import GCOError
from ..output import confirm, get_output_formatter

pass_config = click.make_pass_decorator(GCOConfig, ensure=True)


@click.group()
@pass_config
def nodepools(config: Any) -> None:
    """Manage Karpenter NodePools with ODCR/Capacity Reservation support."""


_CLUSTER_HELP = (
    "EKS cluster whose node role, subnets and security group the NodeClass uses "
    "(defaults to <project_name>-<region>)"
)
_OUTPUT_FILE_HELP = "Write the manifest to this file instead of printing it"


def _write_or_print_manifest(
    config: Any, formatter: Any, manifest: str, output_file: str | None
) -> None:
    """Print the generated manifest, or write it to ``output_file``, with the apply hint.

    A printed manifest is all of stdout, so ``> pool.yaml`` saves valid YAML;
    the apply hint goes to stderr (in table mode, as before).
    """
    if output_file:
        with open(output_file, "w", encoding="utf-8") as f:
            f.write(manifest)
        formatter.print_success(f"NodePool manifest written to {output_file}")
        formatter.print_info(f"Apply with: kubectl apply -f {output_file}")
    else:
        print(manifest)
        if config.output_format == "table":
            click.echo("\nℹ To apply this manifest, save it to a file and run:", err=True)
            click.echo("ℹ   kubectl apply -f <filename>.yaml", err=True)


def _instance_types(requested: Any, capacity_reservation_id: str, region: str) -> list[str] | None:
    """The ``--instance-type`` values, or the reservation's own type when none is given."""
    if requested:
        return list(requested)
    from ..nodepools import reservation_instance_type

    reserved = reservation_instance_type(capacity_reservation_id, region)
    return [reserved] if reserved else None


@nodepools.command("create-odcr")
@click.option("--name", "-n", required=True, help="NodePool name")
@click.option("--region", "-r", required=True, help="AWS region")
@click.option(
    "--capacity-reservation-id",
    "-c",
    required=True,
    help="EC2 Capacity Reservation ID (cr-xxx)",
)
@click.option(
    "--instance-type",
    "-i",
    multiple=True,
    help=(
        "Instance types (can specify multiple; without one, the reservation's own type, "
        "read from EC2, or any amd64 type when that read fails)"
    ),
)
@click.option("--max-nodes", default=100, help="Maximum nodes in pool")
@click.option("--fallback-on-demand", is_flag=True, help="Fall back to on-demand if ODCR exhausted")
@click.option(
    "--efa",
    is_flag=True,
    help="Enable EFA support (adds EFA taint and labels for p4d/p5 instances)",
)
@click.option("--cluster", help=_CLUSTER_HELP)
@click.option("--output-file", "-o", help=_OUTPUT_FILE_HELP)
@pass_config
def create_odcr_nodepool(
    config: Any,
    name: Any,
    region: Any,
    capacity_reservation_id: Any,
    instance_type: Any,
    max_nodes: Any,
    fallback_on_demand: Any,
    efa: Any,
    cluster: Any,
    output_file: Any,
) -> None:
    """Generate a NodePool backed by an On-Demand Capacity Reservation (ODCR).

    Prints (or writes) an EKS Auto Mode NodeClass that binds the reservation
    through capacityReservationSelectorTerms, using the cluster's own node
    role, subnets and security group, plus a NodePool that launches reserved
    capacity through it. Apply it with kubectl; pods select the pool with
    nodeSelector karpenter.sh/nodepool: <name>. A reservation in a Local Zone
    launches into the zone's subnet (cdk.json local_zones) and its nodes carry
    the zone's gco.aws/local-zone taint, so pods also need --local-zone.

    Once any NodeClass selects capacity reservations, EKS Auto Mode stops
    launching into open ODCRs on its own for every NodeClass in the cluster.

    \b
    Examples:
        gco nodepools create-odcr -n gpu-reserved -r us-east-1 \\
            -c cr-0123456789abcdef0 -i p4d.24xlarge

    \b
        gco nodepools create-odcr -n ml-training -r us-west-2 \\
            -c cr-0123456789abcdef0 -i p5.48xlarge --fallback-on-demand

    \b
        gco nodepools create-odcr -n efa-training -r us-east-1 \\
            -c cr-0123456789abcdef0 -i p4d.24xlarge --efa

    See: https://docs.aws.amazon.com/eks/latest/userguide/auto-odcr.html
    """
    from ..nodepools import (
        generate_odcr_nodepool_manifest,
        reservation_local_zone,
        resolve_auto_mode_node_class_inputs,
    )

    formatter = get_output_formatter(config)

    try:
        node_class = resolve_auto_mode_node_class_inputs(
            cluster or f"{config.project_name}-{region}", region
        )
        manifest = generate_odcr_nodepool_manifest(
            name=name,
            region=region,
            capacity_reservation_id=capacity_reservation_id,
            node_class=node_class,
            instance_types=_instance_types(instance_type, capacity_reservation_id, region),
            max_nodes=max_nodes,
            fallback_on_demand=fallback_on_demand,
            efa=efa,
            local_zone=reservation_local_zone(capacity_reservation_id, region, node_class),
        )
        _write_or_print_manifest(config, formatter, manifest, output_file)

    except Exception as e:
        raise GCOError(f"Failed to create ODCR NodePool: {e}") from e


@nodepools.command("create-capacity-block")
@click.option("--name", "-n", required=True, help="NodePool name")
@click.option("--region", "-r", required=True, help="AWS region")
@click.option(
    "--capacity-reservation-id",
    "-c",
    required=True,
    help="Capacity Reservation ID (cr-xxx) of the purchased Capacity Block",
)
@click.option(
    "--instance-type",
    "-i",
    multiple=True,
    help=(
        "Instance types (can specify multiple; without one, the reservation's own type, "
        "read from EC2, or any amd64 type when that read fails)"
    ),
)
@click.option("--max-nodes", default=100, help="Maximum nodes in pool")
@click.option(
    "--fallback-on-demand",
    is_flag=True,
    help="Fall back to on-demand when the block is exhausted/expired",
)
@click.option(
    "--efa",
    is_flag=True,
    help="Enable EFA support (adds EFA taint and labels for p4d/p5 instances)",
)
@click.option("--cluster", help=_CLUSTER_HELP)
@click.option("--output-file", "-o", help=_OUTPUT_FILE_HELP)
@pass_config
def create_capacity_block_nodepool(
    config: Any,
    name: Any,
    region: Any,
    capacity_reservation_id: Any,
    instance_type: Any,
    max_nodes: Any,
    fallback_on_demand: Any,
    efa: Any,
    cluster: Any,
    output_file: Any,
) -> None:
    """Generate a NodePool backed by a purchased Capacity Block.

    Purchasing a Capacity Block ('gco capacity reserve') yields a normal EC2
    Capacity Reservation ID (cr-xxx). This generates an EKS Auto Mode
    NodeClass that binds it through capacityReservationSelectorTerms and a
    NodePool that launches reserved capacity through it; Auto Mode never uses
    a Capacity Block without such a NodeClass. Because a Capacity Block is
    prepaid for a fixed term, the NodePool defaults to holding that capacity
    rather than consolidating it away. A block in a Local Zone (Capacity
    Blocks are sold in some, such as us-east-1-atl-2a) launches into the
    zone's subnet (cdk.json local_zones), and its nodes carry the zone's
    gco.aws/local-zone taint, so pods also need --local-zone.

    \b
    Examples:
        gco nodepools create-capacity-block -n cb-train -r us-east-1 \\
            -c cr-0123456789abcdef0 -i p5.48xlarge

    \b
        gco nodepools create-capacity-block -n cb-efa -r us-east-1 \\
            -c cr-0123456789abcdef0 -i p4d.24xlarge --efa

    See: https://docs.aws.amazon.com/eks/latest/userguide/auto-odcr.html
    """
    from ..nodepools import (
        generate_capacity_block_nodepool_manifest,
        reservation_local_zone,
        resolve_auto_mode_node_class_inputs,
    )

    formatter = get_output_formatter(config)

    try:
        node_class = resolve_auto_mode_node_class_inputs(
            cluster or f"{config.project_name}-{region}", region
        )
        manifest = generate_capacity_block_nodepool_manifest(
            name=name,
            region=region,
            capacity_reservation_id=capacity_reservation_id,
            node_class=node_class,
            instance_types=_instance_types(instance_type, capacity_reservation_id, region),
            max_nodes=max_nodes,
            fallback_on_demand=fallback_on_demand,
            efa=efa,
            local_zone=reservation_local_zone(capacity_reservation_id, region, node_class),
        )
        _write_or_print_manifest(config, formatter, manifest, output_file)

    except Exception as e:
        raise GCOError(f"Failed to create Capacity Block NodePool: {e}") from e


def _api_server_options(func: Any) -> Any:
    """``--via-ssm`` / ``--bastion-ttl-minutes`` for the commands that talk to the API server.

    The EKS endpoint is private by default, so list, describe and delete reach
    it the way ``gco cluster tunnel`` does; the route rules are the same as
    every other API-server command's ([Route selection] in docs/CLI.md).
    """
    func = click.option(
        "--bastion-ttl-minutes",
        type=int,
        default=DEFAULT_TTL_MINUTES,
        show_default=True,
        help="Self-terminate backstop (minutes) for an `--via-ssm auto` bastion.",
    )(func)
    func = click.option(
        "--via-ssm",
        "via_ssm",
        metavar="INSTANCE_ID|auto",
        help=(
            "Reach the private API endpoint through an SSM-managed instance: an instance "
            "id, or 'auto' to provision a self-terminating ephemeral bastion and tear it "
            "down afterwards (requires the Session Manager plugin). Used whenever private "
            "endpoint access is on."
        ),
    )(func)
    return func


@contextmanager
def _api_server(
    formatter: Any, cluster_name: str, region: str, via_ssm: str | None, ttl: int, yes: bool
) -> Iterator[dict[str, str | None]]:
    """Yield the ``server``/``tls_server_name`` overrides for the route to ``cluster_name``."""
    from ..cluster_tunnel import open_api_server_tunnel

    with open_api_server_tunnel(
        formatter,
        cluster=cluster_name,
        region=region,
        via_ssm=via_ssm,
        bastion_ttl_minutes=ttl,
        assume_yes=yes,
    ) as session:
        yield {"server": session.server, "tls_server_name": session.tls_server_name}


@nodepools.command("delete")
@click.argument("nodepool_name")
@click.option("--region", "-r", required=True, help="AWS region")
@click.option("--cluster", help="EKS cluster name (defaults to <project_name>-<region>)")
@_api_server_options
@click.option(
    "--yes",
    "-y",
    is_flag=True,
    help="Skip the deletion confirmation and the `--via-ssm auto` bastion prompt",
)
@pass_config
def delete_nodepool(
    config: Any,
    nodepool_name: Any,
    region: Any,
    cluster: Any,
    via_ssm: Any,
    bastion_ttl_minutes: Any,
    yes: Any,
) -> None:
    """Delete a NodePool and its paired NodeClass.

    Removes the NodePool and the ``<name>-nodeclass`` NodeClass created with
    it. EKS Auto Mode drains and terminates any nodes the NodePool
    provisioned. Cannot be undone. The EKS endpoint is private by default:
    pass --via-ssm auto (or an SSM-managed instance id) to reach it.

    \b
    Examples:
        gco nodepools delete gpu-reserved -r us-east-1 --via-ssm auto
        gco nodepools delete gpu-reserved -r us-east-1 --via-ssm auto -y
    """
    from ..nodepools import delete_cluster_nodepool

    formatter = get_output_formatter(config)

    if not yes:
        confirm(f"Delete NodePool '{nodepool_name}' in {region}?", abort=True)

    try:
        cluster_name = cluster or f"{config.project_name}-{region}"
        with _api_server(
            formatter, cluster_name, region, via_ssm, bastion_ttl_minutes, yes
        ) as route:
            deleted = delete_cluster_nodepool(cluster_name, region, nodepool_name, **route)
        formatter.print_success(f"Deleted NodePool {nodepool_name}")
        if deleted.get("nodeclass"):
            formatter.print_info(f"Deleted NodeClass {deleted['nodeclass']}")
    except Exception as e:
        raise GCOError(f"Failed to delete NodePool: {e}") from e


@nodepools.command("list")
@click.option("--region", "-r", help="Filter by region")
@click.option("--cluster", help="EKS cluster name (defaults to <project_name>-<region>)")
@_api_server_options
@click.option(
    "--yes", "-y", is_flag=True, help="Skip the confirmation prompt for an `--via-ssm auto` bastion"
)
@pass_config
def list_nodepools(
    config: Any, region: Any, cluster: Any, via_ssm: Any, bastion_ttl_minutes: Any, yes: Any
) -> None:
    """List NodePools in the cluster.

    The EKS endpoint is private by default: pass --via-ssm auto (or an
    SSM-managed instance id) to reach it.

    \b
    Examples:
        gco nodepools list --region us-east-1 --via-ssm auto -y
        gco nodepools list --cluster my-cluster --region us-east-1
    """
    from ..nodepools import list_cluster_nodepools

    formatter = get_output_formatter(config)

    try:
        if not region and not cluster:
            raise GCOError("Either --region or --cluster is required")

        cluster_name = cluster or f"{config.project_name}-{region}"
        target_region = region or config.default_region
        with _api_server(
            formatter, cluster_name, target_region, via_ssm, bastion_ttl_minutes, yes
        ) as route:
            nodepools_list = list_cluster_nodepools(cluster_name, target_region, **route)

        if not nodepools_list and config.output_format == "table":
            formatter.print_info("No NodePools found")
            return
        # JSON/YAML keep the list shape: an empty result is `[]`.

        formatter.print(nodepools_list)

    except GCOError:
        raise
    except Exception as e:
        raise GCOError(f"Failed to list NodePools: {e}") from e


@nodepools.command("describe")
@click.argument("nodepool_name")
@click.option("--region", "-r", required=True, help="AWS region")
@click.option("--cluster", help="EKS cluster name (defaults to <project_name>-<region>)")
@_api_server_options
@click.option(
    "--yes", "-y", is_flag=True, help="Skip the confirmation prompt for an `--via-ssm auto` bastion"
)
@pass_config
def describe_nodepool(
    config: Any,
    nodepool_name: Any,
    region: Any,
    cluster: Any,
    via_ssm: Any,
    bastion_ttl_minutes: Any,
    yes: Any,
) -> None:
    """Describe a NodePool.

    The EKS endpoint is private by default: pass --via-ssm auto (or an
    SSM-managed instance id) to reach it.

    \b
    Examples:
        gco nodepools describe gpu-x86-pool --region us-east-1 --via-ssm auto -y
    """
    from ..nodepools import describe_cluster_nodepool

    formatter = get_output_formatter(config)

    try:
        cluster_name = cluster or f"{config.project_name}-{region}"
        with _api_server(
            formatter, cluster_name, region, via_ssm, bastion_ttl_minutes, yes
        ) as route:
            nodepool = describe_cluster_nodepool(cluster_name, region, nodepool_name, **route)

        if not nodepool:
            raise GCOError(f"NodePool {nodepool_name} not found")

        formatter.print(nodepool)

    except GCOError:
        raise
    except Exception as e:
        raise GCOError(f"Failed to describe NodePool: {e}") from e
