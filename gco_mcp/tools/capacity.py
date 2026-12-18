"""Capacity checking and recommendation MCP tools."""

import re
from typing import Literal

from .. import cli_runner
from ..audit import audit_logged
from ..feature_flags import (
    FLAG_CAPACITY_PURCHASE,
    FLAG_DESTRUCTIVE_OPERATIONS,
    FLAG_RUNAI_CAPACITY,
    FLAG_SUPPORTABILITY,
    is_enabled,
)
from ..server import mcp


@mcp.tool(tags={"safe", "capacity"})
@audit_logged
def check_capacity(
    instance_type: str,
    region: str,
    capacity_type: Literal["spot", "on-demand", "both"] = "both",
) -> str:
    """Check spot and on-demand capacity for a specific instance type.

    Args:
        instance_type: EC2 instance type or alias (e.g. g4dn.xlarge, g5.2xlarge,
            p4d.24xlarge, p5).
        region: AWS region to check.
        capacity_type: Which estimates to return: ``spot``, ``on-demand`` or
            ``both`` (default).
    """
    args = ["capacity", "check", "-i", instance_type, "-r", region]
    if capacity_type != "both":
        args += ["-t", capacity_type]
    return cli_runner._run_cli(*args)


@mcp.tool(tags={"safe", "capacity"})
@audit_logged
def instance_info(instance_type: str, region: str | None = None) -> str:
    """Describe an EC2 instance type's compute characteristics.

    Resolved live from ec2:DescribeInstanceTypes on every call — no checked-in
    specification table — so a newly launched accelerator family is reported as
    soon as it ships.

    Returns vCPUs/cores/threads, memory, every accelerator class (NVIDIA GPU,
    AWS Neuron, Inferentia, media, FPGA) with per-model counts and memory, EFA
    and network limits, local NVMe and EBS characteristics, placement-group
    support, purchase options (spot / capacity-block), and platform
    capabilities. GPU memory is reported as a total across devices.

    Carries no pricing. Use check_capacity or spot_prices for cost signals.

    DescribeInstanceTypes is region-scoped, so a type is described only where it
    is offered; if it is missing, try another region or recommend_region.

    Args:
        instance_type: EC2 instance type (for example, g5.2xlarge or p5.48xlarge).
        region: Region to describe it in. Defaults to the configured region.
    """
    args = ["capacity", "instance-info", instance_type]
    if region:
        args += ["-r", region]
    return cli_runner._run_cli(*args)


@mcp.tool(tags={"safe", "capacity"})
@audit_logged
def recommend_capacity(
    instance_type: str,
    region: str,
    fault_tolerance: str = "medium",
) -> str:
    """Recommend spot or on-demand capacity for a workload.

    Args:
        instance_type: EC2 instance type to evaluate.
        region: AWS region in which the workload will run.
        fault_tolerance: Interruption tolerance: ``high``, ``medium``, or ``low``.
    """
    return cli_runner._run_cli(
        "capacity",
        "recommend",
        "-i",
        instance_type,
        "-r",
        region,
        "-f",
        fault_tolerance,
    )


@mcp.tool(tags={"safe", "capacity"})
@audit_logged
def capacity_status(region: str | None = None) -> str:
    """View capacity status across all deployed regions.

    Args:
        region: Specific region, or omit for all regions.
    """
    args = ["capacity", "status"]
    if region:
        args += ["-r", region]
    return cli_runner._run_cli(*args)


@mcp.tool(tags={"safe", "capacity"})
@audit_logged
def recommend_region(
    gpu: bool = False,
    instance_type: str | None = None,
    gpu_count: int = 0,
    backend: str | None = None,
    data: str | list[str] | None = None,
    datasets: str | list[str] | None = None,
    data_size_gb: float | None = None,
) -> str:
    """Get optimal region recommendation based on capacity.

    Args:
        gpu: Whether the workload requires GPUs.
        instance_type: Specific instance type to check. When provided, uses weighted
            multi-signal scoring (spot placement scores, pricing, queue depth, etc.);
            Regions that do not offer the type are left out
            (``ineligible_regions``), and the call fails when none does.
            With ``backend="hyperpod"`` it names the HyperPod instance group type
            the Region must have (``ml.g5.8xlarge`` or ``g5.8xlarge``). With
            ``backend="pcs"`` only the compute node groups that launch the type
            count toward headroom, and a Region with none is left out.
        gpu_count: Number of GPUs required for the workload. With ``backend="pcs"``
            any value above 0 counts only the node groups with a GPU instance type
            and needs enough instances for the GPUs; a Region with only CPU node
            groups is left out.
        backend: Capacity pool to place on. ``eks`` (default) is the Region's EKS
            cluster. ``hyperpod`` considers only Regions running SageMaker
            HyperPod, ranked on the cluster's health, whether its GPU pool fits
            ``gpu_count`` and the Region's job queue; ``pcs`` considers only
            Regions running AWS PCS, ranked on the cluster's health, the compute
            nodes its node groups can still launch and how likely EC2 is to
            supply them, and Slurm's pending jobs.
            Both fail when no Region runs the backend.
        data: S3 URI (``s3://bucket/prefix``), or a list of them, of the input
            data the job reads. The EKS ranking then prefers Regions that would
            move less of it; every entry of ``all_regions`` reports the GB it
            would move and the estimated cost under ``data_locality``, and the
            top-level ``data_locality.notes`` says what could not be read (a
            bucket's size needs ``s3:ListBucket``, prices need
            ``pricing:GetProducts``). The hyperpod and pcs rankings report the
            numbers without reordering.
        datasets: ``gco datasets`` dataset name(s) the job reads; every Region
            with a complete copy holds it.
        data_size_gb: Total size of the inputs in GB, used instead of listing
            the objects (give it when the caller may not list the bucket).
    """
    args = ["capacity", "recommend-region"]
    if gpu:
        args.append("--gpu")
    if instance_type:
        args += ["-i", instance_type]
    if gpu_count:
        args += ["--gpu-count", str(gpu_count)]
    if backend:
        args += ["--backend", backend]
    for uri in [data] if isinstance(data, str) else data or []:
        args += ["--data", uri]
    for name in _names(datasets):
        args += ["--dataset", name]
    if data_size_gb is not None:
        args += ["--data-size-gb", str(data_size_gb)]
    return cli_runner._run_cli(*args)


@mcp.tool(tags={"safe", "capacity"})
@audit_logged
def stay_or_move(
    data: str | list[str] | None = None,
    datasets: str | list[str] | None = None,
    data_size_gb: float | None = None,
    instance_type: str | None = None,
    instance_count: int = 1,
    hours: float = 24.0,
    regions: str | list[str] | None = None,
    wait_days: float | None = None,
    capacity_blocks: bool = False,
    delay_cost_per_day: float = 0.0,
    copy_days: float = 0.0,
    after_job: Literal["keep", "archive", "delete"] = "keep",
) -> str:
    """Compare waiting for capacity where a job's data is with moving the data.

    ``recommend_region`` with ``data`` weighs moving a job's input among Regions
    that have capacity now. This prices the other choice too: waiting in the
    Region holding the data until capacity comes there. Each Region compared
    gets a total of three parts: moving (the inter-Region transfer plus the
    copy's S3 Standard storage for the job; nothing where the data is), compute
    (``instance_count`` x ``hours`` x the On-Demand price of ``instance_type``;
    left out without one) and waiting (the days until the job can start, times
    ``delay_cost_per_day`` plus, with ``after_job`` ``archive`` or ``delete``,
    the storage the wait holds).

    Returns ``stay_region`` (the Region holding the data; null when no Region
    holds every input), ``recommendation`` (``stay`` or ``move``, the lowest
    total; null when no wait is known) and ``recommended_region``. Each entry of
    ``options`` is one Region: ``transfer_usd``, ``copy_storage_usd``,
    ``moving_usd``, ``compute_usd``, ``waiting_usd`` and ``total_usd``,
    ``wait_days`` and ``start_days``, and for a Region that does not hold the
    data ``break_even`` (``days``, ``any_wait``, ``never`` or ``unknown``) with
    ``break_even_days``: how long capacity where the data is can take before
    moving costs less. A price that cannot be read leaves what needs it null,
    and ``notes`` say why. Read-only: it moves no data and reserves nothing.

    The comparison needs every input's Region and size and fails, naming the
    input, when one is unknown. A bucket's size needs ``s3:ListBucket`` on it
    and a dataset's copies need read access to the Regions' persistent
    buckets, neither of which the MCP server role (``GCO_MCP_ROLE_ARN``) has:
    under the role, give ``data`` with ``data_size_gb``.

    Args:
        data: S3 URI (``s3://bucket/prefix``), or a list of them, of the input
            data the job reads. Give ``data`` or ``datasets``.
        datasets: ``gco datasets`` dataset name(s) the job reads; every Region
            with a complete copy holds it.
        data_size_gb: Total size of the inputs in GB, used instead of listing
            the objects and reading the dataset manifests.
        instance_type: Instance type the job runs on. Prices its compute
            On-Demand in each Region, or names the Capacity Blocks
            ``capacity_blocks`` searches; without it the compute is left out,
            as if it cost the same everywhere.
        instance_count: Instances the job runs on (default 1).
        hours: How long the job runs, in hours (default 24).
        regions: Region(s) to compare (default: every deployed Region); the
            Regions holding the data are always compared.
        wait_days: Days until capacity comes in the Region holding the data,
            such as when a future-dated On-Demand Capacity Reservation would
            start; the other Regions are taken to have capacity now. Give it
            or ``capacity_blocks``, not both.
        capacity_blocks: Read each Region's wait and compute price from its
            earliest Capacity Block for the job. Needs ``instance_type`` of a
            family EC2 sells as Capacity Blocks.
        delay_cost_per_day: What a day's delay to the job costs, in USD
            (default 0).
        copy_days: How long copying the data to another Region takes; a move
            starts once it ends (default 0).
        after_job: What happens to the data after the job: ``keep`` (it stays
            in S3 Standard, so waiting costs no storage), ``archive`` (to S3
            Glacier Deep Archive) or ``delete``. With ``archive`` or
            ``delete``, every day of waiting costs the S3 Standard storage it
            holds.
    """
    args = ["capacity", "stay-or-move"]
    for uri in [data] if isinstance(data, str) else data or []:
        args += ["--data", uri]
    for name in _names(datasets):
        args += ["--dataset", name]
    if data_size_gb is not None:
        args += ["--data-size-gb", str(data_size_gb)]
    if instance_type:
        args += ["-i", instance_type]
    if instance_count != 1:
        args += ["--instance-count", str(instance_count)]
    if hours != 24.0:
        args += ["--hours", str(hours)]
    for region in _names(regions):
        args += ["-r", region]
    if wait_days is not None:
        args += ["--wait-days", str(wait_days)]
    if capacity_blocks:
        args.append("--capacity-blocks")
    if delay_cost_per_day:
        args += ["--delay-cost-per-day", str(delay_cost_per_day)]
    if copy_days:
        args += ["--copy-days", str(copy_days)]
    if after_job != "keep":
        args += ["--after-job", after_job]
    return cli_runner._run_cli(*args)


@mcp.tool(tags={"safe", "capacity"})
@audit_logged
def spot_prices(instance_type: str, region: str, days: int = 7) -> str:
    """Get current spot prices and their history for an instance type, per zone.

    Args:
        instance_type: EC2 instance type or alias.
        region: AWS region.
        days: Days of price history to summarize (default 7).
    """
    args = ["capacity", "spot-prices", "-i", instance_type, "-r", region]
    if days != 7:
        args += ["-d", str(days)]
    return cli_runner._run_cli(*args)


#: ``gco capacity ai-recommend`` reads up to nine AWS lookups for every
#: (instance type, Region) pair and then waits for the model, which with
#: adaptive thinking can take minutes; the default two minutes cut it off.
AI_RECOMMEND_TIMEOUT_SECONDS = 600


def _names(value: str | list[str] | None) -> list[str]:
    """One name, a list of names, or a comma- or space-separated string of them."""
    items = [value] if isinstance(value, str) else list(value or [])
    return [name for item in items for name in re.split(r"[\s,]+", str(item)) if name]


@mcp.tool(tags={"safe", "capacity"})
@audit_logged
async def ai_recommend(
    workload: str | None = None,
    instance_type: str | list[str] | None = None,
    region: str | list[str] | None = None,
    gpu: bool = False,
    min_gpus: int = 0,
    min_memory_gb: int = 0,
    fault_tolerance: Literal["high", "medium", "low"] = "medium",
    max_cost: float | None = None,
    model: str | None = None,
    bedrock_region: str | None = None,
    data_only: bool = False,
) -> str:
    """Get AI-powered capacity recommendation using Amazon Bedrock.

    Gathers live capacity data for every instance type and Region compared:
    Spot placement scores and prices with 7-day trends, On-Demand prices and
    availability, each type's GPUs and memory, ODCRs, Capacity Block
    offerings sized for the workload, the GCO cluster's queue and utilization
    (unread signals are reported as unknown), the algorithmic region ranking
    and recorded capacity history. A Bedrock model then recommends a Region,
    instance type, capacity type (spot, on-demand, odcr or capacity-block)
    and instance count, with reasoning, a cost estimate, reservation advice,
    alternatives and warnings.

    The answer is checked against the gathered data: ``validation_warnings``
    lists a Region or type that was not analyzed, too few GPUs, a cost over
    ``max_cost`` or a type EC2 does not offer there, and any failed check on
    the recommendation lowers ``confidence`` to ``low``. ``data_gaps`` lists
    the lookups that failed, and ``disclaimer`` says to validate the
    AI-generated answer before production use. The call can take several
    minutes (up to 10).

    Set ``data_only=True`` to get the gathered data alone (``capacity_data``,
    ``historical_context``, ``requirements``) and reason over it yourself;
    Bedrock is not called, so no Bedrock permission or model is needed.
    Otherwise it requires bedrock:InvokeModel and the model enabled in the
    account.

    Args:
        workload: Description of the workload (e.g. "Fine-tuning a 20B
            parameter LLM"); the first 4000 characters reach the model.
        instance_type: Instance type(s) or aliases to compare (e.g.
            "p4d.24xlarge", ["p5", "p6-b200"]). Omit for one type per current
            GPU generation.
        region: Region(s) to compare (e.g. "us-east-1", ["us-east-1",
            "us-west-2"]). Omit for the deployed Regions.
        gpu: Whether the workload requires GPUs.
        min_gpus: GPUs the workload needs in total, across all its instances.
        min_memory_gb: GPU memory the workload needs in total across all its
            instances, in GB.
        fault_tolerance: How well the workload survives interruptions:
            ``high`` (it checkpoints, so Spot fits), ``medium`` (default) or
            ``low`` (it must not be interrupted).
        max_cost: Most the workload may cost per hour in USD, all its
            instances together (above zero).
        model: Bedrock model ID to use for analysis. Omit to use
            `cdk.json` `context.bedrock.capacity_advisor_default_model_id`,
            the advisor's own knob (Mission sampling has a separate
            `mission_default_model_id`).
        bedrock_region: Region to call Bedrock in. Omit for AWS_REGION,
            AWS_DEFAULT_REGION or the configured default Region; a
            geography-scoped profile (``eu.``) answers only in its geography.
        data_only: Return the gathered data without calling Bedrock.
    """
    args = ["capacity", "ai-recommend"]
    if workload:
        args += ["-w", workload]
    for name in _names(instance_type):
        args += ["-i", name]
    for name in _names(region):
        args += ["-r", name]
    if gpu:
        args.append("--gpu")
    if min_gpus > 0:
        args += ["--min-gpus", str(min_gpus)]
    if min_memory_gb > 0:
        args += ["--min-memory-gb", str(min_memory_gb)]
    args += ["--fault-tolerance", fault_tolerance]
    if max_cost is not None:
        args += ["--max-cost", str(max_cost)]
    if model:
        args += ["--model", model]
    if bedrock_region:
        args += ["--bedrock-region", bedrock_region]
    if data_only:
        args.append("--data-only")
    # Async so the CLI child is terminated when the client cancels the call.
    return await cli_runner._run_cli_async(*args, timeout_seconds=AI_RECOMMEND_TIMEOUT_SECONDS)


@mcp.tool(tags={"safe", "capacity"})
@audit_logged
def list_reservations(
    instance_type: str | None = None,
    region: str | None = None,
) -> str:
    """List On-Demand Capacity Reservations (ODCRs) across regions.

    Shows all active capacity reservations with utilization details.

    Args:
        instance_type: Filter by instance type (e.g. p5.48xlarge).
        region: Filter by specific region.
    """
    args = ["capacity", "reservations"]
    if instance_type:
        args += ["-i", instance_type]
    if region:
        args += ["-r", region]
    return cli_runner._run_cli(*args)


@mcp.tool(tags={"safe", "capacity"})
@audit_logged
def reservation_check(
    instance_type: str,
    regions: list[str] | None = None,
    count: int = 1,
    include_blocks: bool = True,
    block_duration: int = 24,
    block_duration_days: int | None = None,
    earliest_start: str | None = None,
    latest_start: str | None = None,
) -> str:
    """Check ODCR and Capacity Block availability for an instance type.

    Checks existing On-Demand Capacity Reservations and purchasable Capacity
    Blocks for ML. By default it searches a 24h block soonest-available, but you
    can widen the search: pass several regions to fan out in parallel, set a
    start-date window (earliest_start / latest_start) to ask for blocks starting
    near a date, and set the block duration in hours or days. For a full
    duration-range sweep that returns one ranked, de-duplicated report, use
    find_capacity_blocks instead.

    Args:
        instance_type: GPU instance type (e.g. p4d.24xlarge, p5.48xlarge, p6-b200).
        regions: Regions to check in parallel (any regions, not just deployed);
            omit to check all deployed regions.
        count: Minimum number of instances needed.
        include_blocks: Whether to include Capacity Block offerings.
        block_duration: Capacity Block duration in hours (default 24).
        block_duration_days: Capacity Block duration in days (overrides hours).
        earliest_start: Earliest block start date (YYYY-MM-DD or ISO datetime).
        latest_start: Latest block start date (YYYY-MM-DD or ISO datetime); a
            date means the whole of that day.

    A Region whose Capacity Block search EC2 refused or that failed (a
    denied permission, throttling) is listed under ``capacity_blocks.errors``
    with EC2's reason, and the other Regions' results stand; when the search
    ran nowhere (an instance count EC2 does not sell, say) the tool returns
    an error with EC2's reasons rather than "no offerings".
    """
    args = ["capacity", "reservation-check", "-i", instance_type, "-c", str(count)]
    for r in regions or []:
        args += ["-r", r]
    if not include_blocks:
        args.append("--no-blocks")
    if block_duration != 24:
        args += ["--block-duration", str(block_duration)]
    if block_duration_days is not None:
        args += ["--block-duration-days", str(block_duration_days)]
    if earliest_start:
        args += ["--earliest-start", earliest_start]
    if latest_start:
        args += ["--latest-start", latest_start]
    return cli_runner._run_cli(*args)


@mcp.tool(tags={"safe", "capacity"})
@audit_logged
def find_capacity_blocks(
    instance_type: str,
    regions: list[str] | None = None,
    count: int = 1,
    duration_days: int | None = None,
    duration_hours: int | None = None,
    min_duration_days: int | None = None,
    max_duration_days: int | None = None,
    min_duration_hours: int | None = None,
    max_duration_hours: int | None = None,
    earliest_start: str | None = None,
    latest_start: str | None = None,
    find_longest: bool = False,
) -> str:
    """Find EC2 Capacity Blocks across regions x durations x a start-date window.

    This is the one-call sweep for "where and when can I get N of this GPU
    instance for D days?". It searches every requested region and every valid
    Capacity Block duration in the range, then returns a single consolidated,
    de-duplicated, ranked report (cheapest per-GPU-hour first) with per-hour and
    per-GPU-hour pricing and the longest available block.

    AWS documents durations in 1-day increments up to 14 days, then 7-day
    increments up to 182 days; a duration range is expanded to those discrete
    values automatically. Regions are searched in parallel, each asking its
    durations shortest first; once EC2 refuses one, the Region's longer
    durations are not asked and are listed in ``skipped_probes`` (in December
    2026 EC2 refused every duration over 7 days). Friendly names are normalized (p6-b200 -> p6-b200.48xlarge,
    p6-b300 -> p6-b300.48xlarge, p7-rubin -> p7-rubin.48xlarge), and
    UltraServer-only families (the GB200/GB300 and Vera Rubin NVL72 systems,
    sold as P6e-GB and P7-VeraRubin UltraServers) are flagged rather than
    silently returning nothing.

    Args:
        instance_type: GPU instance type or alias (e.g. p6-b200, p5.48xlarge).
        regions: Regions to search (any regions; defaults to deployed regions).
        count: Instances per block.
        duration_days / duration_hours: A single target duration.
        min_duration_days / max_duration_days: Duration range bounds in days.
        min_duration_hours / max_duration_hours: Duration range bounds in hours.
        earliest_start: Earliest block start (YYYY-MM-DD or ISO datetime).
        latest_start: Latest block start (YYYY-MM-DD or ISO datetime); a date
            means the whole of that day.
        find_longest: Sweep the duration ladder and surface the longest block.

    A probe EC2 refuses (an instance count it does not sell, a start window
    it cannot serve) or that fails (a denied permission, throttling past the
    retry budget) is listed in the report's ``rejected_probes`` and named in
    ``recommendation``; when no probe searched anything the tool returns an
    error with EC2's reason instead of an empty report.
    """
    args = ["capacity", "find-blocks", "-i", instance_type]
    for r in regions or []:
        args += ["-r", r]
    if count != 1:
        args += ["-c", str(count)]
    if duration_days is not None:
        args += ["--duration-days", str(duration_days)]
    if duration_hours is not None:
        args += ["--duration-hours", str(duration_hours)]
    if min_duration_days is not None:
        args += ["--min-duration-days", str(min_duration_days)]
    if max_duration_days is not None:
        args += ["--max-duration-days", str(max_duration_days)]
    if min_duration_hours is not None:
        args += ["--min-duration-hours", str(min_duration_hours)]
    if max_duration_hours is not None:
        args += ["--max-duration-hours", str(max_duration_hours)]
    if earliest_start:
        args += ["--earliest-start", earliest_start]
    if latest_start:
        args += ["--latest-start", latest_start]
    if find_longest:
        args.append("--find-longest")
    return cli_runner._run_cli(*args)


@mcp.tool(tags={"safe", "capacity"})
@audit_logged
def find_training_plans(
    instance_type: str,
    regions: list[str] | None = None,
    count: int = 1,
    duration_hours: int | None = None,
    duration_days: int | None = None,
    start_after: str | None = None,
    end_before: str | None = None,
    target: str = "hyperpod-cluster",
) -> str:
    """Find SageMaker Training Plan offerings: reserved capacity for HyperPod instance groups.

    A Training Plan reserves accelerated instances for a fixed window, the
    SageMaker counterpart of an EC2 Capacity Block, and is what a HyperPod
    instance group launches into through cdk.json
    ``hyperpod.instance_groups[].training_plan_arn`` (see docs/HYPERPOD.md).
    Every requested region is searched in parallel and the offerings come
    back in one report ranked cheapest per instance-hour first, then
    earliest start. Nothing is purchased: buying a plan is an account
    commitment made in the console or with
    ``aws sagemaker create-training-plan --training-plan-offering-id <id>``.

    Args:
        instance_type: HyperPod instance type or alias (e.g. ml.p5.48xlarge,
            p5); the ``ml.`` prefix is added when missing.
        regions: Regions to search (defaults to the deployed regions).
        count: Instances the plan must reserve.
        duration_hours / duration_days: The plan duration (one of the two).
        start_after: Earliest start (YYYY-MM-DD or ISO datetime).
        end_before: Latest end (YYYY-MM-DD or ISO datetime); a date means
            the whole of that day.
        target: What the capacity is for: ``hyperpod-cluster`` (default) or
            ``training-job``.

    A region that refuses the search is listed with its reason while the
    others still answer; only when every region refuses does the tool
    return an error.
    """
    args = ["capacity", "find-training-plans", "-i", instance_type]
    for r in regions or []:
        args += ["-r", r]
    if count != 1:
        args += ["-c", str(count)]
    if duration_hours is not None:
        args += ["--duration-hours", str(duration_hours)]
    if duration_days is not None:
        args += ["--duration-days", str(duration_days)]
    if start_after:
        args += ["--start-after", start_after]
    if end_before:
        args += ["--end-before", end_before]
    if target != "hyperpod-cluster":
        args += ["--target", target]
    return cli_runner._run_cli(*args)


@mcp.tool(tags={"safe", "capacity"})
@audit_logged
def list_training_plans(
    regions: list[str] | None = None,
    instance_type: str | None = None,
    status: str | None = None,
) -> str:
    """List the SageMaker Training Plans the account holds.

    Each plan's state, reserved instance types and zones, total and
    available instances, window and ARN, soonest start first. The ARN is
    what cdk.json ``hyperpod.instance_groups[].training_plan_arn`` takes;
    ``hyperpod_preflight`` then checks that the plan fits the instance group.

    Args:
        regions: Regions to list (defaults to the deployed regions).
        instance_type: Keep the plans whose reserved capacity includes this
            type (alias or ``ml.`` type).
        status: Keep the plans in this state: Pending, Active, Scheduled,
            Expired or Failed.
    """
    args = ["capacity", "training-plans"]
    for r in regions or []:
        args += ["-r", r]
    if instance_type:
        args += ["-i", instance_type]
    if status:
        args += ["--status", status]
    return cli_runner._run_cli(*args)


@mcp.tool(tags={"safe", "capacity"})
@audit_logged
def capacity_history_show(instance_type: str, region: str, hours: int = 168) -> str:
    """Show the recorded capacity time-series for an instance type in a region.

    Requires the historical capacity surface (an optional add-on to the global
    stack, enabled by default). Returns spot score, spot price, AZ coverage,
    queue depth, and capacity-block availability over the window.

    Args:
        instance_type: EC2 instance type (e.g. g5.xlarge, p5.48xlarge).
        region: AWS region.
        hours: Hours of history to show (default 168 = 7 days).
    """
    return cli_runner._run_cli(
        "capacity", "history", "show", "-i", instance_type, "-r", region, "-H", str(hours)
    )


@mcp.tool(tags={"safe", "capacity"})
@audit_logged
def capacity_history_stats(instance_type: str, region: str, hours: int = 168) -> str:
    """Show p25/p50/p75/min/max/stddev per capacity metric over a time window.

    Args:
        instance_type: EC2 instance type.
        region: AWS region.
        hours: Hours of history to summarize (default 168 = 7 days).
    """
    return cli_runner._run_cli(
        "capacity", "history", "stats", "-i", instance_type, "-r", region, "-H", str(hours)
    )


@mcp.tool(tags={"safe", "capacity"})
@audit_logged
def capacity_history_patterns(instance_type: str, region: str, hours: int = 168) -> str:
    """Show a day-of-week by hour heatmap of average spot placement scores.

    Args:
        instance_type: EC2 instance type.
        region: AWS region.
        hours: Hours of history to analyze (default 168 = 7 days).
    """
    return cli_runner._run_cli(
        "capacity", "history", "patterns", "-i", instance_type, "-r", region, "-H", str(hours)
    )


@mcp.tool(tags={"safe", "capacity"})
@audit_logged
def capacity_predict(
    instance_type: str,
    region: str | None = None,
    hours: int = 168,
    all_regions: bool = False,
) -> str:
    """Predict the best time to acquire capacity from historical patterns (Bedrock).

    Uses the historical capacity surface plus Amazon Bedrock to recommend the
    day/hour windows with the best spot availability and pricing.

    Args:
        instance_type: EC2 instance type.
        region: AWS region. Omit when all_regions is true.
        hours: Hours of history to analyze (default 168 = 7 days).
        all_regions: Predict across every region that has data for the type.
    """
    args = ["capacity", "predict", "-i", instance_type, "-H", str(hours)]
    if all_regions:
        args.append("--all-regions")
    elif region:
        args += ["-r", region]
    return cli_runner._run_cli(*args)


@mcp.tool(tags={"safe", "capacity"})
@audit_logged
def find_capacity_reservations(
    instance_type: str | None = None,
    regions: list[str] | None = None,
    count: int = 1,
    state: str = "active",
    pricing: bool = True,
) -> str:
    """Find existing ODCRs across regions in one parallel, ranked report.

    The ODCR counterpart to find_capacity_blocks: it searches every requested
    region in parallel, normalizes friendly instance-type aliases (p6-b200 ->
    p6-b200.48xlarge), enriches each reservation with On-Demand pricing, and
    ranks them most-available-first (then cheapest per-GPU-hour). Use this to
    answer "where do I already have free reserved capacity?" rather than
    list_reservations' plain per-region aggregation.

    Args:
        instance_type: Instance type or alias to filter by (e.g. p6-b200); omit
            to return every reservation.
        regions: Regions to search in parallel (any regions; defaults to deployed).
        count: Minimum available instances to consider the search satisfied.
        state: Reservation state filter ("active" default; "all" for any state).
        pricing: Enrich reservations with On-Demand pricing.
    """
    args = ["capacity", "find-reservations"]
    if instance_type:
        args += ["-i", instance_type]
    for r in regions or []:
        args += ["-r", r]
    if count != 1:
        args += ["-c", str(count)]
    if state != "active":
        args += ["--state", state]
    if not pricing:
        args.append("--no-pricing")
    return cli_runner._run_cli(*args)


# Capacity purchasing / creation — disabled by default.
# Set GCO_ENABLE_CAPACITY_PURCHASE=true to enable.
if is_enabled(FLAG_CAPACITY_PURCHASE):

    @mcp.tool(tags={"cost-incurring", "capacity"})
    @audit_logged
    def reserve_capacity(
        offering_id: str,
        region: str,
        dry_run: bool = False,
    ) -> str:
        """Purchase a Capacity Block offering by its ID.

        Use find_capacity_blocks or reservation_check first to find available
        offerings and their IDs, then purchase with this tool. dry_run=True
        checks the request and the caller's permission without purchasing;
        EC2's dry run does not look the offering up, so it cannot tell whether
        the offering still exists. Only the purchase itself does.

        Args:
            offering_id: Capacity Block offering ID (cb-xxx) from a recent search.
            region: AWS region where the offering exists.
            dry_run: If True, check the request and permission without
                purchasing (no cost). Does not verify the offering exists.
        """
        # The CLI asks before a purchase and refuses without a terminal; this
        # tool is the operator's opt-in (GCO_ENABLE_CAPACITY_PURCHASE).
        args = ["capacity", "reserve", "-o", offering_id, "-r", region, "-y"]
        if dry_run:
            args.append("--dry-run")
        return cli_runner._run_cli(*args)

    @mcp.tool(tags={"cost-incurring", "capacity"})
    @audit_logged
    def create_reservation(
        instance_type: str,
        region: str,
        availability_zone: str,
        count: int = 1,
        platform: str = "Linux/UNIX",
        tenancy: str = "default",
        match_criteria: str = "open",
        end_date: str | None = None,
        ebs_optimized: bool = False,
        dry_run: bool = False,
    ) -> str:
        """Create a new On-Demand Capacity Reservation (ODCR).

        The ODCR counterpart to reserve_capacity. Reserves On-Demand capacity for
        an instance type in a specific AZ. Charges accrue for the reserved
        capacity until it is cancelled — use dry_run=True first to check the
        request and the caller's permission. EC2's dry run does not check
        capacity or the Availability Zone; only the real request does.

        Args:
            instance_type: EC2 instance type or alias (e.g. p5.48xlarge, p6-b200).
            region: AWS region.
            availability_zone: Target AZ (e.g. us-east-1a).
            count: Number of instances to reserve.
            platform: Instance platform/OS (default "Linux/UNIX").
            tenancy: "default" or "dedicated".
            match_criteria: "open" or "targeted".
            end_date: Optional end date (YYYY-MM-DD or ISO); omit for unlimited.
            ebs_optimized: Reserve EBS-optimized capacity.
            dry_run: If True, check the request and permission without creating
                (no cost). Does not check capacity or the AZ.
        """
        args = [
            "capacity",
            "create-reservation",
            "-i",
            instance_type,
            "-r",
            region,
            "-z",
            availability_zone,
            "-c",
            str(count),
            "-y",
        ]
        if platform != "Linux/UNIX":
            args += ["--platform", platform]
        if tenancy != "default":
            args += ["--tenancy", tenancy]
        if match_criteria != "open":
            args += ["--match-criteria", match_criteria]
        if end_date:
            args += ["--end-date", end_date]
        if ebs_optimized:
            args.append("--ebs-optimized")
        if dry_run:
            args.append("--dry-run")
        return cli_runner._run_cli(*args)


# Capacity reservation cancellation — destructive, disabled by default.
# Set GCO_ENABLE_DESTRUCTIVE_OPERATIONS=true to enable.
if is_enabled(FLAG_DESTRUCTIVE_OPERATIONS):

    @mcp.tool(tags={"destructive", "capacity"})
    @audit_logged
    def cancel_reservation(
        reservation_id: str,
        region: str,
        dry_run: bool = False,
    ) -> str:
        """[gated by GCO_ENABLE_DESTRUCTIVE_OPERATIONS] destructive.

        Cancel an On-Demand Capacity Reservation, releasing its capacity.

        Stops On-Demand charges for the reserved capacity. Only ODCRs can be
        cancelled; a Capacity Block runs for its fixed term. Instances already
        running against the reservation are not terminated.

        Args:
            reservation_id: Capacity Reservation ID (cr-xxx) to cancel.
            region: AWS region where the reservation exists.
            dry_run: If True, check the caller's permission without cancelling.
                EC2's dry run does not verify the reservation exists.
        """
        args = ["capacity", "cancel-reservation", "-o", reservation_id, "-r", region, "-y"]
        if dry_run:
            args.append("--dry-run")
        return cli_runner._run_cli(*args)


# NVIDIA Run:ai capacity — read-only, disabled by default because it calls a
# non-AWS control plane with credentials from the MCP host's environment.
# Set GCO_ENABLE_RUNAI_CAPACITY=true to enable.
if is_enabled(FLAG_RUNAI_CAPACITY):

    @mcp.tool(tags={"safe", "capacity"})
    @audit_logged
    def runai_capacity(
        cluster: str | None = None,
        node_pool: str | None = None,
        gpu_count: int | None = None,
        project: str | None = None,
    ) -> str:
        """Read GPU capacity from the NVIDIA Run:ai control plane configured on the MCP host.

        Returns one row per Run:ai cluster and node pool: total, allocated and
        free GPUs, whole_gpus_upper_bound (the whole GPUs a new workload could be
        given), the GPU models with the EC2 families that carry them, and each
        project's quota headroom. Rows carry observed_at/valid_until (telemetry
        is a short-lived snapshot), a value Run:ai did not report is null (never
        0), and every row says submit_compatible=false: GCO does not submit work
        to Run:ai, and these rows are not part of recommend_region's AWS ranking.

        The control plane and its credentials come only from the MCP host's
        environment (GCO_RUNAI_URL, GCO_RUNAI_CLIENT_ID, GCO_RUNAI_CLIENT_SECRET,
        optional GCO_RUNAI_CA_FILE); this tool takes no URL or credential
        argument, so a prompt cannot redirect the secret to another host.

        Args:
            cluster: Only this Run:ai cluster (name or ID).
            node_pool: Only this node pool.
            gpu_count: Mark which node pools have this many whole GPUs free.
            project: Report this Run:ai project's quota headroom on each pool.
        """
        args = ["capacity", "runai"]
        if cluster:
            args.extend(["--cluster", cluster])
        if node_pool:
            args.extend(["--node-pool", node_pool])
        if gpu_count is not None:
            args.extend(["--gpu-count", str(gpu_count)])
        if project:
            args.extend(["--project", project])
        return cli_runner._run_cli(*args)


# EC2 Capacity Manager supportability — read-only but default-off because AWS
# says results cannot be shared with third parties. Enabling this tool sends
# them to the MCP host's configured model provider; the operator must decide
# whether that flow is permitted.
if is_enabled(FLAG_SUPPORTABILITY):

    @mcp.tool(tags={"safe", "capacity"})
    @audit_logged
    def capacity_supportability(
        instance_type: str,
        region: str,
        amount: int = 1,
        market: Literal["on-demand"] = "on-demand",
    ) -> str:
        """Read exact-amount EC2 Capacity Manager supportability for one type/Region.

        Scores are point-in-time, instance-type/AZ/amount-specific observations,
        not launch guarantees. The tool reads the optional collector's local
        DynamoDB snapshot; it never calls Capacity Manager. Results must not be
        shared with third parties; enabling this tool sends them to the MCP
        host's configured model provider.

        Args:
            instance_type: EC2 instance type (e.g. g5.xlarge, p5.48xlarge).
            region: AWS region.
            amount: Exact number of instances collected (default 1).
            market: Only ``on-demand`` is supported.
        """
        args = [
            "capacity",
            "supportability",
            "-i",
            instance_type,
            "-r",
            region,
            "--amount",
            str(amount),
            "--market",
            market,
        ]
        return cli_runner._run_cli(*args)
