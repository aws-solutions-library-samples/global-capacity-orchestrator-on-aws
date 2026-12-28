"""Capacity checking commands."""

import json
import logging
import re
import shlex
import sys
import textwrap
from collections.abc import Mapping
from typing import Any

import click
from botocore.exceptions import BotoCoreError, ClientError

from gco.aws_names import is_aws_region_name
from gco.bedrock import BEDROCK_FTU_REMEDIATION, is_bedrock_ftu_form_error

from ..capacity import get_capacity_checker
from ..capacity.blocks import group_rejections
from ..capacity.data_locality import (
    BASIS_LABELS,
    DEFAULT_DATA_WEIGHT,
    DataInput,
    format_amount,
    format_usd,
    parse_s3_uri,
    resolve_data_inputs,
)
from ..capacity.history import METRIC_FIELDS
from ..capacity.multi_region import NO_GPU_NODES_REASON
from ..capacity.stay_or_move import AFTER_JOB_CHOICES, AFTER_JOB_KEEP
from ..config import GCOConfig
from ..errors import GCOError
from ..output import confirm, format_capacity_table, get_output_formatter, interactive_echo

logger = logging.getLogger(__name__)

pass_config = click.make_pass_decorator(GCOConfig, ensure=True)

_CONFIRMATION_HELP = (
    "Skip the confirmation prompt; required when stdin is not a terminal (scripts, CI)"
)


def _stdin_is_interactive() -> bool:
    """Whether a person on a terminal can answer a confirmation prompt."""
    stdin = sys.stdin
    return stdin is not None and stdin.isatty()


def _confirm_request(question: str, *, yes: bool, dry_run: bool, request: str) -> None:
    """Ask before a request that changes the account; ``request`` says what it does.

    A dry run changes nothing and ``--yes`` answers in advance. Without a
    terminal on stdin nobody can answer, and a prompt reading an open pipe
    would wait forever, so the command stops before calling EC2 instead.
    A declined prompt aborts with exit status 1.
    """
    if yes or dry_run:
        return
    if not _stdin_is_interactive():
        raise click.UsageError(
            f"{request} and stdin is not a terminal, so it cannot be "
            "confirmed; pass --yes to confirm it, or --dry-run to check it first"
        )
    confirm(question, abort=True)


def _confirm_charges(question: str, *, yes: bool, dry_run: bool) -> None:
    """Ask before a request that starts charges (see :func:`_confirm_request`)."""
    _confirm_request(question, yes=yes, dry_run=dry_run, request="this request incurs charges")


def _canonical_instance_types(_ctx: click.Context, _param: click.Parameter, value: Any) -> Any:
    """Expand friendly instance-type aliases (``p5`` -> ``p5.48xlarge``) as ``-i`` is parsed.

    find-blocks, find-reservations, instance-info, create-reservation,
    recommend-region and the training-plan commands normalize on their own.
    This gives the commands that hand ``-i`` straight to EC2, the Price List
    API or the history table the same reading, so ``gco capacity check -i p5``
    no longer reports that "p5" is not offered.
    """
    from ..capacity.blocks import normalize_instance_type

    if value is None:
        return None
    if isinstance(value, tuple):
        return tuple(normalize_instance_type(item)[0] for item in value)
    return normalize_instance_type(value)[0]


def _print_no_result(config: Any, formatter: Any, message: str, document: Any) -> None:
    """Say there is nothing to report, keeping JSON/YAML stdout one document.

    The warning goes to stderr. Printing only that left machine-readable
    stdout empty, which the MCP server reports as a generic "empty stdout"
    error that hides the reason.
    """
    formatter.print_warning(message)
    if config.output_format != "table":
        formatter.print(document)


def _history_disabled_document() -> dict[str, Any]:
    """The JSON/YAML answer of a history command when the history table is not deployed."""
    return {"historical_enabled": False, "message": _history_disabled_hint()}


@click.group()
@pass_config
def capacity(config: Any) -> None:
    """Check EC2 capacity availability."""


@capacity.command("check")
@click.option(
    "--instance-type",
    "-i",
    required=True,
    callback=_canonical_instance_types,
    help="EC2 instance type or alias (e.g. p5)",
)
@click.option("--region", "-r", required=True, help="AWS region")
@click.option(
    "--type",
    "-t",
    "capacity_type",
    type=click.Choice(["spot", "on-demand", "both"]),
    default="both",
    help="Capacity type to check",
)
@click.option(
    "--enrich-historical",
    is_flag=True,
    help=(
        "Append historical capacity context (requires historical.enabled); "
        "JSON/YAML output becomes one {estimates, historical} document"
    ),
)
@click.option(
    "--enrich-supportability",
    is_flag=True,
    help=(
        "Append the latest display-only Capacity Manager supportability document; "
        "JSON/YAML output becomes one {estimates, supportability} document"
    ),
)
@pass_config
def check_capacity(
    config: Any,
    instance_type: Any,
    region: Any,
    capacity_type: Any,
    enrich_historical: Any,
    enrich_supportability: Any,
) -> None:
    """Check capacity availability for an instance type.

    Provides estimates based on spot price history and availability patterns.
    """
    formatter = get_output_formatter(config)
    checker = get_capacity_checker(config)

    try:
        estimates = checker.estimate_capacity(instance_type, region, capacity_type)

        if config.output_format == "table":
            print(format_capacity_table(estimates))
            if enrich_historical:
                _print_historical_enrichment(formatter, instance_type, region)
            if enrich_supportability:
                _print_supportability_enrichment(formatter, instance_type, region)
        elif enrich_historical or enrich_supportability:
            # One machine document; each enrichment is null when it cannot be
            # read, and the reason goes to stderr.
            document: dict[str, Any] = {"estimates": estimates}
            if enrich_historical:
                document["historical"] = _historical_statistics(formatter, instance_type, region)
            if enrich_supportability:
                document["supportability"] = _supportability_enrichment(
                    formatter, instance_type, region
                )
                notice = _supportability_notice(document["supportability"])
                if notice and document["supportability"]["state"] != "read_unavailable":
                    formatter.print_warning(notice)
            formatter.print(document)
        else:
            formatter.print(estimates)

    except Exception as e:
        raise GCOError(f"Failed to check capacity: {e}") from e


@capacity.command("recommend")
@click.option(
    "--instance-type",
    "-i",
    required=True,
    callback=_canonical_instance_types,
    help="EC2 instance type or alias (e.g. p5)",
)
@click.option("--region", "-r", required=True, help="AWS region")
@click.option(
    "--fault-tolerance",
    "-f",
    type=click.Choice(["high", "medium", "low"]),
    default="medium",
    help="Fault tolerance level",
)
@pass_config
def recommend_capacity(config: Any, instance_type: Any, region: Any, fault_tolerance: Any) -> None:
    """Get capacity type recommendation for a workload."""
    formatter = get_output_formatter(config)
    checker = get_capacity_checker(config)

    try:
        capacity_type, explanation = checker.recommend_capacity_type(
            instance_type, region, fault_tolerance
        )

        if config.output_format == "table":
            formatter.print_info(f"Recommended: {capacity_type.upper()}")
            formatter.print_info(f"Reason: {explanation}")
        else:
            formatter.print(
                {
                    "capacity_type": capacity_type,
                    "explanation": explanation,
                }
            )

    except Exception as e:
        raise GCOError(f"Failed to get recommendation: {e}") from e


@capacity.command("spot-prices")
@click.option(
    "--instance-type",
    "-i",
    required=True,
    callback=_canonical_instance_types,
    help="EC2 instance type or alias (e.g. p5)",
)
@click.option("--region", "-r", required=True, help="AWS region")
@click.option("--days", "-d", default=7, help="Days of history")
@pass_config
def spot_prices(config: Any, instance_type: Any, region: Any, days: Any) -> None:
    """Get spot price history for an instance type."""
    formatter = get_output_formatter(config)
    checker = get_capacity_checker(config)

    try:
        prices = checker.get_spot_price_history(instance_type, region, days)

        if not prices:
            formatter.print_warning(f"No spot price data for {instance_type} in {region}")
            if config.output_format == "table":
                return
            # JSON/YAML keep the list shape: an empty result is `[]`.

        if config.output_format != "table":
            # The `*_7d` field names stay for JSON/YAML readers; `window_days`
            # says what they cover.
            formatter.print(prices)
            return
        # The table's headers name the window the figures cover.
        window = prices[0].window_days
        formatter.print(
            [
                {
                    "availability_zone": price.availability_zone,
                    "current_price": price.current_price,
                    f"avg_price_{window}d": price.avg_price_7d,
                    f"min_price_{window}d": price.min_price_7d,
                    f"max_price_{window}d": price.max_price_7d,
                    "price_stability": price.price_stability,
                }
                for price in prices
            ]
        )

    except Exception as e:
        raise GCOError(f"Failed to get spot prices: {e}") from e


def _neuron_core_detail(device: dict[str, Any]) -> str:
    """`` (8 cores v3)`` for one Neuron device line, from what EC2 reports.

    EC2 gives no NeuronCore detail for the Neuron devices it lists under
    ``GpuInfo`` (trn3's Trainium3), so a count or version it did not report
    is left out rather than printed as ``None``; with neither, the line has
    no detail.
    """
    parts = []
    if device.get("core_count") is not None:
        parts.append(f"{device['core_count']} cores")
    if device.get("core_version") is not None:
        parts.append(f"v{device['core_version']}")
    return f" ({' '.join(parts)})" if parts else ""


@capacity.command("instance-info")
@click.argument("instance_type")
@click.option(
    "--region",
    "-r",
    help="Region to describe the type in (default: the configured default region)",
)
@pass_config
def instance_info(config: Any, instance_type: Any, region: Any) -> None:
    """Describe an instance type's compute characteristics.

    Resolved live from EC2 DescribeInstanceTypes every time — there is no
    checked-in specification table, so a newly launched accelerator family is
    reported the day it ships.

    Reports vCPUs/cores/threads, memory, every accelerator class (NVIDIA GPU,
    AWS Neuron, Inferentia, media, FPGA) with per-model breakdowns, EFA and
    network limits, local NVMe and EBS characteristics, placement-group support,
    purchase options (spot / capacity-block), and platform capabilities.

    DescribeInstanceTypes is region-scoped: a type is only described where it is
    offered. If it is missing, try another region or `gco capacity
    recommend-region`.

    \b
    Examples:
        gco capacity instance-info p5.48xlarge
        gco capacity instance-info trn2.48xlarge -r us-east-1
        gco -o json capacity instance-info p5.48xlarge
        gco -o json capacity instance-info g5.2xlarge | jq '.gpu_devices'
    """
    formatter = get_output_formatter(config)
    checker = get_capacity_checker(config)

    try:
        info = checker.get_instance_info(instance_type, region=region)
        if not info:
            target = region or config.default_region
            raise GCOError(
                f"Could not describe instance type '{instance_type}' in {target}. "
                "It may not exist, or may not be offered in that region — try "
                "--region, or 'gco capacity recommend-region'."
            )

        if config.output_format != "table":
            formatter.print(info)
            return

        print(f"\n  {info.instance_type}  ({info.region})")
        print("  " + "-" * 58)
        print(f"  vCPUs:         {info.vcpus}", end="")
        if info.cores is not None:
            print(f"  ({info.cores} cores x {info.threads_per_core} threads)", end="")
        print()
        print(f"  Memory:        {info.memory_gib} GiB")
        print(f"  Architecture:  {', '.join(info.architectures) or info.architecture}")
        if info.processor_manufacturer:
            clock = (
                f" @ {info.sustained_clock_speed_ghz} GHz" if info.sustained_clock_speed_ghz else ""
            )
            print(f"  Processor:     {info.processor_manufacturer}{clock}")

        if info.gpu_devices:
            print(f"\n  GPUs:          {info.gpu_count} total, {info.gpu_memory_gib} GiB total")
            for device in info.gpu_devices:
                print(
                    f"    {device.get('count')}x {device.get('manufacturer')} "
                    f"{device.get('name')} @ {device.get('memory_gib')} GiB each"
                )
        if info.neuron_devices:
            print(
                f"\n  Neuron:        {info.neuron_count} devices, "
                f"{info.neuron_memory_gib} GiB total"
            )
            for device in info.neuron_devices:
                print(
                    f"    {device.get('count')}x {device.get('name')}{_neuron_core_detail(device)}"
                )
        if info.inference_accelerators:
            print(f"\n  Inferentia:    {info.inference_accelerator_count} accelerators")

        print("\n  NETWORK")
        print(f"    EFA:              {'yes' if info.efa_supported else 'no'}", end="")
        if info.efa_max_interfaces:
            print(f" (max {info.efa_max_interfaces} interfaces)", end="")
        print()
        print(f"    Performance:      {info.network_performance}")
        print(f"    Max ENIs:         {info.maximum_network_interfaces}")
        if info.maximum_network_cards:
            print(f"    Network cards:    {info.maximum_network_cards}")

        print("\n  STORAGE")
        if info.instance_storage_total_gb:
            disks = ", ".join(
                f"{d.get('count')}x {d.get('size_gb')} GB {d.get('type')}"
                for d in info.instance_storage_disks
            )
            print(f"    Local:            {info.instance_storage_total_gb} GB ({disks})")
        else:
            print("    Local:            none (EBS only)")
        print(f"    EBS optimized:    {info.ebs_optimized_support}")
        if info.ebs_maximum_iops:
            print(
                f"    EBS max:          {info.ebs_maximum_iops} IOPS, "
                f"{info.ebs_maximum_throughput_mbps} MB/s"
            )

        print("\n  PURCHASING")
        print(f"    Usage classes:    {', '.join(info.supported_usage_classes)}")
        print(f"    Capacity blocks:  {'yes' if info.capacity_block_supported else 'no'}")
        if info.supported_placement_strategies:
            print(f"    Placement:        {', '.join(info.supported_placement_strategies)}")
        print(f"    Current gen:      {'yes' if info.current_generation else 'no'}")
        print()

    except GCOError:
        raise
    except Exception as e:
        raise GCOError(f"Failed to get instance info: {e}") from e


@capacity.command("status")
@click.option("--region", "-r", help="Specific region to check")
@click.option(
    "--all-regions",
    "-a",
    is_flag=True,
    default=True,
    help="Check every deployed region (the default; accepted for compatibility)",
)
@pass_config
def capacity_status(config: Any, region: Any, all_regions: Any) -> None:
    """Show comprehensive resource utilization across regions.

    Displays the SQS job-queue depth, the running (active) Job count the
    health monitor publishes, and GPU/CPU utilization for one or all GCO
    clusters. A signal that could not be read shows as "-" and the region's
    TELEMETRY column says so. A region whose check failed is named on stderr;
    when region discovery or every region failed, the command exits 1.

    \b
    Examples:
        gco capacity status
        gco capacity status --region us-east-1
        gco capacity status --all-regions
    """
    from ..capacity import get_multi_region_capacity_checker

    formatter = get_output_formatter(config)

    try:
        checker = get_multi_region_capacity_checker(config)

        if region:
            capacity = checker.get_region_capacity(region)
            formatter.print(capacity)
        else:
            capacities = checker.get_all_regions_capacity()
            failures = checker.region_errors

            if not capacities:
                if failures:
                    # Discovery or every region failed: not "no stacks", and
                    # exiting 0 here hid the failure from scripts and the MCP.
                    raise GCOError("Could not read capacity status: " + "; ".join(failures))
                formatter.print_warning("No GCO stacks found")
                if config.output_format != "table":
                    formatter.print(capacities)
                return

            for failure in failures:
                formatter.print_warning(f"Capacity status check failed for {failure}")

            if config.output_format == "table":
                print("\n  REGION          QUEUE  RUNNING  GPU%   CPU%   SCORE  TELEMETRY")
                print("  " + "-" * 66)
                for c in sorted(capacities, key=lambda x: x.recommendation_score):
                    missing = set(c.unavailable_signals)
                    queue = "-" if "queue" in missing else str(c.queue_depth)
                    running = "-" if "jobs" in missing else str(c.running_jobs)
                    gpu = _gpu_cell(c.gpu_utilization, c.total_gpus, measured="gpu" not in missing)
                    cpu = "-" if "cpu" in missing else f"{c.cpu_utilization:.0f}%"
                    print(
                        f"  {c.region:<15} {queue:>5}  {running:>7}  {gpu:>4}  {cpu:>5}  "
                        f"{c.recommendation_score:>5.0f}  {c.telemetry_status}"
                    )

                print()
                if any(c.without_gpu_nodes for c in capacities):
                    print(f"  GPU% none: {NO_GPU_NODES_REASON}\n")
                best = min(capacities, key=lambda x: x.recommendation_score)
                formatter.print_info(f"Recommended region: {best.region} (lowest score = best)")
            else:
                formatter.print(capacities)

    except GCOError:
        raise
    except Exception as e:
        raise GCOError(f"Failed to get capacity status: {e}") from e


def _gpu_cell(utilization: float, total_gpus: int | None, *, measured: bool = True) -> str:
    """A Region's GPU% cell: ``-`` unmeasured, ``none`` without GPU nodes, else the percent.

    A Region without GPU nodes reads 0%, which is no idle GPU.
    """
    if not measured:
        return "-"
    return "none" if total_gpus == 0 else f"{utilization:.0f}%"


def _ranked_region_line(backend: str, entry: dict[str, Any]) -> str:
    """One ``--verbose`` ranking line, showing the signals the backend was scored on."""
    line = f"  {entry['region']}: score={entry['score']:.4f}"
    if backend == "hyperpod":
        cluster = entry.get("hyperpod") or {}
        gpus = entry.get("gpus_available")
        return (
            f"{line}, hyperpod={cluster.get('status') or 'unknown'}, "
            f"nodes={cluster.get('nodes_current', 0)}/{cluster.get('nodes_target', 0)}, "
            f"gpus={'?' if gpus is None else gpus}, queue={entry['queue_depth']}"
        )
    if backend == "pcs":
        cluster = entry.get("pcs") or {}
        pending = cluster.get("slurm_pending_jobs")
        headroom = entry.get("headroom")
        outlook = entry.get("launch_outlook") or {}
        lines = [
            f"{line}, pcs={cluster.get('status') or 'unknown'}, "
            f"pending={'?' if pending is None else pending}, "
            f"headroom={'?' if headroom is None else headroom}, "
            f"outlook={outlook.get('outlook') or '?'}"
        ]
        if outlook.get("summary"):
            lines.append(f"      {outlook['summary']}")
        lines.extend(f"      not known: {item}" for item in outlook.get("not_known") or [])
        return "\n".join(lines)
    gpu = _gpu_cell(entry["gpu_utilization"], entry.get("total_gpus"))
    return f"{line}, queue={entry['queue_depth']}, gpu={gpu}"


def _data_uris(
    ctx: click.Context, param: click.Parameter, value: tuple[str, ...]
) -> tuple[str, ...]:
    """Refuse a ``--data`` value that is not an S3 URI; drop repeats."""
    for uri in value:
        try:
            parse_s3_uri(uri)
        except ValueError as exc:
            raise click.BadParameter(str(exc), ctx=ctx, param=param) from exc
    return tuple(dict.fromkeys(value))


def _dataset_names(
    ctx: click.Context, param: click.Parameter, value: tuple[str, ...]
) -> tuple[str, ...]:
    """Refuse a ``--dataset`` value that cannot name a dataset; drop repeats."""
    from ..datasets import validate_name

    for name in value:
        try:
            validate_name(name)
        except ValueError as exc:
            raise click.BadParameter(str(exc), ctx=ctx, param=param) from exc
    return tuple(dict.fromkeys(value))


#: ``--data``, ``--dataset`` and ``--data-size-gb``, shared with ``gco jobs submit-sqs``.
data_option = click.option(
    "--data",
    "data_uris",
    multiple=True,
    metavar="S3_URI",
    callback=_data_uris,
    help=(
        "Input data the job reads, as s3://BUCKET/PREFIX (repeatable): the EKS ranking prefers "
        "Regions that would move less of it, priced with the AWS Price List"
    ),
)
dataset_option = click.option(
    "--dataset",
    "dataset_names",
    multiple=True,
    metavar="NAME",
    callback=_dataset_names,
    help=(
        "A gco datasets dataset the job reads (repeatable): every Region with a complete copy "
        "holds it"
    ),
)
data_size_option = click.option(
    "--data-size-gb",
    type=click.FloatRange(min=0, min_open=True),
    default=None,
    help=(
        "Total size in GB of the --data and --dataset inputs, split evenly between them; "
        "skips listing the objects and reading the dataset manifests"
    ),
)


def check_data_size(
    data_uris: tuple[str, ...], dataset_names: tuple[str, ...], data_size_gb: float | None
) -> None:
    """Refuse ``--data-size-gb`` without an input to size."""
    if data_size_gb is not None and not (data_uris or dataset_names):
        raise click.UsageError(
            "--data-size-gb is the size of the --data and --dataset inputs: name at least one"
        )


def check_auto_region_data(
    auto_region: bool,
    data_uris: tuple[str, ...],
    dataset_names: tuple[str, ...],
    data_size_gb: float | None,
) -> None:
    """Refuse the data options where nothing would weigh them, or a size without an input.

    ``gco jobs submit-sqs``, ``gco dag run`` and ``gco templates run`` weigh a
    job's input data only while ``--auto-region`` ranks the Regions.
    """
    if (data_uris or dataset_names or data_size_gb is not None) and not auto_region:
        raise click.UsageError(
            "--data, --dataset and --data-size-gb are weighed when --auto-region picks the "
            "Region: add --auto-region"
        )
    check_data_size(data_uris, dataset_names, data_size_gb)


def data_inputs(
    config: GCOConfig,
    data_uris: tuple[str, ...],
    dataset_names: tuple[str, ...],
    data_size_gb: float | None,
) -> list[DataInput]:
    """The ``--data`` and ``--dataset`` inputs, located and sized; empty without either."""
    if not (data_uris or dataset_names):
        return []
    return resolve_data_inputs(
        data_uris,
        dataset_names,
        probe_region=config.default_region,
        total_size_gb=data_size_gb,
        config=config,
    )


def data_locality_lines(recommendation: dict[str, Any]) -> list[str]:
    """The table output's data columns, shown only when data was given.

    What each ranked Region would move and its estimated cost, then the notes
    on what could not be read.
    """
    summary = recommendation.get("data_locality")
    if not summary:
        return []
    basis = summary.get("basis")
    if not summary.get("weighed"):
        header = "Input data (for reference: this ranking does not weigh it)"
    elif basis:
        header = f"Input data (weight {summary['weight']:g}, compared on {BASIS_LABELS[basis]})"
    else:
        header = "Input data (not weighed: no input's Region is known)"
    lines = [header]
    entries = [entry for entry in recommendation.get("all_regions", []) if "data_locality" in entry]
    if entries:
        lines.append(f"  {'REGION':<15} {'TO MOVE':<36} EST. COST")
    for entry in entries:
        numbers = entry["data_locality"]
        moved = "nothing"
        if numbers["inputs_to_move"]:
            moved = format_amount(
                numbers["gb_to_move"],
                lower_bound=numbers["gb_is_lower_bound"],
                unsized=numbers["inputs_of_unknown_size"],
            )
        usd = numbers["estimated_usd"]
        cost = "-" if usd is None else format_usd(usd)
        lines.append(f"  {entry['region']:<15} {moved:<36} {cost}")
    lines.extend(f"  Note: {note}" for note in summary.get("notes", []))
    return lines


@capacity.command("recommend-region")
@click.option(
    "--gpu",
    is_flag=True,
    help=(
        "Job requires GPUs (informational; name the GPUs with --gpu-count and "
        "the type with --instance-type, which the ranking uses)"
    ),
)
@click.option("--min-gpus", default=0, help="Minimum GPUs required")
@click.option(
    "--instance-type",
    "-i",
    default=None,
    help=(
        "Specific instance type for workload-aware scoring; with --backend hyperpod, "
        "the instance group type a Region must have; with --backend pcs, the type a "
        "compute node group must launch for its headroom to count"
    ),
)
@click.option("--gpu-count", default=0, help="Number of GPUs required")
@click.option(
    "--backend",
    type=click.Choice(["eks", "hyperpod", "pcs"]),
    default="eks",
    show_default=True,
    help=(
        "Capacity pool to place on: eks (the Region's EKS cluster), hyperpod (only Regions "
        "running SageMaker HyperPod, ranked on the cluster's health and GPU pool), pcs (only "
        "Regions running AWS PCS, ranked on the ACTIVE node groups' headroom, idle Slurm "
        "nodes, the Slurm queue and how likely EC2 is to launch the nodes)"
    ),
)
@data_option
@dataset_option
@data_size_option
@click.option(
    "--data-weight",
    type=click.FloatRange(min=0),
    default=DEFAULT_DATA_WEIGHT,
    show_default=True,
    help=(
        "How much the input data counts against capacity, on the weighted ranking's 0-1 "
        "scale; 0 reports the data without changing the order"
    ),
)
@pass_config
def recommend_region(
    config: Any,
    gpu: Any,
    min_gpus: Any,
    instance_type: Any,
    gpu_count: Any,
    backend: Any,
    data_uris: tuple[str, ...],
    dataset_names: tuple[str, ...],
    data_size_gb: float | None,
    data_weight: float,
) -> None:
    """Recommend optimal region for job placement.

    Analyzes capacity across all deployed EKS regions and recommends
    the best region. When --instance-type is provided, uses weighted
    multi-signal scoring that factors in spot placement scores, pricing,
    queue depth, GPU utilization, and running job counts; Regions that do
    not offer the type are left out, and the command fails when none does.

    Without --instance-type, uses a simpler composite score based on
    queue depth, GPU utilization, and running jobs.

    --backend hyperpod considers only Regions whose stack runs a SageMaker
    HyperPod cluster and ranks them on the cluster's health, whether its GPU
    pool fits --gpu-count (and has --instance-type, if given), and the
    Region's job queue. --backend pcs considers only Regions running AWS PCS
    and ranks them on the cluster's health, how many more compute nodes its
    ACTIVE node groups can launch and how likely EC2 is to supply them (the
    Spot placement score of a Spot node group's instance pool, the On-Demand
    estimate for an On-Demand group), and Slurm's pending jobs; with
    --instance-type or --gpu-count only the node groups that launch that
    shape count. Either fails when no Region runs the backend instead of
    falling back to the default Region.

    --data names S3 data the job reads and --dataset a gco datasets
    dataset (both repeatable). The EKS ranking then adds to each Region's
    score what moving that data there would cost, relative to the costliest
    Region, times --data-weight. The bucket's Region comes from HeadBucket,
    the size from listing the prefix (or --data-size-gb) and the price from
    the AWS Price List; what cannot be read is reported, not guessed.
    --backend hyperpod and pcs report the numbers without reordering.

    \b
    Examples:
        gco capacity recommend-region
        gco capacity recommend-region --gpu
        gco capacity recommend-region -i g5.xlarge
        gco capacity recommend-region -i p4d.24xlarge --gpu-count 8
        gco capacity recommend-region --backend hyperpod --gpu-count 8
        gco capacity recommend-region --backend pcs
        gco capacity recommend-region --backend pcs -i p5.48xlarge --gpu-count 16
        gco capacity recommend-region -i p5.48xlarge --data s3://my-training-data/tokens/
        gco capacity recommend-region --dataset imagenet --data-size-gb 150
    """
    from ..capacity import get_multi_region_capacity_checker

    formatter = get_output_formatter(config)
    check_data_size(data_uris, dataset_names, data_size_gb)

    try:
        checker = get_multi_region_capacity_checker(config)
        inputs = data_inputs(config, data_uris, dataset_names, data_size_gb)
        weighed: dict[str, Any] = {"data": inputs, "data_weight": data_weight} if inputs else {}
        recommendation = checker.recommend_region_for_job(
            gpu_required=gpu,
            min_gpus=min_gpus,
            instance_type=instance_type,
            gpu_count=gpu_count,
            backend=backend,
            **weighed,
        )

        if config.output_format == "table":
            formatter.print_success(f"Recommended region: {recommendation['region']}")
            formatter.print_info(f"Reason: {recommendation['reason']}")
            data_lines = data_locality_lines(recommendation)
            if data_lines:
                print()
                print("\n".join(data_lines))

            if config.verbose:
                print("\nAll regions ranked:")
                for r in recommendation.get("all_regions", []):
                    print(_ranked_region_line(backend, r))
                for r in recommendation.get("ineligible_regions", []):
                    print(f"  {r['region']}: not eligible ({r['reason']})")
        else:
            formatter.print(recommendation)

    except Exception as e:
        raise GCOError(f"Failed to get recommendation: {e}") from e


_AI_DISCLAIMER_LINES = (
    "",
    "  " + "=" * 70,
    "  ⚠️  AI-POWERED RECOMMENDATION DISCLAIMER",
    "  " + "-" * 70,
    "  This recommendation is generated by an AI model and should be",
    "  validated before making production decisions.",
    "  ",
    "  • Capacity availability can change rapidly",
    "  • Spot instances may be interrupted at any time",
    "  • Pricing data may not reflect real-time prices",
    "  • AI recommendations are not guaranteed to be optimal",
    "  " + "=" * 70,
    "",
)

#: An EC2 instance type once aliases are expanded (g5.xlarge, p6-b200.48xlarge).
_EC2_INSTANCE_TYPE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*\.[a-z0-9-]+$")


def _ai_instance_types(ctx: click.Context, param: click.Parameter, value: Any) -> tuple[str, ...]:
    """Expand aliases, drop repeats and refuse names that are not EC2 instance types.

    The names reach the model's prompt as well as the AWS APIs, so only
    instance-type names are accepted.
    """
    from ..capacity.blocks import normalize_instance_type

    names: list[str] = []
    for item in value or ():
        canonical, note = normalize_instance_type(item)
        canonical = canonical.strip().lower()
        if not _EC2_INSTANCE_TYPE.fullmatch(canonical):
            raise click.BadParameter(
                f"{item!r} is not an EC2 instance type" + (f" ({note})" if note else ""),
                ctx=ctx,
                param=param,
            )
        if canonical not in names:
            names.append(canonical)
    return tuple(names)


def _aws_region_names(ctx: click.Context, param: click.Parameter, value: Any) -> Any:
    """Refuse names that are not AWS Regions, in one value or a repeatable option's tuple."""
    if value is None:
        return None
    regions: list[str] = []
    for item in value if isinstance(value, tuple) else (value,):
        name = item.strip().lower()
        if not is_aws_region_name(name):
            raise click.BadParameter(f"{item!r} is not an AWS Region name", ctx=ctx, param=param)
        if name not in regions:
            regions.append(name)
    return tuple(regions) if isinstance(value, tuple) else regions[0]


def _recommendation_to_dict(recommendation: Any, raw: bool) -> dict[str, Any]:
    """Serialize a BedrockCapacityRecommendation for JSON/YAML output.

    The document carries the disclaimer, so a caller that reads only stdout
    (the MCP tool) has it too, along with GCO's checks of the answer against
    the gathered data and what the answer rests on. The model's raw response
    is long and only for debugging, so it is included only with --raw, as in
    table mode.
    """
    from ..capacity.advisor import AI_RECOMMENDATION_DISCLAIMER

    document: dict[str, Any] = {
        "recommended_region": recommendation.recommended_region,
        "recommended_instance_type": recommendation.recommended_instance_type,
        "recommended_capacity_type": recommendation.recommended_capacity_type,
        "instance_count": recommendation.instance_count,
        "confidence": recommendation.confidence,
        "cost_estimate": recommendation.cost_estimate,
        "reasoning": recommendation.reasoning,
        "reservation_advice": recommendation.reservation_advice,
        "alternative_options": recommendation.alternative_options,
        "warnings": recommendation.warnings,
        "validation_warnings": recommendation.validation_warnings,
        "model_id": recommendation.model_id,
        "bedrock_region": recommendation.bedrock_region,
        "data_collected_at": recommendation.data_collected_at,
        "regions_analyzed": recommendation.regions_analyzed,
        "instance_types_analyzed": recommendation.instance_types_analyzed,
        "data_gaps": recommendation.data_gaps,
        "usage": recommendation.usage,
        "latency_ms": recommendation.latency_ms,
        "disclaimer": AI_RECOMMENDATION_DISCLAIMER,
    }
    if raw:
        document["raw_response"] = recommendation.raw_response
    return document


def _print_section(title: str, lines: list[str]) -> None:
    """A titled block of the ai-recommend report; nothing when ``lines`` is empty."""
    if not lines:
        return
    print(f"  {title}:")
    print("  " + "-" * 68)
    for line in lines:
        print(f"  {line}")
    print()


def _wrapped(text: Any) -> list[str]:
    """``text`` wrapped to the report's width, paragraph by paragraph."""
    lines: list[str] = []
    for paragraph in str(text or "").strip().splitlines():
        lines.extend(textwrap.wrap(paragraph, width=68, break_on_hyphens=False) or [""])
    return lines


def _bullets(items: list[Any]) -> list[str]:
    """Each item as a bullet wrapped to the report's width."""
    lines: list[str] = []
    for item in items:
        lines.extend(
            textwrap.wrap(
                str(item),
                width=68,
                initial_indent="• ",
                subsequent_indent="  ",
                break_on_hyphens=False,
            )
        )
    return lines


def _data_gap_lines(gaps: list[dict[str, Any]]) -> list[str]:
    """One entry per failed lookup source and error, naming the Regions."""
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for gap in gaps:
        grouped.setdefault((str(gap.get("source")), str(gap.get("error"))), []).append(gap)
    lines = []
    for (source, error), rows in sorted(grouped.items()):
        regions = ", ".join(sorted({str(row.get("region")) for row in rows}))
        lookups = f"{len(rows)} lookup" + ("s" if len(rows) > 1 else "")
        lines.append(f"{source}: {error} ({lookups} in {regions})")
    return lines


def _provenance_line(recommendation: Any) -> str:
    """The model, Region, data time, tokens and latency behind a recommendation."""
    parts = []
    model_id = getattr(recommendation, "model_id", None)
    if model_id:
        region = getattr(recommendation, "bedrock_region", None)
        parts.append(f"Model {model_id}" + (f" in {region}" if region else ""))
    collected = getattr(recommendation, "data_collected_at", None)
    if collected:
        parts.append(f"data read {collected}")
    usage = getattr(recommendation, "usage", None) or {}
    if "inputTokens" in usage and "outputTokens" in usage:
        parts.append(f"{usage['inputTokens']} input + {usage['outputTokens']} output tokens")
    latency = getattr(recommendation, "latency_ms", None)
    if latency is not None:
        parts.append(f"{latency / 1000:.1f} s")
    return "; ".join(parts)


def _print_ai_recommendation(recommendation: Any, raw: bool) -> None:
    """The table-mode report of a recommendation."""
    print()
    print("  " + "=" * 70)
    print("  🤖 AI RECOMMENDATION")
    print("  " + "=" * 70)
    print()
    print(f"  Region:        {recommendation.recommended_region}")
    print(f"  Instance Type: {recommendation.recommended_instance_type}")
    instance_count = getattr(recommendation, "instance_count", None)
    if instance_count:
        print(f"  Instances:     {instance_count}")
    print(f"  Capacity Type: {str(recommendation.recommended_capacity_type or 'unknown').upper()}")
    print(f"  Confidence:    {str(recommendation.confidence or 'low').upper()}")
    if recommendation.cost_estimate:
        print(f"  Est. Cost:     {recommendation.cost_estimate}")
    print()
    _print_section("REASONING", _wrapped(recommendation.reasoning))
    _print_section("RESERVATIONS", _wrapped(getattr(recommendation, "reservation_advice", None)))

    alternatives = []
    for i, alt in enumerate(recommendation.alternative_options[:3], 1):
        alternatives.append(
            f"{i}. {alt.get('region') or 'N/A'} / "
            f"{alt.get('instance_type') or 'N/A'} / "
            f"{str(alt.get('capacity_type') or 'N/A').upper()}"
        )
        if alt.get("reason"):
            alternatives.extend(
                textwrap.wrap(
                    str(alt["reason"]),
                    width=68,
                    initial_indent="   ",
                    subsequent_indent="   ",
                    break_on_hyphens=False,
                )
            )
    _print_section("ALTERNATIVE OPTIONS", alternatives)
    _print_section("⚠️  WARNINGS", _bullets(recommendation.warnings))
    _print_section(
        "⚠️  CHECKS AGAINST THE GATHERED DATA",
        _bullets(getattr(recommendation, "validation_warnings", None) or []),
    )
    gaps = getattr(recommendation, "data_gaps", None) or []
    _print_section(
        f"DATA GAPS ({len(gaps)} failed lookup{'s' if len(gaps) > 1 else ''}, "
        "given to the model as unknown)",
        _bullets(_data_gap_lines(gaps)),
    )
    provenance = _provenance_line(recommendation)
    if provenance:
        print(f"  {provenance}")
        print()

    # Show raw response if requested
    if raw:
        print("  RAW AI RESPONSE:")
        print("  " + "-" * 68)
        print(recommendation.raw_response)
        print()

    print("  " + "=" * 70)
    print()


@capacity.command("ai-recommend")
@click.option(
    "--workload",
    "-w",
    help="What the workload does, in your own words (the first 4000 characters reach the model)",
)
@click.option(
    "--instance-type",
    "-i",
    multiple=True,
    callback=_ai_instance_types,
    help=(
        "Instance type or alias to compare; repeat for more "
        "(default: one per current GPU generation)"
    ),
)
@click.option(
    "--region",
    "-r",
    multiple=True,
    callback=_aws_region_names,
    help="Region to compare; repeat for more (default: the deployed Regions)",
)
@click.option("--gpu", is_flag=True, help="Workload requires GPUs")
@click.option(
    "--min-gpus",
    type=click.IntRange(min=0),
    default=0,
    help="GPUs the workload needs in total, across all its instances",
)
@click.option(
    "--min-memory-gb",
    type=click.IntRange(min=0),
    default=0,
    help="GPU memory the workload needs in total across all its instances, in GB",
)
@click.option(
    "--fault-tolerance",
    "-f",
    type=click.Choice(["high", "medium", "low"]),
    default="medium",
    show_default=True,
    help=(
        "How well the workload survives interruptions: high (it checkpoints, so Spot "
        "fits), medium, or low (it must not be interrupted)"
    ),
)
@click.option(
    "--max-cost",
    type=click.FloatRange(min=0, min_open=True),
    help="Most the workload may cost per hour in USD, all its instances together",
)
@click.option(
    "--model",
    "-m",
    default=None,
    help=(
        "Bedrock model ID to use "
        "(default: cdk.json context.bedrock.capacity_advisor_default_model_id)."
    ),
)
@click.option(
    "--bedrock-region",
    callback=_aws_region_names,
    help=(
        "Region to call Bedrock in (default: AWS_REGION, then AWS_DEFAULT_REGION, "
        "then the CLI's default region)"
    ),
)
@click.option(
    "--data-only",
    is_flag=True,
    help="Print the gathered capacity data as one JSON document and stop; Bedrock is not called",
)
@click.option("--raw", is_flag=True, help="Show raw AI response")
@pass_config
def ai_recommend(
    config: Any,
    workload: Any,
    instance_type: Any,
    region: Any,
    gpu: Any,
    min_gpus: Any,
    min_memory_gb: Any,
    fault_tolerance: Any,
    max_cost: Any,
    model: Any,
    bedrock_region: Any,
    data_only: Any,
    raw: Any,
) -> None:
    """Get AI-powered capacity recommendation using Amazon Bedrock.

    \b
    This command gathers comprehensive capacity data including:
    - Spot placement scores, pricing, and 7-day per-AZ price trends across regions
    - On-demand availability and pricing, and each type's GPUs and memory
    - Capacity Reservations (ODCRs), Capacity Block offerings, and the near-term
      block-availability trend over the window EC2 answers (about nine days)
    - The GCO cluster's queue depth, running jobs and GPU/CPU utilization in
      each Region (a signal that could not be read is reported as unknown)
    - The algorithmic multi-signal region ranking as advisory context
    - Up to seven days of recorded capacity history, when it is deployed

    Without --instance-type, one representative type per current GPU
    generation is scanned (T4, L4, A10G, L40S, RTX PRO 4500/6000 Blackwell,
    A100, H100, H200, B200, B300, Rubin).

    --min-gpus, --min-memory-gb (GPU memory) and --max-cost are totals for
    the whole workload: 16 GPUs on an 8-GPU type is two instances, and the
    cost limit covers both. The answer is checked against the gathered data
    (a Region or type that was not analyzed, too few GPUs, over the cost
    limit, a type EC2 does not offer in the Region); each failed check is
    listed and lowers the confidence to low.

    --data-only prints the gathered data as one JSON document and stops, for
    a caller that reasons over it itself; Bedrock is not called, so --model,
    --bedrock-region and --raw do nothing.

    ⚠️  DISCLAIMER: Recommendations are AI-generated and should be validated
    before making production decisions. Capacity availability and pricing
    can change rapidly.

    \b
    REQUIREMENTS:
    - AWS credentials with bedrock:InvokeModel permission
    - The specified Bedrock model must be enabled in your account
    - Default model: cdk.json context.bedrock.capacity_advisor_default_model_id

    \b
    Examples:
        gco capacity ai-recommend --workload "Training a large language model"

    \b
        gco capacity ai-recommend -w "Inference workload" --gpu --min-gpus 4

    \b
        gco capacity ai-recommend -i g5.xlarge -i g5.2xlarge -r us-east-1 -r us-west-2

    \b
        gco capacity ai-recommend --fault-tolerance high --max-cost 5.00

    \b
        gco capacity ai-recommend -i p5 -r us-east-1 --min-gpus 16 --data-only
    """
    from ..capacity import get_bedrock_capacity_advisor

    formatter = get_output_formatter(config)

    requirements = {
        "gpu_required": gpu,
        "min_gpus": min_gpus if min_gpus > 0 else None,
        "min_memory_gb": min_memory_gb if min_memory_gb > 0 else None,
        "fault_tolerance": fault_tolerance,
        "max_cost_per_hour": max_cost,
    }
    # Remove None values
    requirements = {k: v for k, v in requirements.items() if v is not None}
    instance_types = list(instance_type) if instance_type else None
    regions = list(region) if region else None

    if not data_only:
        # The disclaimer is for the person reading; in JSON/YAML mode it goes
        # to stderr so stdout stays one document.
        for line in _AI_DISCLAIMER_LINES:
            interactive_echo(line)

    try:
        advisor = get_bedrock_capacity_advisor(
            config, model_id=model, bedrock_region=bedrock_region
        )

        if data_only:
            # stdout carries only the document, in table mode too.
            click.echo("ℹ Gathering capacity data across regions...", err=True)
            document = {
                "requirements": requirements,
                **advisor.collect_context(
                    instance_types=instance_types, regions=regions, requirements=requirements
                ),
            }
            if config.output_format == "table":
                click.echo(json.dumps(document, indent=2, default=str))
            else:
                formatter.print(document)
            return

        formatter.print_info("Gathering capacity data across regions...")
        formatter.print_info(f"Analyzing with {advisor.model_id} in {advisor.bedrock_region()}...")

        recommendation = advisor.get_recommendation(
            workload_description=workload,
            instance_types=instance_types,
            regions=regions,
            requirements=requirements if requirements else None,
        )

        if config.output_format != "table":
            formatter.print(_recommendation_to_dict(recommendation, raw))
            return
        _print_ai_recommendation(recommendation, raw)

    except Exception as e:
        if is_bedrock_ftu_form_error(e):
            raise GCOError(BEDROCK_FTU_REMEDIATION) from e
        # Advisor errors are already fully worded (and may carry their own
        # remediation); re-prefixing here used to print the same phrase twice.
        raise GCOError(str(e)) from e


@capacity.command("stay-or-move")
@click.option(
    "--data",
    "data_uris",
    multiple=True,
    metavar="S3_URI",
    callback=_data_uris,
    help=(
        "Input data the job reads, as s3://BUCKET/PREFIX (repeatable); a Region holding all of "
        "it runs the job without moving any"
    ),
)
@dataset_option
@data_size_option
@click.option(
    "--instance-type",
    "-i",
    default=None,
    callback=_canonical_instance_types,
    help=(
        "Instance type the job runs on: prices its compute On-Demand in each Region, or names "
        "the blocks --capacity-blocks searches; without it the compute is left out"
    ),
)
@click.option(
    "--instance-count",
    type=click.IntRange(min=1),
    default=1,
    show_default=True,
    help="Instances the job runs on",
)
@click.option(
    "--hours",
    type=click.FloatRange(min=0, min_open=True),
    default=24.0,
    show_default=True,
    help="How long the job runs, in hours",
)
@click.option(
    "--region",
    "-r",
    "regions",
    multiple=True,
    callback=_aws_region_names,
    help=(
        "A Region to compare (repeatable; default: every deployed Region); the Regions holding "
        "the data are always compared"
    ),
)
@click.option(
    "--wait-days",
    type=click.FloatRange(min=0),
    default=None,
    help=(
        "Days until capacity comes in the Region holding the data, such as when a future-dated "
        "On-Demand Capacity Reservation would start; the other Regions are taken to have "
        "capacity now"
    ),
)
@click.option(
    "--capacity-blocks",
    is_flag=True,
    help=(
        "Read each Region's wait and compute price from its earliest Capacity Block for the job "
        "(needs --instance-type of a family EC2 sells as Capacity Blocks)"
    ),
)
@click.option(
    "--delay-cost-per-day",
    type=click.FloatRange(min=0),
    default=0.0,
    show_default=True,
    help="What a day's delay to the job costs you, in USD",
)
@click.option(
    "--copy-days",
    type=click.FloatRange(min=0),
    default=0.0,
    show_default=True,
    help="How long copying the data to another Region takes; a move starts once it ends",
)
@click.option(
    "--after-job",
    type=click.Choice(AFTER_JOB_CHOICES),
    default=AFTER_JOB_KEEP,
    show_default=True,
    help=(
        "What happens to the data after the job: keep (it stays in S3 Standard, so waiting "
        "costs no storage), archive (to S3 Glacier Deep Archive) or delete; with archive or "
        "delete, every day of waiting costs the S3 Standard storage it holds"
    ),
)
@pass_config
def stay_or_move(
    config: Any,
    data_uris: tuple[str, ...],
    dataset_names: tuple[str, ...],
    data_size_gb: float | None,
    instance_type: str | None,
    instance_count: int,
    hours: float,
    regions: tuple[str, ...],
    wait_days: float | None,
    capacity_blocks: bool,
    delay_cost_per_day: float,
    copy_days: float,
    after_job: str,
) -> None:
    """Compare waiting for capacity where a job's data is with moving the data.

    Prices running the job in the Region holding its input data, once
    capacity comes there, against copying the data to each other Region
    compared and running there now: the transfer (the AWS Price List's
    inter-Region rate) and the copy's S3 Standard storage for the job, the
    instances' On-Demand price for --hours, and the wait, each day of which
    costs --delay-cost-per-day plus, with --after-job archive or delete, the
    storage it holds.

    For each other Region it prints the break-even wait: how long capacity
    where the data is can take before moving costs less. With the wait
    there (--wait-days, or --capacity-blocks, which reads every Region's
    wait and price from its earliest Capacity Block), it recommends the
    cheaper option. What cannot be read is reported, not guessed.

    \b
    Examples:
        gco capacity stay-or-move --data s3://my-training-data/tokens/ -i p5.48xlarge
        gco capacity stay-or-move --dataset imagenet --data-size-gb 150000 --wait-days 12
        gco capacity stay-or-move --data s3://my-data/ -i p5 --instance-count 4 --hours 72 \\
            --capacity-blocks --delay-cost-per-day 500
        gco capacity stay-or-move --data s3://my-raw-data/ --after-job archive --wait-days 20
    """
    from ..capacity.data_locality import TransferPriceList
    from ..capacity.stay_or_move import (
        StoragePriceList,
        data_regions,
        plan_stay_or_move,
        report_lines,
        search_capacity_blocks,
    )

    if not (data_uris or dataset_names):
        raise click.UsageError("Name the job's input data with --data or --dataset")
    if capacity_blocks and wait_days is not None:
        raise click.UsageError(
            "--capacity-blocks reads the waits: pass it or --wait-days, not both"
        )
    if capacity_blocks and not instance_type:
        raise click.UsageError("--capacity-blocks needs --instance-type to name the blocks")

    formatter = get_output_formatter(config)
    try:
        inputs = data_inputs(config, data_uris, dataset_names, data_size_gb)
        compared = list(regions) or _default_capacity_regions(config)
        checker = get_capacity_checker(config) if instance_type else None
        search = None
        if checker is not None and capacity_blocks:
            searched = list(dict.fromkeys([*data_regions(inputs), *compared]))
            search = search_capacity_blocks(
                checker.find_capacity_blocks,
                str(instance_type),
                searched,
                instance_count=instance_count,
                hours=hours,
            )
        plan = plan_stay_or_move(
            inputs,
            compared,
            instance_type=instance_type,
            instance_count=instance_count,
            hours=hours,
            wait_days=wait_days,
            block_search=search,
            delay_per_day=delay_cost_per_day,
            copy_days=copy_days,
            after_job=after_job,
            transfer_prices=TransferPriceList(),
            storage_prices=StoragePriceList(),
            hourly_price=None if checker is None else checker.get_on_demand_price,
        )
    except GCOError:
        raise
    except ValueError as e:
        raise GCOError(str(e)) from e
    except Exception as e:
        raise GCOError(f"Failed to compare staying and moving: {e}") from e

    if config.output_format == "table":
        print("\n".join(report_lines(plan)))
    else:
        formatter.print(plan.to_dict())


def _print_reservation_errors(errors: list[dict[str, Any]]) -> None:
    """Name the Regions whose reservation listing EC2 refused."""
    if errors:
        print()
        print(
            f"  ⚠  EC2 refused the reservation lookup in {len(errors)} Region(s); "
            "their reservations are missing:"
        )
        for error in errors:
            print(f"     {error['region']}: {error['error_code']}: {error['error']}")


@capacity.command("reservations")
@click.option(
    "--instance-type", "-i", callback=_canonical_instance_types, help="Filter by instance type"
)
@click.option("--region", "-r", help="Specific region (default: all deployed regions)")
@pass_config
def list_reservations(config: Any, instance_type: Any, region: Any) -> None:
    """List On-Demand Capacity Reservations (ODCRs) across regions.

    Shows all active capacity reservations with utilization details.

    \b
    Examples:
        gco capacity reservations
        gco capacity reservations -i p5.48xlarge
        gco capacity reservations -r us-east-1
    """
    formatter = get_output_formatter(config)
    checker = get_capacity_checker(config)

    try:
        if region:
            reservations = checker.list_capacity_reservations(region, instance_type=instance_type)
            result: dict[str, Any] = {
                "regions_checked": [region],
                "total_reservations": len(reservations),
                "total_reserved_instances": sum(r["total_instances"] for r in reservations),
                "total_available_instances": sum(r["available_instances"] for r in reservations),
                "reservations": reservations,
                "errors": [],
            }
        else:
            result = checker.list_all_reservations(instance_type=instance_type)

        if config.output_format != "table":
            formatter.print(result)
            return

        reservations = result["reservations"]
        if not reservations:
            _print_reservation_errors(result.get("errors") or [])
            formatter.print_info("No active capacity reservations found")
            return

        print(f"\n  Capacity Reservations ({len(reservations)} found)")
        print("  " + "-" * 90)
        print(
            f"  {'INSTANCE TYPE':<18} {'REGION':<15} {'AZ':<18} "
            f"{'TOTAL':>5} {'AVAIL':>5} {'USED%':>6} {'MATCH CRITERIA'}"
        )
        print("  " + "-" * 90)
        for r in reservations:
            print(
                f"  {r['instance_type']:<18} {r['region']:<15} "
                f"{r['availability_zone']:<18} {r['total_instances']:>5} "
                f"{r['available_instances']:>5} {r['utilization_pct']:>5.1f}% "
                f"{r.get('instance_match_criteria', 'open')}"
            )

        print()
        print(
            f"  Total: {result['total_reserved_instances']} reserved, "
            f"{result['total_available_instances']} available"
        )
        _print_reservation_errors(result.get("errors") or [])
        print()

    except Exception as e:
        raise GCOError(f"Failed to list reservations: {e}") from e


@capacity.command("reservation-check")
@click.option(
    "--instance-type",
    "-i",
    required=True,
    callback=_canonical_instance_types,
    help="Instance type or alias to check (e.g. p5)",
)
@click.option(
    "--region",
    "-r",
    "regions",
    multiple=True,
    help="Region(s) to check; repeatable (default: all deployed regions)",
)
@click.option("--count", "-c", default=1, help="Minimum instances needed in one region")
@click.option(
    "--include-blocks/--no-blocks",
    default=True,
    help="Include Capacity Block offerings (default: yes)",
)
@click.option(
    "--block-duration",
    default=24,
    type=int,
    help="Capacity Block duration in hours (default: 24)",
)
@click.option(
    "--block-duration-days",
    default=None,
    type=int,
    help="Capacity Block duration in days (overrides --block-duration)",
)
@click.option(
    "--earliest-start",
    default=None,
    help="Earliest block start date (YYYY-MM-DD or ISO datetime)",
)
@click.option(
    "--latest-start",
    default=None,
    help="Latest block start date (YYYY-MM-DD or ISO datetime); a date means the whole of that day",
)
@pass_config
def reservation_check(
    config: Any,
    instance_type: Any,
    regions: Any,
    count: Any,
    include_blocks: Any,
    block_duration: Any,
    block_duration_days: Any,
    earliest_start: Any,
    latest_start: Any,
) -> None:
    """Check reservation availability and Capacity Block offerings.

    Checks both existing ODCRs and purchasable Capacity Blocks for ML
    workloads. Capacity Blocks provide guaranteed GPU capacity for a
    fixed duration at a known price. Pass --region more than once to check
    several regions in parallel, and use --earliest-start/--latest-start to
    bound when the block may begin. For a full duration-range sweep across
    many regions, use 'gco capacity find-blocks'.

    \b
    Examples:
        gco capacity reservation-check -i p5.48xlarge
        gco capacity reservation-check -i p4d.24xlarge -c 2 --block-duration 48
        gco capacity reservation-check -i g5.48xlarge -r us-east-1 --no-blocks
        gco capacity reservation-check -i p5.48xlarge -r us-east-1 -r us-west-2 \\
            --block-duration-days 14 --earliest-start 2026-07-01
    """
    formatter = get_output_formatter(config)
    checker = get_capacity_checker(config)

    try:
        formatter.print_info(
            f"Checking reservations for {instance_type} "
            f"(min {count} instance{'s' if count > 1 else ''})..."
        )

        result = checker.check_reservation_availability(
            instance_type=instance_type,
            regions=list(regions) or None,
            min_count=count,
            include_capacity_blocks=include_blocks,
            block_duration_hours=block_duration,
            block_duration_days=block_duration_days,
            earliest_start=earliest_start,
            latest_start=latest_start,
        )

        if config.output_format != "table":
            formatter.print(result)
            return

        # ODCR section
        odcr = result["odcr"]
        print(f"\n  On-Demand Capacity Reservations for {instance_type}")
        print("  " + "-" * 60)
        if odcr["reservations"]:
            for r in odcr["reservations"]:
                print(
                    f"  ✓ {r['availability_zone']}: "
                    f"{r['available_instances']}/{r['total_instances']} available "
                    f"({r['reservation_id']})"
                )
            print(
                f"\n  Total: {odcr['total_available_instances']} available "
                f"of {odcr['total_reserved_instances']} reserved"
            )
            # --count is met per Region, so show each Region's share.
            by_region = odcr.get("by_region") or []
            if len(by_region) > 1:
                for row in by_region:
                    print(
                        f"    {row['region']}: {row['available_instances']} available "
                        f"of {row['reserved_instances']} reserved"
                    )
        else:
            print("  No active ODCRs found for this instance type")
        _print_reservation_errors(odcr.get("errors") or [])

        # Capacity Blocks section
        if include_blocks:
            block_section = result["capacity_blocks"]
            duration = block_section.get("duration_hours", block_duration)
            print(f"\n  Capacity Block Offerings ({duration}h)")
            print("  " + "-" * 60)
            if block_section["offerings"]:
                for b in block_section["offerings"]:
                    gpu_hr = b.get("price_per_gpu_hour")
                    gpu_hr_str = f" (${gpu_hr}/GPU-hr)" if gpu_hr is not None else ""
                    start = (b.get("start_date") or "")[:16]
                    print(
                        f"  ✓ {b['availability_zone']}: "
                        f"{b['instance_count']}x {b['duration_hours']}h "
                        f"starting {start} — ${b['upfront_fee']}{gpu_hr_str}"
                    )
            else:
                print("  No Capacity Block offerings available")
            block_errors = block_section.get("errors") or []
            if block_errors:
                print()
                print(
                    f"  ⚠  The Capacity Block search failed in {len(block_errors)} Region(s); "
                    "their offerings are missing:"
                )
                for error in block_errors:
                    print(f"     {error['region']}: {error['error_code']}: {error['error']}")

        # Recommendation
        print()
        print(f"  💡 {result['recommendation']}")
        print()

    except Exception as e:
        raise GCOError(f"Failed to check reservations: {e}") from e


def _print_find_blocks_report(result: dict[str, Any]) -> None:
    """Render a consolidated find-blocks report as a readable table block."""
    itype = result["instance_type"]
    if result.get("requested_instance_type") and result["requested_instance_type"] != itype:
        print(f"\n  Capacity Block search for {result['requested_instance_type']} -> {itype}")
    else:
        print(f"\n  Capacity Block search for {itype}")
    print("  " + "-" * 72)

    window = result.get("date_window", {})
    earliest = (window.get("earliest_start") or "any")[:16]
    latest = (window.get("latest_start") or "any")[:16]
    days = result.get("durations_probed_days") or []
    if days:
        span = f"{min(days):g}-{max(days):g}d" if len(days) > 1 else f"{days[0]:g}d"
    else:
        span = "n/a"
    print(f"  Regions: {', '.join(result.get('regions_checked', []))}")
    print(f"  Durations probed: {span}    Start window: {earliest} .. {latest}")

    if not result.get("valid_instance_type", True):
        print()
        print(f"  ⚠  {result.get('recommendation', 'Invalid instance type.')}")
        print()
        return

    rejected = result.get("rejected_probes") or []
    if rejected:
        # EC2 refused these probes outright; the rows below are only what the
        # accepted probes returned.
        total = len(result.get("regions_checked", [])) * len(
            result.get("durations_probed_hours", [])
        )
        print()
        print(f"  ⚠  EC2 rejected {len(rejected)} of {total} probe(s); their results are missing:")
        for group in group_rejections(rejected):
            print(f"     {group['error_code']}: {group['error']}")
            print(f"       probes: {', '.join(group['probes'])}")

    skipped = result.get("skipped_probes") or []
    if skipped:
        # A Region's durations are asked shortest first; EC2 refusing one
        # stops the longer ones, which it would refuse too.
        not_asked: dict[str, list[float]] = {}
        for probe in skipped:
            hours = int(probe.get("duration_hours") or 0)
            not_asked.setdefault(str(probe.get("region")), []).append(hours / 24)
        print(f"  ℹ  {len(skipped)} longer duration probe(s) not asked after that refusal:")
        for region, skipped_days in sorted(not_asked.items()):
            span = (
                f"{min(skipped_days):g}-{max(skipped_days):g}d"
                if len(skipped_days) > 1
                else f"{skipped_days[0]:g}d"
            )
            print(f"     {region}: {span}")

    offerings = result.get("offerings", [])
    if not offerings:
        print()
        print(f"  {result.get('recommendation', 'No offerings found.')}")
        print()
        return

    print()
    print(f"  {'REGION':<13} {'AZ':<17} {'START':<17} {'DUR':>6} {'UPFRONT':>11} {'$/GPU-hr':>10}")
    print("  " + "-" * 72)
    for b in offerings:
        start = (b.get("start_date") or "")[:16]
        dur = f"{b.get('duration_days') or '?'}d"
        fee = b.get("upfront_fee_usd")
        fee_str = f"${fee:,.0f}" if isinstance(fee, int | float) else "?"
        gpu_hr = b.get("price_per_gpu_hour")
        gpu_hr_str = f"${gpu_hr:,.2f}" if isinstance(gpu_hr, int | float) else "-"
        print(
            f"  {b.get('region') or ''!s:<13} {b.get('availability_zone') or ''!s:<17} "
            f"{start:<17} {dur:>6} {fee_str:>11} {gpu_hr_str:>10}"
        )
    print()
    print(f"  💡 {result['recommendation']}")
    print()


@capacity.command("find-blocks")
@click.option(
    "--instance-type", "-i", required=True, help="GPU instance type or alias (e.g. p6-b200)"
)
@click.option(
    "--region",
    "-r",
    "regions",
    multiple=True,
    help="Region(s) to search; repeatable (default: all deployed regions)",
)
@click.option("--count", "-c", default=1, help="Instances per block")
@click.option("--duration-days", default=None, type=int, help="Single target duration in days")
@click.option("--duration-hours", default=None, type=int, help="Single target duration in hours")
@click.option(
    "--min-duration-days", default=None, type=int, help="Minimum duration (days) for a range search"
)
@click.option(
    "--max-duration-days", default=None, type=int, help="Maximum duration (days) for a range search"
)
@click.option("--min-duration-hours", default=None, type=int, help="Minimum duration (hours)")
@click.option("--max-duration-hours", default=None, type=int, help="Maximum duration (hours)")
@click.option(
    "--earliest-start", default=None, help="Earliest block start (YYYY-MM-DD or ISO datetime)"
)
@click.option(
    "--latest-start",
    default=None,
    help="Latest block start (YYYY-MM-DD or ISO datetime); a date means the whole of that day",
)
@click.option(
    "--find-longest",
    is_flag=True,
    help="Sweep the duration ladder and surface the longest available block",
)
@pass_config
def find_blocks(
    config: Any,
    instance_type: Any,
    regions: Any,
    count: Any,
    duration_days: Any,
    duration_hours: Any,
    min_duration_days: Any,
    max_duration_days: Any,
    min_duration_hours: Any,
    max_duration_hours: Any,
    earliest_start: Any,
    latest_start: Any,
    find_longest: Any,
) -> None:
    """Find Capacity Blocks across regions, durations, and a start-date window.

    One command sweeps every requested region and every valid Capacity Block
    duration in the range, then returns a single consolidated, de-duplicated,
    ranked report with per-hour and per-GPU-hour pricing.

    AWS documents Capacity Block durations in 1-day increments up to 14 days,
    then 7-day increments up to 182 days; a duration range is expanded to those
    discrete values automatically. Regions are searched in parallel, each asking
    its durations shortest first, and once EC2 refuses one the Region's longer
    durations are not asked (in December 2026 it refused every duration over 7
    days). Friendly names are normalized (p6-b200 ->
    p6-b200.48xlarge, p6-b300 -> p6-b300.48xlarge, p7-rubin ->
    p7-rubin.48xlarge); the GB200/GB300 and Vera Rubin UltraServer families
    (P6e-GB200/P6e-GB300, P7-VeraRubin/P7n-VeraRubin) are flagged as not
    standalone.

    \b
    Examples:
        gco capacity find-blocks -i p6-b200.48xlarge \\
            -r us-east-1 -r us-east-2 -r us-west-2 -r eu-west-1 \\
            --min-duration-days 1 --max-duration-days 63 \\
            --earliest-start 2026-07-01 --latest-start 2026-07-10
        gco capacity find-blocks -i p5.48xlarge -r us-east-1 --duration-days 14
        gco capacity find-blocks -i p5.48xlarge -r us-east-1 --find-longest
    """
    formatter = get_output_formatter(config)
    checker = get_capacity_checker(config)

    try:
        result = checker.find_capacity_blocks(
            instance_type,
            regions=list(regions) or None,
            instance_count=count,
            duration_hours=duration_hours,
            duration_days=duration_days,
            min_duration_hours=min_duration_hours,
            min_duration_days=min_duration_days,
            max_duration_hours=max_duration_hours,
            max_duration_days=max_duration_days,
            earliest_start=earliest_start,
            latest_start=latest_start,
            find_longest=find_longest,
        )

        if config.output_format != "table":
            formatter.print(result)
            return

        _print_find_blocks_report(result)

    except Exception as e:
        raise GCOError(f"Failed to find capacity blocks: {e}") from e


def _default_capacity_regions(config: Any) -> list[str]:
    """The deployed regional stacks' Regions, or the configured default Region."""
    from ..aws_client import get_aws_client

    stacks = get_aws_client(config).discover_regional_stacks()
    return list(stacks.keys()) if stacks else [str(config.default_region)]


def _print_training_plan_errors(errors: list[dict[str, Any]]) -> None:
    if errors:
        print()
        print(
            f"  ⚠  SageMaker refused the lookup in {len(errors)} Region(s); their results are missing:"
        )
        for error in errors:
            print(f"     {error['region']}: {error['error_code']}: {error['error']}")


def _print_training_plan_offerings(result: dict[str, Any]) -> None:
    """Render a Training Plan offering search as a readable table block."""
    itype = result["instance_type"]
    requested = result.get("requested_instance_type")
    if requested and requested != itype:
        print(
            f"\n  Training Plan offerings for {result['instance_count']} x {requested} -> {itype}"
        )
    else:
        print(f"\n  Training Plan offerings for {result['instance_count']} x {itype}")
    print("  " + "-" * 78)
    window = result.get("window") or {}
    after = (window.get("start_after") or "any")[:16]
    before = (window.get("end_before") or "any")[:16]
    duration = result.get("duration_hours")
    print(
        f"  Regions: {', '.join(result.get('regions_checked', []))}    Target: {result['target']}"
    )
    print(
        f"  Duration: {f'{duration}h' if duration else 'any'}    "
        f"Start after: {after}    End before: {before}"
    )
    _print_training_plan_errors(result.get("errors") or [])
    offerings = result.get("offerings") or []
    if not offerings:
        print()
        print("  No Training Plan offerings match; widen the window or try another Region.")
        print()
        return
    print()
    print(
        f"  {'REGION':<13} {'AZ':<13} {'START':<17} {'END':<17} {'COUNT':>5} "
        f"{'UPFRONT':>11} {'$/inst-hr':>10}"
    )
    print("  " + "-" * 78)
    for offering in offerings:
        fee = offering.get("upfront_fee_usd")
        fee_str = f"${fee:,.0f}" if isinstance(fee, int | float) else "?"
        rate = offering.get("price_per_instance_hour")
        rate_str = f"${rate:,.2f}" if isinstance(rate, int | float) else "-"
        zones = ",".join(offering.get("availability_zones") or []) or "-"
        print(
            f"  {offering['region']:<13} {zones:<13} {(offering.get('start_time') or '')[:16]:<17} "
            f"{(offering.get('end_time') or '')[:16]:<17} {offering['instance_count']:>5} "
            f"{fee_str:>11} {rate_str:>10}"
        )
        print(f"     offering {offering['offering_id']}")
    print()
    print(
        "  💡 Purchasing a plan is an account commitment: use the console or "
        "'aws sagemaker create-training-plan --training-plan-offering-id <id>', then put the "
        "plan's ARN in hyperpod.instance_groups[].training_plan_arn."
    )
    print()


def _print_training_plans(result: dict[str, Any]) -> None:
    """Render the account's Training Plans as a readable table block."""
    print(f"\n  Training Plans ({result['plans_found']} found)")
    print("  " + "-" * 96)
    print(f"  Regions: {', '.join(result.get('regions_checked', []))}")
    _print_training_plan_errors(result.get("errors") or [])
    plans = result.get("plans") or []
    if not plans:
        print()
        print("  No Training Plans held; 'gco capacity find-training-plans' searches offerings.")
        print()
        return
    print()
    print(
        f"  {'NAME':<24} {'REGION':<13} {'STATUS':<10} {'TYPES':<22} {'TOTAL':>5} {'AVAIL':>5} "
        f"{'START':<17} {'END':<17}"
    )
    print("  " + "-" * 96)
    for plan in plans:
        types = ",".join(plan.get("instance_types") or []) or "-"
        print(
            f"  {plan['name'][:24]:<24} {plan['region']:<13} {plan['status']:<10} {types[:22]:<22} "
            f"{plan['total_instances']:>5} {plan['available_instances']:>5} "
            f"{(plan.get('start_time') or '')[:16]:<17} {(plan.get('end_time') or '')[:16]:<17}"
        )
        print(f"     {plan['arn']}")
    print()
    print(
        f"  Total: {result['total_instances']} reserved, {result['available_instances']} available"
    )
    print()


@capacity.command("find-training-plans")
@click.option(
    "--instance-type",
    "-i",
    required=True,
    help="HyperPod instance type or alias (e.g. ml.p5.48xlarge, p5; the ml. prefix is added when missing)",
)
@click.option(
    "--region",
    "-r",
    "regions",
    multiple=True,
    help="Region(s) to search; repeatable (default: all deployed regions)",
)
@click.option("--count", "-c", default=1, type=int, help="Instances the plan must reserve")
@click.option(
    "--duration-hours",
    default=None,
    type=int,
    help="Plan duration in hours (not with --duration-days)",
)
@click.option(
    "--duration-days",
    default=None,
    type=int,
    help="Plan duration in days (not with --duration-hours)",
)
@click.option("--start-after", default=None, help="Earliest start (YYYY-MM-DD or ISO datetime)")
@click.option(
    "--end-before",
    default=None,
    help="Latest end (YYYY-MM-DD or ISO datetime); a date means the whole of that day",
)
@click.option(
    "--target",
    type=click.Choice(["hyperpod-cluster", "training-job"]),
    default="hyperpod-cluster",
    show_default=True,
    help="What the plan's capacity is for",
)
@pass_config
def find_training_plans(
    config: Any,
    instance_type: Any,
    regions: Any,
    count: Any,
    duration_hours: Any,
    duration_days: Any,
    start_after: Any,
    end_before: Any,
    target: Any,
) -> None:
    """Find SageMaker Training Plan offerings for a HyperPod instance group.

    A Training Plan reserves accelerated instances for a fixed window, the
    SageMaker counterpart of an EC2 Capacity Block. Every requested Region is
    searched in parallel and the offerings are ranked cheapest per
    instance-hour first. Nothing is purchased: buying a plan is a console or
    'aws sagemaker create-training-plan' action, after which its ARN goes in
    hyperpod.instance_groups[].training_plan_arn (see docs/HYPERPOD.md).

    \b
    Examples:
        gco capacity find-training-plans -i ml.p5.48xlarge -c 4 -r us-east-1 --duration-hours 168
        gco capacity find-training-plans -i p5 -r us-east-1 -r us-west-2 --start-after 2026-11-10
    """
    from ..capacity import training_plans

    formatter = get_output_formatter(config)
    if duration_hours is not None and duration_days is not None:
        raise GCOError("Pass --duration-hours or --duration-days, not both")
    hours = (
        duration_hours
        if duration_hours is not None
        else (duration_days * 24 if duration_days is not None else None)
    )
    try:
        result = training_plans.search_offerings(
            instance_type,
            regions=list(regions) or _default_capacity_regions(config),
            instance_count=count,
            duration_hours=hours,
            start_after=start_after,
            end_before=end_before,
            target=target,
        )
    except Exception as exc:
        raise GCOError(f"Failed to find Training Plan offerings: {exc}") from exc
    if config.output_format != "table":
        formatter.print(result)
        return
    _print_training_plan_offerings(result)


@capacity.command("training-plans")
@click.option(
    "--instance-type",
    "-i",
    help="Keep the plans reserving this instance type (an alias or an ml. type)",
)
@click.option(
    "--region",
    "-r",
    "regions",
    multiple=True,
    help="Region(s) to list; repeatable (default: all deployed regions)",
)
@click.option(
    "--status",
    type=click.Choice(["Pending", "Active", "Scheduled", "Expired", "Failed"]),
    default=None,
    help="Keep the plans in this state",
)
@pass_config
def list_training_plans(config: Any, instance_type: Any, regions: Any, status: Any) -> None:
    """List the SageMaker Training Plans the account holds.

    Shows each plan's state, reserved instance types and zones, total and
    available instances, and window, soonest start first. A plan's ARN is
    what hyperpod.instance_groups[].training_plan_arn takes.

    \b
    Examples:
        gco capacity training-plans
        gco capacity training-plans -r us-east-1 --status Active
        gco -o json capacity training-plans -i ml.p5.48xlarge
    """
    from ..capacity import training_plans

    formatter = get_output_formatter(config)
    try:
        result = training_plans.list_plans(
            regions=list(regions) or _default_capacity_regions(config),
            instance_type=instance_type,
            status=status,
        )
    except Exception as exc:
        raise GCOError(f"Failed to list Training Plans: {exc}") from exc
    if config.output_format != "table":
        formatter.print(result)
        return
    _print_training_plans(result)


@capacity.command("runai")
@click.option("--cluster", help="Only this Run:ai cluster (name or ID)")
@click.option("--node-pool", help="Only this node pool")
@click.option(
    "--gpu-count",
    type=click.IntRange(min=1),
    help="Mark which node pools have this many whole GPUs free (fits_gpu_count)",
)
@click.option(
    "--project",
    help=(
        "Report this Run:ai project's quota headroom on each node pool "
        "(project_headroom_gpus, plus within_project_quota with --gpu-count)"
    ),
)
@click.option(
    "--page-size",
    type=click.IntRange(1, 500),
    default=500,
    show_default=True,
    help="Items per request on the paged list routes (the API's maximum is 500)",
)
@pass_config
def runai_capacity(
    config: Any,
    cluster: Any,
    node_pool: Any,
    gpu_count: Any,
    project: Any,
    page_size: Any,
) -> None:
    """Read GPU capacity from an NVIDIA Run:ai control plane (read-only).

    Reports every Run:ai cluster and node pool the access key can see: total,
    allocated and free GPUs, the whole GPUs a new workload could be given, the
    GPU models with the EC2 families that carry them, and each project's quota
    headroom. Nothing is submitted to Run:ai, and the rows stay outside the AWS
    Region ranking ('recommend-region'), which they carry no Region or price for.

    Configure it with GCO_RUNAI_URL, GCO_RUNAI_CLIENT_ID and
    GCO_RUNAI_CLIENT_SECRET, plus GCO_RUNAI_CA_FILE when the control plane's
    certificate is signed by a private CA (see docs/RUNAI.md). Requires NVIDIA
    Run:ai 2.24 or later.

    \b
    Examples:
        gco capacity runai
        gco capacity runai --gpu-count 4 --project team-a
        gco --output json capacity runai --cluster prod --node-pool h100
    """
    from ..capacity import runai

    formatter = get_output_formatter(config)
    try:
        settings = runai.RunAISettings.from_env()
        report = runai.read_capacity(
            settings,
            runai.Request(
                cluster=cluster, node_pool=node_pool, gpu_count=gpu_count, project=project
            ),
            page_size=page_size,
        )
    except runai.RunAIError as exc:
        raise GCOError(f"Run:ai capacity: {exc}") from exc
    if config.output_format != "table":
        formatter.print(report)
        return
    print(runai.render_table(report))


@capacity.command("providers")
@pass_config
def capacity_providers(config: Any) -> None:
    """List the capacity providers 'gco capacity provider' can run.

    A capacity provider is a read-only capacity source. The built-in runai
    reads an NVIDIA Run:ai control plane, and an installed Python package can
    add others through the gco.capacity_providers entry-point group. Listing
    imports none of them, so a package's provider is described by the
    package's summary. A package's provider that takes a built-in name is
    shadowed and ignored, a name two packages register runs for neither
    (duplicate), and a name that is not lowercase letters and digits with
    single hyphens between them is ignored (invalid-name); stderr says why
    for each one ignored.

    \b
    Examples:
        gco capacity providers
        gco --output json capacity providers
    """
    from ..capacity.providers import registry

    formatter = get_output_formatter(config)
    discovery = registry.discover()
    formatter.print(
        [entry.to_dict() for entry in discovery.entries],
        columns=["name", "source", "status", "description"],
    )
    for warning in discovery.warnings():
        formatter.print_warning(warning)


def _provider_options(
    ctx: click.Context, param: click.Parameter, values: tuple[str, ...]
) -> dict[str, str]:
    """Parse repeatable ``--option KEY=VALUE`` pairs.

    A pair without ``=`` or without a key, and a key given twice, are refused
    before the provider runs. The value may be empty and may contain ``=``.
    """
    options: dict[str, str] = {}
    for value in values:
        key, separator, item = value.partition("=")
        if not separator or not key:
            raise click.BadParameter(f"{value!r} is not KEY=VALUE", ctx=ctx, param=param)
        if key in options:
            raise click.BadParameter(f"{key!r} is given twice", ctx=ctx, param=param)
        options[key] = item
    return options


@capacity.command("provider")
@click.argument("name")
@click.option(
    "--option",
    "options",
    multiple=True,
    metavar="KEY=VALUE",
    callback=_provider_options,
    help="An option for the provider, as KEY=VALUE; each provider documents its own",
)
@pass_config
def capacity_provider(config: Any, name: str, options: dict[str, str]) -> None:
    """Read capacity from one capacity provider (read-only).

    Runs provider NAME ('gco capacity providers' lists them) once and prints
    its rows as a table, or its whole report with --output json; its warnings
    go to stderr. The rows are observations: nothing is submitted, and they
    are not part of the AWS Region ranking ('recommend-region'). A package's
    provider runs inside this process, with access to its environment and
    credentials, so install only providers you trust.

    The built-in runai reads the control plane 'gco capacity runai' reads,
    configured the same way (the GCO_RUNAI_* variables); its options are
    cluster, node-pool, gpu-count, project and page-size, that command's flags.

    \b
    Examples:
        gco capacity provider runai
        gco capacity provider runai --option gpu-count=4 --option project=team-a
        gco --output json capacity provider runai --option node-pool=h100
    """
    from ..capacity.providers import ProviderError, registry, render_table

    formatter = get_output_formatter(config)
    try:
        result = registry.run(name, options)
    except ProviderError as exc:
        raise GCOError(str(exc)) from exc
    if config.output_format == "table":
        heading = f"Capacity provider {name} ({result.entry.source}): {result.description}"
        print(render_table(result.report, heading))
    else:
        formatter.print(result.to_dict())
    for warning in result.report.warnings:
        formatter.print_warning(warning)


@capacity.command("reserve")
@click.option(
    "--offering-id",
    "-o",
    required=True,
    help="Capacity Block offering ID (cb-xxx) from reservation-check",
)
@click.option("--region", "-r", required=True, help="AWS region where the offering exists")
@click.option(
    "--dry-run",
    is_flag=True,
    help=(
        "Check the request and your permission without purchasing (no cost). "
        "EC2 does not verify the offering exists until the real purchase."
    ),
)
@click.option("--yes", "-y", is_flag=True, help=_CONFIRMATION_HELP)
@pass_config
def reserve_capacity(config: Any, offering_id: Any, region: Any, dry_run: Any, yes: Any) -> None:
    """Purchase a Capacity Block offering by its ID.

    Use 'gco capacity find-blocks' or 'gco capacity reservation-check' first to
    find available offerings and their IDs, then purchase with this command.

    ⚠️  WARNING: This command purchases capacity and incurs charges.
    It asks for confirmation first; pass --yes in scripts. Use --dry-run to
    check the request and your permission first. EC2's dry run does not look
    the offering up, so it cannot tell you whether the offering still exists;
    only the purchase itself does.

    \b
    Examples:
        # First, find offerings:
        gco capacity find-blocks -i p4d.24xlarge -r us-east-1

    \b
        # Check the request and your permission without purchasing:
        gco capacity reserve -o cb-0123456789abcdef0 -r us-east-1 --dry-run

    \b
        # Purchase (asks for confirmation; -y skips the prompt):
        gco capacity reserve -o cb-0123456789abcdef0 -r us-east-1
    """
    _confirm_charges(
        f"Purchase Capacity Block {offering_id} in {region}? "
        "You are charged for the block's whole term.",
        yes=yes,
        dry_run=dry_run,
    )
    formatter = get_output_formatter(config)
    checker = get_capacity_checker(config)

    try:
        if dry_run:
            formatter.print_info(f"Dry run: validating offering {offering_id} in {region}...")
        else:
            formatter.print_info(f"Purchasing Capacity Block {offering_id} in {region}...")

        result = checker.purchase_capacity_block(
            offering_id=offering_id,
            region=region,
            dry_run=dry_run,
        )

        if config.output_format != "table":
            formatter.print(result)
        elif result["success"]:
            if dry_run:
                print()
                print(
                    "  ✓ Dry run passed — the request is well-formed and you are authorized to purchase"
                )
                print(f"  Offering: {offering_id}")
                print(f"  Region:   {region}")
                print()
                print(
                    "  EC2's dry run does not check that the offering exists or is still for sale;"
                )
                print(
                    "  only the purchase does. Use an ID from a recent find-blocks or reservation-check."
                )
                print()
                print("  To purchase, run without --dry-run:")
                print(f"    gco capacity reserve -o {offering_id} -r {region}")
                print()
            else:
                print()
                print("  ✓ Capacity Block purchased successfully")
                print(f"  Reservation ID: {result['reservation_id']}")
                print(f"  Instance Type:  {result['instance_type']}")
                print(f"  AZ:             {result['availability_zone']}")
                print(f"  Instances:      {result['total_instances']}")
                print(f"  Start:          {result.get('start_date', 'N/A')}")
                print(f"  End:            {result.get('end_date', 'N/A')}")
                print()
                print("  To create a NodePool for this Capacity Block:")
                print(
                    f"    gco nodepools create-capacity-block -n my-pool -r {region} "
                    f"-c {result['reservation_id']} -i {result['instance_type']}"
                )
                print()
        if not result["success"]:
            # JSON/YAML mode already printed the failure document; the exit
            # status must say it failed there too, not only in table mode.
            raise GCOError(
                f"Failed: {result.get('error_code', 'Unknown')}: {result.get('error', '')}"
            )

    except GCOError:
        raise
    except Exception as e:
        raise GCOError(f"Failed to reserve capacity: {e}") from e


def _print_find_reservations_report(result: dict[str, Any]) -> None:
    """Render a consolidated find-reservations report as a readable table block."""
    itype = result.get("instance_type") or "any instance type"
    req = result.get("requested_instance_type")
    if req and req != itype:
        print(f"\n  ODCR search for {req} -> {itype}")
    else:
        print(f"\n  ODCR search for {itype}")
    print("  " + "-" * 78)
    print(f"  Regions: {', '.join(result.get('regions_checked', []))}")
    _print_reservation_errors(result.get("errors") or [])

    if req and not result.get("valid_instance_type", True):
        print()
        print(f"  ⚠  {result.get('recommendation', 'Invalid instance type.')}")
        print()
        return

    reservations = result.get("reservations", [])
    if not reservations:
        print()
        print(f"  {result.get('recommendation', 'No reservations found.')}")
        print()
        return

    print()
    print(
        f"  {'INSTANCE TYPE':<18} {'REGION':<13} {'AZ':<17} "
        f"{'AVAIL':>6} {'TOTAL':>6} {'$/GPU-hr':>10}"
    )
    print("  " + "-" * 78)
    for r in reservations:
        gpu_hr = r.get("price_per_gpu_hour")
        gpu_hr_str = f"${gpu_hr:,.2f}" if isinstance(gpu_hr, int | float) else "-"
        print(
            f"  {r.get('instance_type') or ''!s:<18} {r.get('region') or ''!s:<13} "
            f"{r.get('availability_zone') or ''!s:<17} "
            f"{r.get('available_instances', 0):>6} {r.get('total_instances', 0):>6} "
            f"{gpu_hr_str:>10}"
        )
    print()
    print(f"  💡 {result['recommendation']}")
    print()


@capacity.command("find-reservations")
@click.option(
    "--instance-type",
    "-i",
    default=None,
    help="Instance type or alias to filter by (e.g. p6-b200); omit for all types",
)
@click.option(
    "--region",
    "-r",
    "regions",
    multiple=True,
    help="Region(s) to search; repeatable (default: all deployed regions)",
)
@click.option(
    "--count",
    "-c",
    default=1,
    help="Minimum available instances in one region to consider the search satisfied",
)
@click.option(
    "--state",
    default="active",
    help="Reservation state filter (default: active; use 'all' for any state)",
)
@click.option(
    "--pricing/--no-pricing",
    default=True,
    help="Enrich reservations with On-Demand pricing (default: yes)",
)
@pass_config
def find_reservations(
    config: Any,
    instance_type: Any,
    regions: Any,
    count: Any,
    state: Any,
    pricing: Any,
) -> None:
    """Find existing ODCRs across regions in one parallel, ranked report.

    The ODCR counterpart to 'gco capacity find-blocks': it searches every
    requested region in parallel, normalizes friendly instance-type aliases
    (p6-b200 -> p6-b200.48xlarge), enriches each reservation with On-Demand
    pricing, and ranks them most-available-first (then cheapest per-GPU-hour).

    \b
    Examples:
        gco capacity find-reservations -i p5.48xlarge
        gco capacity find-reservations -i p6-b200 -r us-east-1 -r us-west-2
        gco capacity find-reservations --no-pricing
    """
    formatter = get_output_formatter(config)
    checker = get_capacity_checker(config)

    try:
        result = checker.find_capacity_reservations(
            instance_type=instance_type,
            regions=list(regions) or None,
            min_count=count,
            state=None if str(state).lower() == "all" else state,
            include_pricing=pricing,
        )

        if config.output_format != "table":
            formatter.print(result)
            return

        _print_find_reservations_report(result)

    except Exception as e:
        raise GCOError(f"Failed to find reservations: {e}") from e


def _create_reservation_command(
    *,
    instance_type: str,
    region: str,
    availability_zone: str,
    count: int,
    platform: str,
    tenancy: str,
    match_criteria: str,
    end_date: str | None,
    ebs_optimized: bool,
) -> str:
    """The exact ``create-reservation`` command a passed dry run stands for.

    Every option that differs from its default is repeated, so the command the
    hint shows creates the reservation the dry run checked, not a default one
    (the hint used to drop ``--match-criteria``, ``--end-date``, ``--platform``,
    ``--tenancy`` and ``--ebs-optimized``).
    """
    parts = [
        "gco capacity create-reservation",
        f"-i {shlex.quote(instance_type)}",
        f"-r {shlex.quote(region)}",
        f"-z {shlex.quote(availability_zone)}",
        f"-c {int(count)}",
    ]
    if platform != "Linux/UNIX":
        parts.append(f"--platform {shlex.quote(platform)}")
    if tenancy != "default":
        parts.append(f"--tenancy {shlex.quote(tenancy)}")
    if match_criteria != "open":
        parts.append(f"--match-criteria {shlex.quote(match_criteria)}")
    if end_date:
        parts.append(f"--end-date {shlex.quote(str(end_date))}")
    if ebs_optimized:
        parts.append("--ebs-optimized")
    return " ".join(parts)


@capacity.command("create-reservation")
@click.option("--instance-type", "-i", required=True, help="EC2 instance type or alias")
@click.option("--region", "-r", required=True, help="AWS region")
@click.option(
    "--availability-zone", "-z", required=True, help="Target Availability Zone (e.g. us-east-1a)"
)
@click.option("--count", "-c", default=1, help="Number of instances to reserve")
@click.option("--platform", default="Linux/UNIX", help="Instance platform/OS (default: Linux/UNIX)")
@click.option(
    "--tenancy",
    type=click.Choice(["default", "dedicated"]),
    default="default",
    help="Reservation tenancy (default: default)",
)
@click.option(
    "--match-criteria",
    type=click.Choice(["open", "targeted"]),
    default="open",
    help="Instance match criteria (default: open)",
)
@click.option(
    "--end-date",
    default=None,
    help="Optional end date (YYYY-MM-DD or ISO datetime); omit for an unlimited reservation",
)
@click.option("--ebs-optimized", is_flag=True, help="Reserve EBS-optimized capacity")
@click.option(
    "--dry-run",
    is_flag=True,
    help=(
        "Check the request and your permission without creating (no cost). "
        "EC2 does not check capacity or the Availability Zone until the real request."
    ),
)
@click.option("--yes", "-y", is_flag=True, help=_CONFIRMATION_HELP)
@pass_config
def create_reservation(
    config: Any,
    instance_type: Any,
    region: Any,
    availability_zone: Any,
    count: Any,
    platform: Any,
    tenancy: Any,
    match_criteria: Any,
    end_date: Any,
    ebs_optimized: Any,
    dry_run: Any,
    yes: Any,
) -> None:
    """Create a new On-Demand Capacity Reservation (ODCR).

    The ODCR counterpart to 'gco capacity reserve'. Reserves On-Demand capacity
    for an instance type in a specific AZ.

    ⚠️  WARNING: creating a reservation incurs On-Demand charges for the reserved
    capacity whether or not it is used, until the reservation is cancelled.
    It asks for confirmation first; pass --yes in scripts. Use --dry-run to
    check the request and your permission first; EC2's dry run does not check
    capacity or the Availability Zone.

    \b
    Examples:
        gco capacity create-reservation -i p5.48xlarge -r us-east-1 -z us-east-1a -c 2 --dry-run
        gco capacity create-reservation -i p6-b200 -r us-east-1 -z us-east-1a -c 1
        gco capacity create-reservation -i p4d.24xlarge -r us-west-2 -z us-west-2b \\
            --end-date 2026-08-01 --yes
    """
    _confirm_charges(
        f"Create an On-Demand Capacity Reservation for {count}x {instance_type} in "
        f"{availability_zone}? Charges accrue until it is cancelled.",
        yes=yes,
        dry_run=dry_run,
    )
    formatter = get_output_formatter(config)
    checker = get_capacity_checker(config)

    try:
        if dry_run:
            formatter.print_info(
                f"Dry run: validating reservation for {count}x {instance_type} "
                f"in {availability_zone}..."
            )
        else:
            formatter.print_info(
                f"Creating reservation for {count}x {instance_type} in {availability_zone}..."
            )

        result = checker.create_capacity_reservation(
            instance_type=instance_type,
            region=region,
            availability_zone=availability_zone,
            instance_count=count,
            instance_platform=platform,
            tenancy=tenancy,
            instance_match_criteria=match_criteria,
            end_date=end_date,
            ebs_optimized=ebs_optimized,
            dry_run=dry_run,
        )

        if config.output_format != "table":
            formatter.print(result)
        elif result["success"]:
            if dry_run:
                print()
                print(
                    "  ✓ Dry run passed — the request is well-formed and you are authorized to create it"
                )
                print(f"  Instance Type: {result.get('instance_type')}")
                print(f"  AZ:            {result.get('availability_zone')}")
                print(f"  Instances:     {result.get('instance_count')}")
                print()
                print("  EC2's dry run does not check the Availability Zone or whether capacity is")
                print("  available; only the real request does.")
                print()
                print("  To create, run without --dry-run:")
                print(
                    "    "
                    + _create_reservation_command(
                        instance_type=str(result.get("instance_type") or instance_type),
                        region=region,
                        availability_zone=availability_zone,
                        count=count,
                        platform=platform,
                        tenancy=tenancy,
                        match_criteria=match_criteria,
                        end_date=end_date,
                        ebs_optimized=ebs_optimized,
                    )
                )
                print()
            else:
                print()
                print("  ✓ Capacity Reservation created successfully")
                print(f"  Reservation ID: {result['reservation_id']}")
                print(f"  Instance Type:  {result['instance_type']}")
                print(f"  AZ:             {result['availability_zone']}")
                print(f"  Instances:      {result['total_instances']}")
                print(f"  State:          {result.get('state', 'N/A')}")
                print(f"  End:            {result.get('end_date') or 'unlimited'}")
                print()
                print("  To create a NodePool for this reservation:")
                print(
                    f"    gco nodepools create-odcr -n my-pool -r {region} "
                    f"-c {result['reservation_id']} -i {result['instance_type']}"
                )
                print()
        if not result["success"]:
            # JSON/YAML mode already printed the failure document; the exit
            # status must say it failed there too, not only in table mode.
            raise GCOError(
                f"Failed: {result.get('error_code', 'Unknown')}: {result.get('error', '')}"
            )

    except GCOError:
        raise
    except Exception as e:
        raise GCOError(f"Failed to create reservation: {e}") from e


@capacity.command("cancel-reservation")
@click.option(
    "--reservation-id", "-o", required=True, help="Capacity Reservation ID (cr-xxx) to cancel"
)
@click.option("--region", "-r", required=True, help="AWS region where the reservation exists")
@click.option(
    "--dry-run",
    is_flag=True,
    help=(
        "Check your permission without cancelling (no change). "
        "EC2 does not verify the reservation exists until the real request."
    ),
)
@click.option("--yes", "-y", is_flag=True, help=_CONFIRMATION_HELP)
@pass_config
def cancel_reservation(
    config: Any, reservation_id: Any, region: Any, dry_run: Any, yes: Any
) -> None:
    """Cancel an On-Demand Capacity Reservation, releasing its capacity.

    Stops On-Demand charges for the reserved capacity. Only ODCRs can be
    cancelled; a Capacity Block runs for its fixed term. Instances already
    running against the reservation are not terminated — they revert to normal
    On-Demand billing.

    \b
    Examples:
        gco capacity cancel-reservation -o cr-0123456789abcdef0 -r us-east-1 --dry-run
        gco capacity cancel-reservation -o cr-0123456789abcdef0 -r us-east-1 -y
    """
    formatter = get_output_formatter(config)
    checker = get_capacity_checker(config)

    _confirm_request(
        f"Cancel capacity reservation '{reservation_id}' in {region}?",
        yes=yes,
        dry_run=dry_run,
        request="cancelling releases the reserved capacity",
    )

    try:
        if dry_run:
            formatter.print_info(f"Dry run: validating cancellation of {reservation_id}...")
        else:
            formatter.print_info(f"Cancelling capacity reservation {reservation_id}...")

        result = checker.cancel_capacity_reservation(
            reservation_id=reservation_id,
            region=region,
            dry_run=dry_run,
        )

        if config.output_format != "table":
            formatter.print(result)
        elif result["success"]:
            print()
            if dry_run:
                print("  ✓ Dry run passed — you are authorized to cancel reservations")
                print(f"  EC2's dry run did not check that {reservation_id} exists; only the real")
                print("  request does.")
            else:
                print(f"  ✓ {result.get('message', 'Reservation cancelled.')}")
            print()
        if not result["success"]:
            # JSON/YAML mode already printed the failure document; the exit
            # status must say it failed there too, not only in table mode.
            raise GCOError(
                f"Failed: {result.get('error_code', 'Unknown')}: {result.get('error', '')}"
            )

    except GCOError:
        raise
    except Exception as e:
        raise GCOError(f"Failed to cancel reservation: {e}") from e


_HISTORY_DISABLED_HINT = (
    "The historical capacity surface is not enabled. It is an optional add-on to "
    "the global stack: set historical.enabled to true in cdk.json and run "
    "'gco stacks deploy {global_stack}'. See lambda/capacity-poller/README.md."
)


def _history_disabled_hint() -> str:
    """:data:`_HISTORY_DISABLED_HINT` naming this deployment's global stack.

    The stack is ``<project>-global``, from the CLI configuration the root
    ``gco`` group stores on the context (loaded here when there is none).
    """
    from ..config import get_config

    context = click.get_current_context(silent=True)
    config = context.find_object(GCOConfig) if context is not None else None
    return _HISTORY_DISABLED_HINT.format(global_stack=(config or get_config()).global_stack_name)


def _history_disabled(exc: Exception) -> bool:
    """True if exc is a 'table does not exist' error (feature not deployed)."""
    return (
        isinstance(exc, ClientError)
        and exc.response.get("Error", {}).get("Code") == "ResourceNotFoundException"
    )


def _historical_statistics(
    formatter: Any, instance_type: str, region: str
) -> dict[str, Any] | None:
    """Read the 7-day historical summary for ``gco capacity check``.

    Warns on stderr and returns None when the history cannot be read; the
    enrichment is supplementary, so it never fails the command.
    """
    from ..capacity.history import get_capacity_history_store

    try:
        stats: dict[str, Any] = get_capacity_history_store().get_statistics(instance_type, region)
    except Exception as e:  # supplementary to check; never fail the command
        if _history_disabled(e):
            formatter.print_warning(_history_disabled_hint())
        else:
            formatter.print_warning(f"Historical enrichment unavailable: {e}")
        return None
    if stats["sample_count"] == 0:
        formatter.print_warning(
            f"No historical samples for {instance_type} in {region} yet "
            "(the poller records one about every 15 minutes)."
        )
    return stats


def _print_historical_enrichment(formatter: Any, instance_type: str, region: str) -> None:
    """Append a historical capacity summary to ``gco capacity check`` table output."""
    stats = _historical_statistics(formatter, instance_type, region)
    if stats is None or stats["sample_count"] == 0:
        return
    formatter.print_info(f"Historical context (last 7 days, {stats['sample_count']} samples):")
    spot_stats = stats["metrics"].get("spot_score")
    if spot_stats:
        print(
            f"  spot_score p25/p50/p75: "
            f"{spot_stats['p25']}/{spot_stats['p50']}/{spot_stats['p75']} "
            f"(min {spot_stats['min']}, max {spot_stats['max']})"
        )
    price_stats = stats["metrics"].get("spot_price")
    if price_stats:
        print(
            f"  spot_price p25/p50/p75: "
            f"{price_stats['p25']}/{price_stats['p50']}/{price_stats['p75']}"
        )


def _supportability_disabled_hint() -> str:
    """Hint for the optional supportability collector, naming the global stack."""
    from ..config import get_config

    context = click.get_current_context(silent=True)
    config = context.find_object(GCOConfig) if context is not None else None
    stack = (config or get_config()).global_stack_name
    return (
        "Capacity Manager supportability is not enabled. Set "
        "historical.enabled=true and historical.supportability.enabled=true "
        "in cdk.json and redeploy "
        f"'{stack}'. See lambda/capacity-supportability/README.md."
    )


def _supportability_document(
    instance_type: str,
    region: str,
    *,
    amount: int = 1,
    market: str = "on-demand",
    history: bool = False,
    hours: int = 168,
) -> dict[str, Any]:
    """Read one supportability document.

    Never prints: callers warn once through :func:`_supportability_notice`.
    The deployment's ``historical.supportability.enabled`` setting wins over
    the table's existence; a missing table is the fallback for a CLI that has
    no cdk.json.  Any other AWS failure raises for the caller to report.
    """
    from ..capacity.supportability import disabled_document, get_capacity_supportability_store
    from ..config import load_cdk_supportability_enabled

    enabled = load_cdk_supportability_enabled()
    if enabled is False:
        return disabled_document(
            instance_type, region, amount, market=market, message=_supportability_disabled_hint()
        )
    try:
        store = get_capacity_supportability_store()
        document = store.current_document(
            instance_type, region, amount, market=market, enabled=enabled
        )
        if history:
            document["history"] = store.history_summary(
                instance_type, region, market=market, hours_back=hours
            )
    except ClientError as e:
        if not _history_disabled(e):
            raise
        return disabled_document(
            instance_type, region, amount, market=market, message=_supportability_disabled_hint()
        )
    return document


def _supportability_enrichment(formatter: Any, instance_type: str, region: str) -> dict[str, Any]:
    """The supportability document for ``gco capacity check``.

    The enrichment is supplementary, so an AWS failure is reported on stderr and
    answered with the ``read_unavailable`` document instead of failing the check.
    """
    from ..capacity.supportability import unavailable_document

    try:
        return _supportability_document(instance_type, region)
    except (BotoCoreError, ClientError) as e:
        formatter.print_warning(f"Supportability enrichment unavailable: {e}")
        return unavailable_document(instance_type, region, 1)


def _supportability_notice(document: Mapping[str, Any]) -> str | None:
    """The one stderr warning a disabled or unreadable document warrants."""
    if document.get("state") in {"disabled", "read_unavailable"}:
        return str(document.get("message") or _supportability_disabled_hint())
    return None


def _supportability_state_lines(document: Mapping[str, Any]) -> list[str]:
    """Plain-text reason lines for every state without a best-AZ line.

    An observed document with no best observed AZ (all scores unsupported,
    unknown, or missing) still reports its state.  The Calls line needs both
    the plan and the cap, so an older status item cannot render ``cap None``.
    """
    state = document.get("state", "not_collected")
    coverage = document.get("coverage") or {}
    if state == "observed" and coverage.get("best_observed_az"):
        return []
    collector = document.get("collector") or {}
    lines = [f"Supportability state: {state}"]
    if collector.get("reason"):
        lines.append(f"Collector reason: {collector['reason']}")
    if collector.get("discovery_errors"):
        failed = ", ".join(
            f"{name} ({code})" for name, code in sorted(collector["discovery_errors"].items())
        )
        lines.append(f"Region discovery failed: {failed}")
    if (
        collector.get("planned_calls") is not None
        and collector.get("max_calls_per_hour") is not None
        and collector.get("calls_last_hour") is not None
    ):
        lines.append(
            "Calls: planned "
            f"{collector['planned_calls']}, cap {collector['max_calls_per_hour']} per hour, "
            f"trailing-hour ledger {collector.get('calls_last_hour')}"
        )
    if document.get("configured_amounts"):
        lines.append(f"Collected amounts: {document['configured_amounts']}")
    if document.get("remediation"):
        lines.append(str(document["remediation"]))
    return lines


def _print_supportability_enrichment(formatter: Any, instance_type: str, region: str) -> None:
    """Append a compact supportability summary to table output."""
    document = _supportability_enrichment(formatter, instance_type, region)
    if document.get("state") == "read_unavailable":
        return
    notice = _supportability_notice(document)
    if notice:
        formatter.print_warning(notice)
        return
    coverage = document.get("coverage", {})
    best = coverage.get("best_observed_az")
    if document.get("state") in {"observed", "stale"} and best:
        formatter.print_info(
            f"Supportability (amount {document['amount']}): best observed AZ "
            f"{best} = {coverage.get('best_observed_score')} "
            f"(snapshot {document.get('snapshot_id')}, stale={document.get('stale', False)})"
        )
    else:
        for line in _supportability_state_lines(document):
            formatter.print_info(line)


@capacity.command("supportability")
@click.option(
    "--instance-type",
    "-i",
    required=True,
    callback=_canonical_instance_types,
    help="EC2 instance type or alias (e.g. p5)",
)
@click.option("--region", "-r", required=True, help="AWS region")
@click.option(
    "--amount",
    default=1,
    type=click.IntRange(min=1),
    show_default=True,
    help="Exact instance count",
)
@click.option(
    "--market",
    type=click.Choice(["on-demand"]),
    default="on-demand",
    show_default=True,
    help="Capacity market",
)
@click.option("--history", is_flag=True, help="Include observed score distribution/transitions")
@click.option(
    "--hours",
    "-H",
    default=168,
    type=click.IntRange(min=1),
    show_default=True,
    help="History window in hours",
)
@pass_config
def supportability(
    config: Any,
    instance_type: Any,
    region: Any,
    amount: Any,
    market: Any,
    history: Any,
    hours: Any,
) -> None:
    """Show exact-amount EC2 Capacity Manager supportability for one type/AZ set.

    This is a display-only read of the optional collector's snapshots. It never
    calls Capacity Manager and never substitutes a nearest amount.
    """
    formatter = get_output_formatter(config)
    try:
        document = _supportability_document(
            instance_type,
            region,
            amount=amount,
            market=market,
            history=history,
            hours=hours,
        )
    except (BotoCoreError, ClientError) as e:
        raise GCOError(f"Failed to read Capacity Manager supportability: {e}") from e
    notice = _supportability_notice(document)
    if notice:
        _print_no_result(config, formatter, notice, document)
        return
    if config.output_format != "table":
        formatter.print(document)
        return

    rows = []
    for az_id, state in sorted(document.get("scores", {}).items()):
        rows.append(
            {
                "az_id": az_id,
                "state": state.get("state"),
                "score": state.get("score", state.get("raw_service_value", "")),
                "amount": document["amount"],
                "observed_at": document.get("observed_at", ""),
                "stale": document.get("stale", False),
            }
        )
    if rows:
        print(
            formatter.format(
                rows,
                columns=["az_id", "state", "score", "amount", "observed_at", "stale"],
            )
        )
    for line in _supportability_state_lines(document):
        formatter.print_info(line)
    summary = document.get("history")
    if history and summary:
        formatter.print_info(
            f"{summary['observation_count']} observations in the last {hours}h; "
            f"{len(summary['transitions'])} transitions"
        )
        for transition in summary["transitions"][-10:]:
            print(
                f"  {transition['observed_at']} {transition['az_id']}: "
                f"{transition['from']} -> {transition['to']}"
            )
    formatter.print_info(document["note"])


def _format_patterns_grid(patterns: dict[str, Any]) -> str:
    """Render a day-of-week x hour heatmap of average scores."""
    from ..capacity.history import DAY_NAMES

    grid = patterns.get("patterns", {})
    metric = patterns.get("metric", "spot_score")
    lines = [f"Average {metric} by day-of-week and hour (UTC)"]
    header = "Day".ljust(10) + "".join(f"{hour:>5}" for hour in range(24))
    lines.append(header)
    lines.append("-" * len(header))
    for day in DAY_NAMES:
        hours = grid.get(day, {})
        row = day[:9].ljust(10)
        for hour in range(24):
            cell = hours.get(hour) or hours.get(str(hour))
            row += f"{cell['avg']:>5.1f}" if cell else f"{'.':>5}"
        lines.append(row)
    best = patterns.get("best_windows", [])[:3]
    if best:
        lines.append("")
        lines.append("Best windows:")
        for window in best:
            lines.append(
                f"- {window['day']} {window['hour']:02d}:00 UTC "
                f"avg={window['avg']} (n={window['count']})"
            )
    return "\n".join(lines)


@capacity.group("history")
def history() -> None:
    """Query the historical capacity surface (requires historical.enabled)."""


@history.command("show")
@click.option(
    "--instance-type",
    "-i",
    required=True,
    callback=_canonical_instance_types,
    help="EC2 instance type or alias (e.g. p5)",
)
@click.option("--region", "-r", required=True, help="AWS region")
@click.option("--hours", "-H", default=168, help="Hours of history (default 168 = 7 days)")
@pass_config
def history_show(config: Any, instance_type: Any, region: Any, hours: Any) -> None:
    """Show the capacity time-series for an instance type in a region."""
    from ..capacity.history import get_capacity_history_store

    formatter = get_output_formatter(config)
    try:
        trend = get_capacity_history_store().get_trend(instance_type, region, hours)
        if not trend:
            _print_no_result(
                config,
                formatter,
                f"No historical samples for {instance_type} in {region} in the last {hours}h yet (the poller records one about every 15 minutes).",
                [],
            )
            return
        # Columns derive from the store's exported metric registry so a new
        # metric (e.g. another SPS target capacity) appears here without a
        # hand-maintained literal drifting out of date.
        formatter.print(trend, columns=["timestamp", *METRIC_FIELDS])
    except Exception as e:
        if _history_disabled(e):
            _print_no_result(
                config, formatter, _history_disabled_hint(), _history_disabled_document()
            )
            return
        raise GCOError(f"Failed to load capacity history: {e}") from e


@history.command("stats")
@click.option(
    "--instance-type",
    "-i",
    required=True,
    callback=_canonical_instance_types,
    help="EC2 instance type or alias (e.g. p5)",
)
@click.option("--region", "-r", required=True, help="AWS region")
@click.option("--hours", "-H", default=168, help="Hours of history (default 168 = 7 days)")
@pass_config
def history_stats(config: Any, instance_type: Any, region: Any, hours: Any) -> None:
    """Show a statistical summary (p25/p50/p75/min/max/stddev) per metric."""
    from ..capacity.history import get_capacity_history_store

    formatter = get_output_formatter(config)
    try:
        stats = get_capacity_history_store().get_statistics(instance_type, region, hours)
        if stats["sample_count"] == 0:
            _print_no_result(
                config,
                formatter,
                f"No historical samples for {instance_type} in {region} in the last {hours}h yet (the poller records one about every 15 minutes).",
                stats,
            )
            return
        if config.output_format == "table":
            rows = [{"metric": name, **values} for name, values in stats["metrics"].items()]
            print(
                formatter.format(
                    rows,
                    columns=[
                        "metric",
                        "count",
                        "min",
                        "p25",
                        "p50",
                        "p75",
                        "max",
                        "mean",
                        "stddev",
                    ],
                )
            )
        else:
            formatter.print(stats)
    except Exception as e:
        if _history_disabled(e):
            _print_no_result(
                config, formatter, _history_disabled_hint(), _history_disabled_document()
            )
            return
        raise GCOError(f"Failed to compute capacity statistics: {e}") from e


@history.command("patterns")
@click.option(
    "--instance-type",
    "-i",
    required=True,
    callback=_canonical_instance_types,
    help="EC2 instance type or alias (e.g. p5)",
)
@click.option("--region", "-r", required=True, help="AWS region")
@click.option("--hours", "-H", default=168, help="Hours of history (default 168 = 7 days)")
@click.option(
    "--metric",
    "-m",
    # Accepted values derive from the store's exported metric registry, so the
    # multi-capacity SPS fields (and any future metric) are selectable without
    # updating a literal here.
    type=click.Choice(METRIC_FIELDS),
    default="spot_score",
    show_default=True,
    help="Metric to aggregate into the day/hour grid",
)
@pass_config
def history_patterns(config: Any, instance_type: Any, region: Any, hours: Any, metric: Any) -> None:
    """Show a day/hour heatmap grid of a metric's averages (default spot_score)."""
    from ..capacity.history import get_capacity_history_store

    formatter = get_output_formatter(config)
    try:
        patterns = get_capacity_history_store().get_temporal_patterns(
            instance_type, region, hours, metric=metric
        )
        if not patterns["patterns"]:
            _print_no_result(
                config,
                formatter,
                f"No historical samples for {instance_type} in {region} in the last {hours}h yet (the poller records one about every 15 minutes).",
                patterns,
            )
            return
        if config.output_format == "table":
            print(_format_patterns_grid(patterns))
        else:
            formatter.print(patterns)
    except Exception as e:
        if _history_disabled(e):
            _print_no_result(
                config, formatter, _history_disabled_hint(), _history_disabled_document()
            )
            return
        raise GCOError(f"Failed to compute capacity patterns: {e}") from e


def _prediction_to_dict(prediction: Any) -> dict[str, Any]:
    """Serialize a CapacityPredictionResult for non-table output."""
    return {
        "instance_type": prediction.instance_type,
        "region": prediction.region,
        "confidence": prediction.confidence,
        "best_windows": prediction.best_windows,
        "avoid_windows": prediction.avoid_windows,
        "reasoning": prediction.reasoning,
    }


def _print_prediction(prediction: Any, raw: bool) -> None:
    """Render a single capacity-window prediction as a table block."""
    print()
    print(
        f"  Best time to acquire {prediction.instance_type} in {prediction.region} "
        f"(confidence: {prediction.confidence.upper()})"
    )
    print("  " + "-" * 68)
    if prediction.best_windows:
        for window in prediction.best_windows[:5]:
            print(
                f"  + {window.get('day', '?')} {window.get('hour_range', '?')}: "
                f"{window.get('why', '')}"
            )
    else:
        print("  (no clear best window identified)")
    if prediction.avoid_windows:
        print()
        print("  Windows to avoid:")
        for window in prediction.avoid_windows[:5]:
            print(
                f"  - {window.get('day', '?')} {window.get('hour_range', '?')}: "
                f"{window.get('why', '')}"
            )
    if prediction.reasoning:
        print()
        print("  Reasoning:")
        for line in prediction.reasoning.split(". "):
            if line.strip():
                print(f"    {line.strip()}")
    if raw:
        print()
        print(prediction.raw_response)


@capacity.command("predict")
@click.option(
    "--instance-type",
    "-i",
    required=True,
    callback=_canonical_instance_types,
    help="EC2 instance type or alias (e.g. p5)",
)
@click.option("--region", "-r", help="AWS region (omit when using --all-regions)")
@click.option(
    "--all-regions",
    "-a",
    is_flag=True,
    help="Predict across every region that has historical data for the instance type",
)
@click.option(
    "--hours", "-H", default=168, help="Hours of history to analyze (default 168 = 7 days)"
)
@click.option(
    "--model",
    "-m",
    default=None,
    help=(
        "Bedrock model ID to use "
        "(default: cdk.json context.bedrock.capacity_advisor_default_model_id)."
    ),
)
@click.option("--raw", is_flag=True, help="Show the raw AI response")
@pass_config
def predict_capacity(
    config: Any,
    instance_type: Any,
    region: Any,
    all_regions: Any,
    hours: Any,
    model: Any,
    raw: Any,
) -> None:
    """Predict the best time to acquire capacity from historical patterns (Bedrock).

    Combines the historical capacity surface (an optional add-on to the global
    stack) with Amazon Bedrock to recommend the day/hour windows with the best
    spot availability and pricing. Requires historical.enabled and collected
    samples. Pass --all-regions to run the prediction for every region that has
    data for the instance type instead of a single --region.
    """
    from ..capacity import get_bedrock_capacity_advisor

    formatter = get_output_formatter(config)
    if all_regions and region:
        raise GCOError("Pass either --region or --all-regions, not both.")
    if not all_regions and not region:
        raise GCOError("Provide --region <region> or --all-regions.")

    try:
        advisor = get_bedrock_capacity_advisor(config, model_id=model)
        if all_regions:
            predictions = advisor.predict_capacity_windows_all_regions(
                instance_type, hours_back=hours
            )
        else:
            predictions = [advisor.predict_capacity_window(instance_type, region, hours_back=hours)]
    except ValueError as e:
        _print_no_result(
            config,
            formatter,
            str(e),
            []
            if all_regions
            else {"instance_type": instance_type, "region": region, "message": str(e)},
        )
        return
    except Exception as e:
        if _history_disabled(e):
            _print_no_result(
                config, formatter, _history_disabled_hint(), _history_disabled_document()
            )
            return
        if is_bedrock_ftu_form_error(e):
            raise GCOError(BEDROCK_FTU_REMEDIATION) from e
        raise GCOError(f"Failed to predict capacity window: {e}") from e

    if not predictions:
        _print_no_result(
            config,
            formatter,
            f"No usable historical samples for {instance_type} in any region yet.",
            [],
        )
        return

    if config.output_format != "table":
        payload = [_prediction_to_dict(p) for p in predictions]
        formatter.print(payload if all_regions else payload[0])
        return

    if all_regions:
        formatter.print_info(
            f"Predicted acquisition windows for {instance_type} across "
            f"{len(predictions)} region(s) with data:"
        )
    for prediction in predictions:
        _print_prediction(prediction, raw)


@capacity.group("traffic-dial")
@pass_config
def traffic_dial(config: Any) -> None:
    """Inspect and control Global Accelerator traffic dials.

    Each workload region's endpoint group has a TrafficDialPercentage: the
    share of traffic Global Accelerator sends that region relative to optimal
    routing. `show` reads the current dials plus the scheduled controller's
    last decisions; `set` applies a manual dial and records an override the
    controller honors; `clear` removes the override so the controller (when
    enabled in enforce mode) resumes managing the region.
    """


@traffic_dial.command("show")
@pass_config
def traffic_dial_show(config: Any) -> None:
    """Show per-region traffic dials, endpoint health, and overrides."""
    from ..capacity.traffic_dial import TrafficDialError, get_traffic_dial_manager

    formatter = get_output_formatter(config)
    manager = get_traffic_dial_manager(config)
    try:
        statuses = manager.get_status()
        state = manager.read_controller_state()
    except TrafficDialError as e:
        raise GCOError(str(e)) from e
    except Exception as e:
        raise GCOError(f"Failed to read traffic-dial status: {e}") from e

    if config.output_format == "table" and state:
        formatter.print_info(
            f"Controller: {state.get('mode', 'unknown')} mode, "
            f"last run {state.get('timestamp', 'unknown')}"
        )
    formatter.print(
        statuses,
        columns=[
            "region",
            "traffic_dial",
            "endpoint_health",
            "healthy_percent",
            "override",
            "controller_reason",
        ],
    )
    for status in statuses:
        if status.endpoint_health == "no endpoints":
            # An empty endpoint group gets no global traffic at any dial. The
            # region's last convergence never published its Gateway ALB.
            formatter.print_warning(
                f"{status.region} has no endpoint in its Global Accelerator endpoint group, "
                "so global requests never reach it. The ALB is registered by the last step "
                "of the Region's add-on convergence: check it with 'gco stacks addons status "
                f"-r {status.region}' and re-run it with 'gco stacks addons install -r "
                f"{status.region}'. See 'Global Accelerator Stops Routing to a Region' in "
                "docs/RUNBOOKS.md."
            )


@traffic_dial.command("set")
@click.argument("region")
@click.argument("percentage", type=click.IntRange(0, 100))
@click.option("--yes", "-y", is_flag=True, help="Skip the confirmation prompt")
@pass_config
def traffic_dial_set(config: Any, region: Any, percentage: Any, yes: Any) -> None:
    """Manually dial REGION to PERCENTAGE and pin it against the controller.

    Records an override parameter, so the scheduled controller leaves the
    region alone until `gco capacity traffic-dial clear` removes it, then
    applies UpdateEndpointGroup. If the dial update fails, the override is
    put back as it was. Dial changes converge to the accelerator's edge
    locations over a few minutes.
    """
    from ..capacity.traffic_dial import TrafficDialError, get_traffic_dial_manager

    formatter = get_output_formatter(config)
    if not yes:
        # A declined prompt aborts with exit status 1, like the other commands.
        confirm(f"Dial {region} to {percentage}% of its optimally routed traffic?", abort=True)

    manager = get_traffic_dial_manager(config)
    try:
        status = manager.set_dial(region, percentage)
    except TrafficDialError as e:
        raise GCOError(str(e)) from e
    except Exception as e:
        raise GCOError(f"Failed to set traffic dial: {e}") from e

    for warning in status.warnings:
        formatter.print_warning(warning)
    formatter.print_success(
        f"Dialed {region} to {percentage}% and recorded the override "
        "(clear it with `gco capacity traffic-dial clear`)."
    )
    if config.output_format != "table":
        formatter.print(status)


@traffic_dial.command("clear")
@click.argument("region")
@pass_config
def traffic_dial_clear(config: Any, region: Any) -> None:
    """Clear REGION's manual override so the controller resumes managing it.

    The dial itself is left unchanged: with the controller disabled or in
    monitor mode it keeps the last manual value; in enforce mode the
    controller re-converges it from the region's health signal on its next
    cycle.
    """
    from ..capacity.traffic_dial import TrafficDialError, get_traffic_dial_manager

    formatter = get_output_formatter(config)
    manager = get_traffic_dial_manager(config)
    try:
        existed = manager.clear_override(region)
    except TrafficDialError as e:
        raise GCOError(str(e)) from e
    except Exception as e:
        raise GCOError(f"Failed to clear traffic-dial override: {e}") from e

    if existed:
        formatter.print_success(f"Cleared the {region} traffic-dial override.")
    else:
        formatter.print_info(f"No traffic-dial override was set for {region}.")
    if config.output_format != "table":
        formatter.print({"region": region, "override_cleared": existed})
