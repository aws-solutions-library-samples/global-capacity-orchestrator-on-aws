"""Global job queue commands."""

from typing import Any

import click

from gco.job_admission import SANDBOX_MODES, apply_keep_warm, apply_sandbox
from gco.local_zones import apply_local_zone_placement, local_zone_submit_region

from ..config import GCOConfig
from ..errors import GCOError
from ..output import confirm, get_output_formatter

pass_config = click.make_pass_decorator(GCOConfig, ensure=True)

#: ``--sandbox`` for every submit command (gco.job_admission.apply_sandbox).
#: It lives here because ``gco queue submit`` needs it and jobs_cmd already
#: imports this module for ``gco jobs submit-queue``; the reverse import would
#: be circular.
sandbox_option = click.option(
    "--sandbox",
    type=click.Choice(sorted(SANDBOX_MODES)),
    help=(
        "Run every pod in an AWS Nitro Sandbox: isolated sets runtimeClassName: "
        "isolated-sandbox on each pod template. Needs EKS 1.36 or later and CPU-only "
        "pods; see docs/NITRO_SANDBOXES.md"
    ),
)
#: ``--keep-warm`` for every submit command (gco.job_admission.apply_keep_warm),
#: next to ``--sandbox`` for the same import reason.
keep_warm_option = click.option(
    "--keep-warm",
    is_flag=True,
    help=(
        "Run GPU pods on the keep-warm pool, whose empty nodes stay for cdk.json "
        "gpu_keep_warm.window (default 10m), so the next keep-warm GPU Job that fits "
        "reuses the node: adds the gco.aws/keep-warm node selector and toleration to "
        "each Job, CronJob and Pod. See docs/GPU_KEEP_WARM.md"
    ),
)

#: ``--local-zone`` / ``--allow-local-zones`` for every submit command
#: (gco.local_zones.apply_local_zone_placement), next to ``--keep-warm``.
local_zone_option = click.option(
    "--local-zone",
    metavar="ZONE",
    help=(
        "Run every pod in this AWS Local Zone of the target Region, such as "
        "us-west-2-lax-1a (cdk.json local_zones): adds the topology.kubernetes.io/zone "
        "node selector and the gco.aws/local-zone toleration. The zone names its "
        "Region, so --region may be left out. A zone cdk.json local_zones does not "
        "deploy is refused. See docs/LOCAL_ZONES.md"
    ),
)
allow_local_zones_option = click.option(
    "--allow-local-zones",
    is_flag=True,
    help=(
        "Let pods run in the target Region's Local Zones when its Availability Zones "
        "cannot place them: adds the gco.aws/local-zone toleration and a preference "
        "for nodes outside Local Zones. See docs/LOCAL_ZONES.md"
    ),
)


def resolve_local_zone_region(local_zone: str | None, region: str | None) -> str | None:
    """``region``, or the Region a ``--local-zone`` belongs to; refuses a mismatch.

    Also refuses a zone cdk.json does not deploy
    (:func:`cli.stacks.local_zone_configuration_problem`), whose pods would
    never get a node.
    """
    try:
        resolved = local_zone_submit_region(local_zone, region)
    except ValueError as exc:
        raise click.BadParameter(str(exc), param_hint="--local-zone") from exc
    if local_zone:
        from ..stacks import local_zone_configuration_problem

        problem = local_zone_configuration_problem(local_zone)
        if problem:
            raise click.BadParameter(problem, param_hint="--local-zone")
    return resolved


def _parse_labels(raw_labels: tuple[str, ...]) -> dict[str, str]:
    """Parse repeated ``--label KEY=VALUE`` options without dropping bad input.

    The key must be non-empty; the value may be empty and may contain ``=``,
    the same rule as the other submit commands.
    """
    labels: dict[str, str] = {}
    for raw_label in raw_labels:
        key, separator, value = raw_label.partition("=")
        if not separator or not key:
            raise click.BadParameter(
                "labels must use key=value with a non-empty key",
                param_hint="--label",
            )
        labels[key] = value
    return labels


def _queue_namespace(manifest: dict[str, Any], namespace: str | None, default: str) -> str:
    """Pick the namespace the queue envelope carries for *manifest*.

    The queue API requires the envelope namespace to equal a namespace the
    manifest declares, so the manifest's own ``metadata.namespace`` is used
    when there is one; *default* (the configured default namespace) applies
    only to a manifest that declares none. An explicit ``--namespace`` that
    contradicts the manifest is refused here, before any AWS call, instead
    of surfacing as the API's 422.
    """
    metadata = manifest.get("metadata")
    declared = metadata.get("namespace") if isinstance(metadata, dict) else None
    if isinstance(declared, str) and declared:
        if namespace and namespace != declared:
            raise ValueError(
                f"the manifest declares namespace '{declared}' but --namespace is "
                f"'{namespace}'; drop --namespace or make them match"
            )
        return declared
    return namespace or default


@click.group()
@pass_config
def queue(config: Any) -> None:
    """Manage the global job queue (DynamoDB-backed).

    \b
    The job queue provides centralized job submission and tracking:
    - Submit jobs to any region from anywhere
    - Track job status globally
    - View job history and statistics
    """


@queue.command("submit")
@click.argument("manifest_path", type=click.Path(exists=True))
@click.option(
    "--region",
    "-r",
    help="Target region for job execution (required unless --local-zone names it)",
)
@click.option(
    "--namespace",
    "-n",
    help=(
        "Namespace for a manifest that declares none (default: the configured "
        "default namespace, normally gco-jobs); must match one the manifest declares"
    ),
)
@click.option(
    "--priority",
    "-p",
    type=click.IntRange(0, 100),
    default=0,
    help="Job priority (0-100, higher = more important)",
)
@click.option(
    "--label",
    "-l",
    multiple=True,
    help="Add labels (key=value with a non-empty key; the value may be empty)",
)
@sandbox_option
@keep_warm_option
@local_zone_option
@allow_local_zones_option
@click.option(
    "--max-spot-price",
    type=float,
    help=(
        "Spot price cap in USD/hour. The job is held in the queue until the "
        "current spot price of --spot-instance-type in the target region "
        "drops to or below this value. Requires --spot-instance-type."
    ),
)
@click.option(
    "--spot-instance-type",
    help=(
        "EC2 instance type whose spot price gates dispatch (e.g. g5.xlarge). "
        "Requires --max-spot-price."
    ),
)
@pass_config
def queue_submit(
    config: Any,
    manifest_path: Any,
    region: Any,
    namespace: Any,
    priority: Any,
    label: Any,
    sandbox: Any,
    keep_warm: Any,
    local_zone: Any,
    allow_local_zones: Any,
    max_spot_price: Any,
    spot_instance_type: Any,
) -> None:
    """Submit a job to the global DynamoDB queue for regional pickup.

    Jobs are stored in DynamoDB and picked up by the target region's
    manifest processor, which gives global visibility of queued jobs,
    status history and priority-based dispatch. `gco jobs submit-sqs`
    instead uses the target region's SQS queue. `gco jobs submit-queue`
    is this same command under another name.

    The job runs in the manifest's own metadata.namespace; --namespace
    names it for a manifest that declares none and must match one that
    does.

    With --max-spot-price and --spot-instance-type the job is cost-gated:
    it stays queued until spot pricing for that instance type in the target
    region drops to or below the cap. Cancel with `gco queue cancel` if the
    price never clears.

    Track the job with `gco queue list` or `gco queue get JOB_ID`.

    \b
    Examples:
        gco queue submit job.yaml --region us-east-1
        gco queue submit job.yaml -r us-west-2 --priority 50
        gco queue submit job.yaml -r us-east-1 -l team=ml -l project=training
        gco queue submit job.yaml -r us-east-1 --max-spot-price 0.50 --spot-instance-type g5.xlarge
        gco jobs submit-queue job.yaml -r us-east-1 --sandbox isolated
    """

    from gco.services.manifest_processor import safe_load_yaml
    from gco.services.spot_price_gate import validate_spot_gate_fields

    formatter = get_output_formatter(config)

    gate_error = validate_spot_gate_fields(max_spot_price, spot_instance_type)
    if gate_error:
        raise GCOError(gate_error)

    # Parse labels before opening the manifest or constructing an AWS client.
    labels = _parse_labels(tuple(label))
    region = resolve_local_zone_region(local_zone, region)
    if not region:
        raise click.UsageError("Missing option '--region' / '-r' (or --local-zone).")

    try:
        # Load manifest
        with open(manifest_path, encoding="utf-8") as f:
            manifest = safe_load_yaml(f, allow_aliases=False)
        if not isinstance(manifest, dict):
            raise ValueError("the manifest must be a single YAML mapping (one batch/v1 Job)")
        envelope_namespace = _queue_namespace(manifest, namespace, config.default_namespace)
        if sandbox:
            apply_sandbox([manifest], sandbox)
        if keep_warm:
            apply_keep_warm([manifest])
        apply_local_zone_placement(
            [manifest], local_zone=local_zone, allow_local_zones=allow_local_zones
        )

        # Submit via API
        from ..aws_client import get_aws_client

        aws_client = get_aws_client(config)

        body = {
            "manifest": manifest,
            "target_region": region,
            "namespace": envelope_namespace,
            "priority": priority,
            "labels": labels if labels else None,
        }
        if max_spot_price is not None:
            body["max_spot_price"] = max_spot_price
            body["spot_instance_type"] = spot_instance_type

        # The queue is global: any region's API can enqueue for any target
        # region, so the request goes through the global API (the target
        # region's bridge only in --regional-api mode).
        result = aws_client.call_api(
            method="POST",
            path="/api/v1/queue/jobs",
            region=region if config.use_regional_api else None,
            body=body,
        )

        formatter.print_success(f"Job queued for {region}")
        if max_spot_price is not None:
            formatter.print_info(
                f"Spot price gate: dispatches when {spot_instance_type} spot "
                f"price in {region} is <= ${max_spot_price}/hour"
            )
        formatter.print_info("Use 'gco queue list' or 'gco queue get <job_id>' to track status")
        formatter.print(result)

    except Exception as e:
        raise GCOError(f"Failed to queue job: {e}") from e


def _next_page_command(
    region: str | None, status: str | None, namespace: str | None, limit: int, cursor: str
) -> str:
    """The ``gco queue list`` command line that reads the page after this one."""
    import shlex

    args = ["gco", "queue", "list"]
    for option, value in (("--region", region), ("--status", status), ("--namespace", namespace)):
        if value:
            args += [option, value]
    args += ["--limit", str(limit), "--cursor", cursor]
    return shlex.join(args)


#: Every status a central-queue record can hold, in lifecycle order: the
#: ``JobStatus`` values in gco/services/template_store.py (a test keeps the two
#: equal; importing that module here would load boto3 for every command).
QUEUE_JOB_STATUSES = (
    "queued",
    "claimed",
    "applying",
    "pending",
    "running",
    "succeeded",
    "failed",
    "cancelled",
)


@queue.command("list")
@click.option("--region", "-r", help="Filter by target region")
@click.option(
    "--status",
    "-s",
    type=click.Choice(QUEUE_JOB_STATUSES),
    help=(
        "Filter by status. A region claims a queued job, applies it (applying), "
        "and it is pending until its pods run"
    ),
)
@click.option("--namespace", "-n", help="Filter by namespace")
@click.option(
    "--limit",
    "-l",
    default=50,
    type=click.IntRange(1, 1000),
    help="Maximum jobs in this page (1-1000)",
)
@click.option(
    "--cursor",
    help=(
        "Read the page after a previous one: the cursor that page printed. "
        "Pass the same filters; a cursor is bound to them"
    ),
)
@pass_config
def queue_list(
    config: Any, region: Any, status: Any, namespace: Any, limit: Any, cursor: Any
) -> None:
    """List jobs in the global queue, one page at a time.

    A page holds up to --limit jobs in the queue's scan order (neither
    newest first nor by priority). When more jobs may match, the table ends
    with the command for the next page, and JSON/YAML output carries the
    page's next_cursor; pass it back with --cursor and the same filters.

    \b
    Examples:
        gco queue list
        gco queue list --region us-east-1 --status queued
        gco queue list -s running
        gco queue list -s running --cursor CURSOR_FROM_THE_PREVIOUS_PAGE
    """
    formatter = get_output_formatter(config)

    try:
        from ..aws_client import get_aws_client

        aws_client = get_aws_client(config)

        # Build query params
        params = {"limit": limit}
        if region:
            params["target_region"] = region
        if status:
            params["status"] = status
        if namespace:
            params["namespace"] = namespace
        if cursor:
            params["cursor"] = cursor

        # The region is a DynamoDB filter, not a transport pin. The global API
        # can serve it; forced regional mode uses the configured default bridge.
        query_region = config.default_region if config.use_regional_api else None
        result = aws_client.call_api(
            method="GET",
            path="/api/v1/queue/jobs",
            region=query_region,
            params=params,
        )

        if config.output_format == "table":
            jobs = result.get("jobs", [])
            next_cursor = result.get("next_cursor")
            if not jobs:
                # An empty page with a cursor is not the end: the scan budget
                # ran out before it found a match.
                formatter.print_info("No jobs in this page" if next_cursor else "No jobs found")
            else:
                print(f"\n  Queued Jobs ({result.get('count', len(jobs))} in this page)")
                print("  " + "-" * 90)
                print(
                    "  JOB ID                               NAME                    "
                    "REGION          STATUS"
                )
                print("  " + "-" * 90)
                for job in jobs:
                    job_id = job.get("job_id", "")[:36]
                    name = job.get("job_name", "")[:22]
                    target = job.get("target_region", "")[:14]
                    job_status = job.get("status", "")[:10]
                    print(f"  {job_id:<36} {name:<23} {target:<15} {job_status}")
            if next_cursor:
                next_page = _next_page_command(region, status, namespace, limit, next_cursor)
                formatter.print_info(f"More jobs may match. Next page: {next_page}")
        else:
            formatter.print(result)

    except Exception as e:
        raise GCOError(f"Failed to list queued jobs: {e}") from e


@queue.command("get")
@click.argument("job_id")
@click.option("--region", "-r", help="Region to query (any region works)")
@pass_config
def queue_get(config: Any, job_id: Any, region: Any) -> None:
    """Get details of a queued job including status history.

    \b
    Examples:
        gco queue get abc123-def456
        gco queue get abc123-def456 --region us-east-1
    """
    formatter = get_output_formatter(config)

    try:
        from ..aws_client import api_path_segment, get_aws_client

        aws_client = get_aws_client(config)

        query_region = region or (config.default_region if config.use_regional_api else None)
        result = aws_client.call_api(
            method="GET",
            path=f"/api/v1/queue/jobs/{api_path_segment(job_id)}",
            region=query_region,
        )

        job = result.get("job", {})

        if config.output_format == "table":
            print(f"\n  Job: {job.get('job_id')}")
            print("  " + "-" * 50)
            print(f"  Name:          {job.get('job_name')}")
            print(f"  Target Region: {job.get('target_region')}")
            print(f"  Namespace:     {job.get('namespace')}")
            print(f"  Status:        {job.get('status')}")
            print(f"  Priority:      {job.get('priority')}")
            print(f"  Submitted:     {job.get('submitted_at')}")
            if job.get("spot_max_price"):
                print(
                    f"  Spot Gate:     {job.get('spot_instance_type')} <= "
                    f"${job.get('spot_max_price')}/hour"
                )
                if job.get("spot_gate_observed_price"):
                    print(
                        f"  Last Price:    ${job.get('spot_gate_observed_price')} "
                        f"(checked {job.get('spot_gate_checked_at')})"
                    )
            if job.get("claimed_by"):
                print(f"  Claimed By:    {job.get('claimed_by')}")
            if job.get("completed_at"):
                print(f"  Completed:     {job.get('completed_at')}")
            if job.get("error_message"):
                print(f"  Error:         {job.get('error_message')}")

            # Show status history
            history = job.get("status_history", [])
            if history:
                print("\n  Status History:")
                for entry in history:
                    ts = entry.get("timestamp", "")[:19]
                    st = entry.get("status", "")
                    msg = entry.get("message", "")[:40]
                    print(f"    [{ts}] {st}: {msg}")
        else:
            formatter.print(result)

    except Exception as e:
        raise GCOError(f"Failed to get job: {e}") from e


@queue.command("cancel")
@click.argument("job_id")
@click.option("--reason", help="Cancellation reason")
@click.option("--region", "-r", help="Region to query (any region works)")
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation")
@pass_config
def queue_cancel(config: Any, job_id: Any, reason: Any, region: Any, yes: Any) -> None:
    """Cancel a job that is still queued, before a region claims it.

    Only a `queued` job can be cancelled. Once a region has claimed it
    (`claimed`, `applying`, `pending`, `running`) or it has finished, the API
    refuses with 409 and the command exits 1.

    \b
    Examples:
        gco queue cancel abc123-def456
        gco queue cancel abc123-def456 --reason "No longer needed"
    """
    formatter = get_output_formatter(config)

    if not yes:
        confirm(f"Cancel job {job_id}?", abort=True)

    try:
        from ..aws_client import api_path_segment, get_aws_client

        aws_client = get_aws_client(config)

        query_region = region or (config.default_region if config.use_regional_api else None)
        params = {}
        if reason:
            params["reason"] = reason

        result = aws_client.call_api(
            method="DELETE",
            path=f"/api/v1/queue/jobs/{api_path_segment(job_id)}",
            region=query_region,
            params=params,
        )

        formatter.print_success(f"Job {job_id} cancelled")
        formatter.print(result)

    except Exception as e:
        raise GCOError(f"Failed to cancel job: {e}") from e


@queue.command("stats")
@click.option("--region", "-r", help="Region to query (any region works)")
@pass_config
def queue_stats(config: Any, region: Any) -> None:
    """Get job queue statistics by region and status.

    \b
    Examples:
        gco queue stats
    """
    formatter = get_output_formatter(config)

    try:
        from ..aws_client import get_aws_client

        aws_client = get_aws_client(config)

        query_region = region or (config.default_region if config.use_regional_api else None)
        result = aws_client.call_api(
            method="GET",
            path="/api/v1/queue/stats",
            region=query_region,
        )

        if config.output_format == "table":
            summary = result.get("summary", {})
            by_region = result.get("by_region", {})

            print("\n  Job Queue Statistics")
            print("  " + "-" * 50)
            print(f"  Total Jobs:   {summary.get('total_jobs', 0)}")
            print(f"  Queued:       {summary.get('total_queued', 0)}")
            print(f"  Running:      {summary.get('total_running', 0)}")

            if by_region:
                print("\n  By Region:")
                print("  REGION          QUEUED  RUNNING  SUCCEEDED  FAILED")
                print("  " + "-" * 55)
                for reg, statuses in by_region.items():
                    queued = statuses.get("queued", 0)
                    running = statuses.get("running", 0)
                    succeeded = statuses.get("succeeded", 0)
                    failed = statuses.get("failed", 0)
                    print(f"  {reg:<15} {queued:>6}  {running:>7}  {succeeded:>9}  {failed:>6}")
        else:
            formatter.print(result)

    except Exception as e:
        raise GCOError(f"Failed to get queue stats: {e}") from e
