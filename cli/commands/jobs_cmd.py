"""Job management commands."""

import logging
import sys
from collections.abc import Iterable, Mapping
from typing import Any

import click

from gco.job_admission import apply_keep_warm, apply_sandbox
from gco.local_zones import apply_local_zone_placement

from ..cluster_tunnel import unreachable_endpoint_hint, via_ssm_options, via_ssm_route
from ..config import GCOConfig
from ..errors import GCOError
from ..jobs import (
    JOBS_PAGE_MAX,
    JobInfo,
    get_job_manager,
    job_status,
    resolve_submission_identity,
)
from ..kubectl_helpers import kubectl_could_not_connect
from ..output import confirm, format_job_table, get_output_formatter
from .capacity_cmd import (
    check_auto_region_data,
    data_inputs,
    data_option,
    data_size_option,
    dataset_option,
    movement_findings,
)
from .queue_cmd import (
    allow_local_zones_option,
    keep_warm_option,
    local_zone_option,
    queue_submit,
    resolve_local_zone_region,
    sandbox_option,
)

logger = logging.getLogger(__name__)

pass_config = click.make_pass_decorator(GCOConfig, ensure=True)


def _resolve_result_namespace(result: Any, fallback: str) -> str:
    """Pick the submitted Job namespace without assuming mapping resources."""
    _job_name, namespace = resolve_submission_identity(result, fallback_namespace=fallback)
    return namespace or fallback


def _resolve_result_job_name(result: Any) -> str | None:
    """Pick the generated/submitted Job name from a submission response."""
    job_name, _namespace = resolve_submission_identity(result)
    return job_name


_NOTHING_TO_WAIT_FOR = (
    "--wait follows a Job or a TrainJob, and this submission created neither; not waiting"
)


def _wait_target(
    result: Any, *, fallback_namespace: str, manifests: Iterable[Any] = ()
) -> tuple[str, str] | None:
    """The Job, else the Kubeflow TrainJob, that ``--wait`` follows.

    A batch Job comes from the submission response. A TrainJob comes from
    the response's resources (API submissions) or, when the response is
    kubectl's text (direct submissions), from the first TrainJob manifest;
    the API never renames a TrainJob. ``wait_for_job`` reads either kind:
    ``get_job`` falls back to the TrainJob when no batch Job has the name.
    Returns ``(name, namespace)``, or None when there is neither.
    """
    job_name = _resolve_result_job_name(result)
    if job_name:
        # The response says where the Job landed (the manifest's namespace
        # wins over --namespace); the fallback covers responses without one.
        return job_name, _resolve_result_namespace(result, fallback=fallback_namespace)

    envelope = result if isinstance(result, Mapping) else {}
    resources = envelope.get("resources")
    candidates = [
        (entry.get("name"), entry.get("namespace"))
        for entry in (resources if isinstance(resources, list) else [])
        if isinstance(entry, Mapping) and str(entry.get("kind", "")).lower() == "trainjob"
    ]
    for manifest in manifests:
        if isinstance(manifest, Mapping) and manifest.get("kind") == "TrainJob":
            metadata = manifest.get("metadata") or {}
            candidates.append((metadata.get("name"), metadata.get("namespace")))
    for name, namespace in candidates:
        if name:
            return str(name), str(namespace or envelope.get("namespace") or fallback_namespace)
    return None


#: ``submit`` / ``submit-direct --wait`` exit status when the job ran and
#: finished with status ``failed``. Distinct from 1 (not submitted, or the wait
#: could not read the job) so a script can tell "do not resubmit, it ran" from
#: "nothing ran"; 2 stays Click's usage error.
EXIT_JOB_FAILED = 3
#: ``--wait`` exit status when the job had not finished by ``--timeout``. The
#: job keeps running; only the wait gave up.
EXIT_WAIT_TIMEOUT = 4


class JobFailedError(GCOError):
    """``--wait``: the job ran and finished with status ``failed``; exits ``EXIT_JOB_FAILED``."""

    exit_code = EXIT_JOB_FAILED


class JobWaitTimeoutError(GCOError):
    """``--wait``: the job had not finished by ``--timeout``; exits ``EXIT_WAIT_TIMEOUT``."""

    exit_code = EXIT_WAIT_TIMEOUT


def _wait_for_submitted_job(
    formatter: Any,
    job_manager: Any,
    *,
    job_name: str,
    namespace: str,
    region: str | None,
    timeout: int,
) -> None:
    """Wait for a submitted job and exit non-zero unless it succeeded.

    The submission already succeeded when this runs, so a failure here is
    reported as what it is (the job failed, the wait timed out, the status
    read failed) rather than as a failed submission. The exit status
    contract is spelled out in the ``submit`` / ``submit-direct`` help.
    """
    formatter.print_info(f"Waiting for job {job_name} to complete...")
    try:
        final_job = job_manager.wait_for_job(
            job_name=job_name,
            namespace=namespace,
            region=region,
            timeout_seconds=timeout,
        )
    except TimeoutError as e:
        raise JobWaitTimeoutError(f"Job {job_name} was submitted but is not finished: {e}") from e
    except Exception as e:
        raise GCOError(f"Job {job_name} was submitted, but waiting for it failed: {e}") from e

    if str(final_job.status).lower() == "failed":
        raise JobFailedError(f"Job {job_name} finished with status: {final_job.status}")
    formatter.print_success(f"Job completed with status: {final_job.status}")


def select_region_by_capacity(
    config: Any,
    formatter: Any,
    hints: Any,
    *,
    data_uris: tuple[str, ...] = (),
    dataset_names: tuple[str, ...] = (),
    data_size_gb: float | None = None,
    subject: str = "Manifest",
) -> str:
    """The Region ``--auto-region`` picks: the deployed Region ranked highest for ``hints``.

    ``hints`` is what the work asks of a Region
    (:class:`cli.capacity.PlacementHints`). Work routed to SageMaker HyperPod
    is ranked only among the Regions where HyperPod is deployed, sized against
    the GPUs it requests, and the ranking raises when no Region qualifies
    rather than naming one where the work could never start. ``data_uris``,
    ``dataset_names`` and ``data_size_gb`` are the ``--data``, ``--dataset``
    and ``--data-size-gb`` inputs, which the EKS ranking weighs.

    The Region is printed with the ranking's reason, and what could not be
    read of the data as warnings, so a caller always learns where the work
    went and why. ``gco jobs submit-sqs``, ``gco dag run`` and ``gco templates
    run`` share this; ``subject`` names what the hints were read from.
    """
    from ..capacity import BACKEND_HYPERPOD, get_capacity_checker

    if hints.backend == BACKEND_HYPERPOD:
        formatter.print_info(
            f"{subject} is routed to SageMaker HyperPod (by {hints.routing}); "
            "ranking the Regions where HyperPod is deployed..."
        )
    else:
        formatter.print_info("Analyzing capacity across regions...")

    inputs = data_inputs(config, data_uris, dataset_names, data_size_gb)
    weighed: dict[str, Any] = {"data": inputs} if inputs else {}
    checker = get_capacity_checker(config)
    recommendation = checker.recommend_region_for_job(
        gpu_required=hints.gpu_count > 0,
        gpu_count=hints.gpu_count,
        backend=hints.backend,
        **weighed,
    )
    region = str(recommendation["region"])
    formatter.print_info(f"Selected region: {region} ({recommendation['reason']})")
    for line in movement_findings(recommendation):
        formatter.print_warning(f"Data movement, {line}")
    for note in recommendation.get("data_locality", {}).get("notes", []):
        formatter.print_warning(f"Input data: {note}")
    return region


@click.group()
@pass_config
def jobs(config: Any) -> None:
    """Manage jobs across GCO clusters."""


@jobs.command("submit")
@click.argument("manifest_path", type=click.Path(exists=True))
@click.option(
    "--namespace",
    "-n",
    help="Fallback namespace for manifests that don't declare their own",
)
@click.option(
    "--region",
    "-r",
    "target_region",
    help=(
        "Region to run the job in, through that Region's API. Without it the request goes to "
        "the global API, where Global Accelerator picks the nearest healthy Region by network "
        "health and proximity, not capacity (the result names it); in regional API mode, to "
        "the default Region"
    ),
)
@click.option("--dry-run", is_flag=True, help="Validate without applying")
@click.option(
    "--check-policy",
    is_flag=True,
    help=(
        "Before submitting, check the manifests against the policy the target "
        "region actually enforces and report anything that would be rejected. "
        "Advisory: findings are printed and submission continues (on stderr with -o json "
        "or -o yaml, so stdout stays the submission document)"
    ),
)
@click.option("--label", "-l", multiple=True, help="Add labels (key=value)")
@sandbox_option
@keep_warm_option
@local_zone_option
@allow_local_zones_option
@click.option(
    "--wait",
    "-w",
    is_flag=True,
    help=(
        "Wait for the Job (or, without one, the Kubeflow TrainJob) to finish; "
        "exits 3 if it fails, 4 on --timeout"
    ),
)
@click.option("--timeout", default=3600, help="Wait timeout in seconds")
@pass_config
def submit_job(
    config: Any,
    manifest_path: Any,
    namespace: Any,
    target_region: Any,
    dry_run: Any,
    check_policy: Any,
    label: Any,
    sandbox: Any,
    keep_warm: Any,
    local_zone: Any,
    allow_local_zones: Any,
    wait: Any,
    timeout: Any,
) -> None:
    """Submit a job to GCO.

    MANIFEST_PATH can be a YAML file or directory containing YAML files.

    \b
    Exit status:
      0  submitted; with --wait, the job succeeded
      1  not submitted, or --wait could not read the job's status
      2  invalid options or arguments
      3  --wait: the job finished with status failed
      4  --wait: the job had not finished when --timeout expired
    """
    formatter = get_output_formatter(config)
    job_manager = get_job_manager(config)

    # Parse and validate labels at the CLI boundary. Silently dropping a
    # malformed value would submit a differently labelled workload than the
    # operator requested; values may still contain additional ``=`` bytes.
    labels = {}
    for lbl in label:
        key, separator, value = lbl.partition("=")
        if not separator or not key:
            raise click.BadParameter(
                "labels must use key=value with a non-empty key",
                param_hint="--label",
            )
        labels[key] = value
    target_region = resolve_local_zone_region(local_zone, target_region)

    if check_policy:
        _run_pre_submit_policy_check(
            config,
            job_manager,
            formatter,
            manifest_path=manifest_path,
            namespace=namespace,
            target_region=target_region,
            sandbox=sandbox,
            keep_warm=keep_warm,
            local_zone=local_zone,
            allow_local_zones=allow_local_zones,
        )

    wait_target: tuple[str, str] | None = None
    try:
        result = job_manager.submit_job(
            manifests=manifest_path,
            namespace=namespace,
            target_region=target_region,
            dry_run=dry_run,
            labels=labels if labels else None,
            sandbox=sandbox,
            keep_warm=keep_warm,
            local_zone=local_zone,
            allow_local_zones=allow_local_zones,
        )

        if dry_run:
            formatter.print_success("Dry run successful - manifests are valid")
        else:
            formatter.print_success("Job submitted successfully")

        # Surface any rename warnings from mapping-shaped API resources.
        # Direct kubectl responses contain strings in ``resources``.
        resources = result.get("resources", []) if isinstance(result, Mapping) else []
        for resource in resources:
            if not isinstance(resource, Mapping):
                continue
            msg = str(resource.get("message", ""))
            if "renamed" in msg.lower() or "still running" in msg.lower():
                formatter.print_warning(msg)

        formatter.print(result)

        # Wait for completion if requested
        if wait and not dry_run:
            wait_target = _wait_target(
                result, fallback_namespace=namespace or config.default_namespace
            )
            if wait_target is None:
                formatter.print_warning(_NOTHING_TO_WAIT_FOR)

    except Exception as e:
        raise GCOError(f"Failed to submit job: {e}") from e

    if wait_target is not None:
        _wait_for_submitted_job(
            formatter,
            job_manager,
            job_name=wait_target[0],
            namespace=wait_target[1],
            region=target_region,
            timeout=timeout,
        )


@jobs.command("submit-direct")
@click.argument("manifest_path", type=click.Path(exists=True))
@click.option("--region", "-r", required=True, help="Target region for direct submission")
@click.option(
    "--namespace",
    "-n",
    help="Fallback namespace for manifests that don't declare their own",
)
@click.option("--dry-run", is_flag=True, help="Validate without applying")
@click.option("--label", "-l", multiple=True, help="Add labels (key=value)")
@sandbox_option
@keep_warm_option
@local_zone_option
@allow_local_zones_option
@click.option(
    "--wait",
    "-w",
    is_flag=True,
    help=(
        "Wait for the Job (or, without one, the Kubeflow TrainJob) to finish; "
        "exits 3 if it fails, 4 on --timeout"
    ),
)
@click.option("--timeout", default=3600, help="Wait timeout in seconds")
@via_ssm_options
@pass_config
def submit_job_direct(
    config: Any,
    manifest_path: Any,
    region: Any,
    namespace: Any,
    dry_run: Any,
    label: Any,
    sandbox: Any,
    keep_warm: Any,
    local_zone: Any,
    allow_local_zones: Any,
    wait: Any,
    timeout: Any,
    via_ssm: Any,
    bastion_ttl_minutes: Any,
    assume_yes: Any,
) -> None:
    """Submit a job directly to a regional cluster using kubectl.

    This bypasses the API Gateway and submits directly to the EKS cluster.

    \b
    REQUIREMENTS:
    - kubectl installed and in PATH
    - EKS access entry configured for your IAM principal
    - AWS credentials with eks:DescribeCluster permission

    \b
    To configure EKS access, run:
        aws eks create-access-entry --cluster-name gco-REGION --principal-arn YOUR_ARN
        aws eks associate-access-policy --cluster-name gco-REGION \\
            --principal-arn YOUR_ARN \\
            --policy-arn arn:<partition>:eks::aws:cluster-access-policy/AmazonEKSClusterAdminPolicy \\
            --access-scope type=cluster

    The EKS API endpoint is private by default, so from outside the VPC pass
    --via-ssm auto (or an SSM-managed instance id): the command then tunnels
    to the endpoint for the submission and closes the tunnel afterwards.

    \b
    Examples:
        gco jobs submit-direct job.yaml --region us-east-1
        gco jobs submit-direct job.yaml -r us-west-2 -n gco-jobs --wait
        gco jobs submit-direct job.yaml -r us-east-1 --via-ssm auto -y

    \b
    Exit status:
      0  submitted; with --wait, the job succeeded
      1  not submitted, or --wait could not read the job's status
      2  invalid options or arguments
      3  --wait: the job finished with status failed
      4  --wait: the job had not finished when --timeout expired
    """
    formatter = get_output_formatter(config)
    job_manager = get_job_manager(config)

    # Parse and validate labels at the CLI boundary. Silently dropping a
    # malformed value would submit a differently labelled workload than the
    # operator requested; values may still contain additional ``=`` bytes.
    labels = {}
    for lbl in label:
        key, separator, value = lbl.partition("=")
        if not separator or not key:
            raise click.BadParameter(
                "labels must use key=value with a non-empty key",
                param_hint="--label",
            )
        labels[key] = value
    region = resolve_local_zone_region(local_zone, region)

    wait_target: tuple[str, str] | None = None
    try:
        # kubectl answers with text, so a TrainJob to follow is named by its
        # manifest; read them before submitting so a read error cannot be
        # reported after a submission that succeeded.
        follow = wait and not dry_run
        manifests_to_follow = job_manager.load_manifests(manifest_path) if follow else []

        formatter.print_info(f"Submitting directly to cluster in {region} via kubectl...")

        with via_ssm_route(
            formatter,
            cluster=f"{config.project_name}-{region}",
            region=region,
            via_ssm=via_ssm,
            bastion_ttl_minutes=bastion_ttl_minutes,
            assume_yes=assume_yes,
        ) as route:
            result = job_manager.submit_job_direct(
                manifests=manifest_path,
                region=region,
                namespace=namespace,
                dry_run=dry_run,
                labels=labels if labels else None,
                sandbox=sandbox,
                keep_warm=keep_warm,
                local_zone=local_zone,
                allow_local_zones=allow_local_zones,
                **route,
            )

        if dry_run:
            formatter.print_success("Dry run successful - manifests are valid")
        else:
            formatter.print_success(f"Job submitted directly to {region}")

        # Surface any warnings (e.g. job was renamed due to name collision)
        # without mutating or assuming the shape of the direct result.
        warnings = result.get("warnings", []) if isinstance(result, Mapping) else []
        for warning in warnings:
            formatter.print_warning(str(warning))

        formatter.print(result)

        # Wait for completion if requested
        if follow:
            wait_target = _wait_target(
                result,
                fallback_namespace=namespace or config.default_namespace,
                manifests=manifests_to_follow,
            )
            if wait_target is None:
                formatter.print_warning(_NOTHING_TO_WAIT_FOR)

    except Exception as e:
        formatter.print_error(f"Failed to submit job directly: {e}")
        if not via_ssm and kubectl_could_not_connect(str(e)):
            formatter.print_info(unreachable_endpoint_hint(region))
        sys.exit(1)

    if wait_target is not None:
        _wait_for_submitted_job(
            formatter,
            job_manager,
            job_name=wait_target[0],
            namespace=wait_target[1],
            region=region,
            timeout=timeout,
        )


@jobs.command("submit-sqs")
@click.argument("manifest_path", type=click.Path(exists=True))
@click.option(
    "--region",
    "-r",
    help="Target region (default: the configured default region; --auto-region picks one "
    "by capacity)",
)
@click.option(
    "--namespace",
    "-n",
    help=(
        "Fallback namespace for manifests that don't declare their own (default: the "
        "configured default namespace, GCO_DEFAULT_NAMESPACE)"
    ),
)
@click.option("--label", "-l", multiple=True, help="Add labels (key=value)")
@click.option("--priority", "-p", default=0, help="Job priority (higher = more important)")
@sandbox_option
@keep_warm_option
@local_zone_option
@allow_local_zones_option
@click.option(
    "--auto-region",
    is_flag=True,
    help=(
        "Auto-select optimal region based on capacity (a manifest routed to SageMaker "
        "HyperPod is placed only where HyperPod is deployed); ignored with --region"
    ),
)
@data_option
@dataset_option
@data_size_option
@pass_config
def submit_job_sqs(
    config: Any,
    manifest_path: Any,
    region: Any,
    namespace: Any,
    label: Any,
    priority: Any,
    sandbox: Any,
    keep_warm: Any,
    local_zone: Any,
    allow_local_zones: Any,
    auto_region: Any,
    data_uris: tuple[str, ...],
    dataset_names: tuple[str, ...],
    data_size_gb: float | None,
) -> None:
    """Submit a job to a regional SQS queue for processing.

    \b
    This is the recommended way to submit jobs as it:
    - Decouples submission from processing
    - Enables KEDA-based autoscaling
    - Provides better fault tolerance

    If --auto-region is specified, the CLI will analyze capacity across all
    regions and submit to the optimal one. A manifest routed to SageMaker
    HyperPod (the gco-hyperpod Kueue queue label, or a node selector for
    gco.aws/capacity-provider=hyperpod) is placed only in a Region where
    HyperPod is deployed, ranked on that cluster's health and whether its GPU
    pool fits the GPUs the manifest requests; the command fails when no such
    Region exists rather than queueing the job where it could never start.

    With --auto-region, --data (an S3 URI) and --dataset (a gco datasets
    dataset) name the input the job reads, and the ranking weighs what each
    Region would have to move of it, as gco capacity recommend-region does.

    \b
    Examples:
        gco jobs submit-sqs job.yaml --region us-east-1
        gco jobs submit-sqs job.yaml --auto-region
        gco jobs submit-sqs job.yaml --auto-region --data s3://my-training-data/tokens/
        gco jobs submit-sqs job.yaml -r us-west-2 --priority 10
    """
    formatter = get_output_formatter(config)
    job_manager = get_job_manager(config)

    # Parse and validate labels at the CLI boundary. Silently dropping a
    # malformed value would submit a differently labelled workload than the
    # operator requested; values may still contain additional ``=`` bytes.
    labels = {}
    for lbl in label:
        key, separator, value = lbl.partition("=")
        if not separator or not key:
            raise click.BadParameter(
                "labels must use key=value with a non-empty key",
                param_hint="--label",
            )
        labels[key] = value
    check_auto_region_data(auto_region, data_uris, dataset_names, data_size_gb)
    # A --local-zone names its Region, so --auto-region has nothing to choose.
    region = resolve_local_zone_region(local_zone, region)

    try:
        # Auto-select region if requested
        if auto_region and not region:
            from ..capacity import manifest_placement

            # Read the manifest first: a Job routed to SageMaker HyperPod can
            # only run where HyperPod is deployed, so the ranking is limited
            # to those Regions and sized against the GPUs the Job requests.
            region = select_region_by_capacity(
                config,
                formatter,
                manifest_placement(job_manager.load_manifests(manifest_path)),
                data_uris=data_uris,
                dataset_names=dataset_names,
                data_size_gb=data_size_gb,
            )
        elif not region:
            region = config.default_region

        formatter.print_info(f"Submitting job to SQS queue in {region}...")

        result = job_manager.submit_job_sqs(
            manifests=manifest_path,
            region=region,
            namespace=namespace,
            labels=labels if labels else None,
            priority=priority,
            sandbox=sandbox,
            keep_warm=keep_warm,
            local_zone=local_zone,
            allow_local_zones=allow_local_zones,
        )

        formatter.print_success(f"Job queued successfully in {region}")
        formatter.print(result)

    except Exception as e:
        raise GCOError(f"Failed to submit job to SQS: {e}") from e


@jobs.command("queue-status")
@click.option("--region", "-r", help="Specific region to check")
@click.option("--all-regions", "-a", is_flag=True, help="Check all regions")
@pass_config
def queue_status(config: Any, region: Any, all_regions: Any) -> None:
    """Show job queue status across regions.

    Displays the number of pending, in-flight, and failed messages
    in the job queues. With -o json/yaml, --all-regions prints one list of
    the per-region statuses (empty when no region could be read). A region
    that cannot be read fails the command (exit 1): the other regions are
    still printed and each unreadable region is named on stderr.

    \b
    Examples:
        gco jobs queue-status --region us-east-1
        gco jobs queue-status --all-regions
        gco -o json jobs queue-status --all-regions
    """
    formatter = get_output_formatter(config)
    job_manager = get_job_manager(config)

    unread: list[tuple[str, Exception]] = []
    try:
        if all_regions:
            from ..aws_client import get_aws_client

            aws_client = get_aws_client(config)
            stacks = aws_client.discover_regional_stacks()

            results = []
            for stack_region in stacks:
                try:
                    status = job_manager.get_queue_status(stack_region)
                    results.append(status)
                except Exception as e:
                    logger.debug("Failed to get queue status for %s: %s", stack_region, e)
                    unread.append((stack_region, e))

            if not results:
                formatter.print_warning("No queue status available")
            if config.output_format != "table":
                # One document in every machine mode: the per-region statuses,
                # an empty list when no region answered.
                formatter.print(results)
            elif results:
                # Format as table
                print("\n  REGION          PENDING  IN-FLIGHT  DELAYED  DLQ")
                print("  " + "-" * 55)
                for r in results:
                    dlq = r.get("dlq_messages", 0)
                    print(
                        f"  {r['region']:<15} {r['messages_available']:>7}  "
                        f"{r['messages_in_flight']:>9}  {r['messages_delayed']:>7}  {dlq:>3}"
                    )
            # A region that could not be read is not a region with an empty
            # queue: name it after the others and fail, as `gco jobs list
            # --all-regions` does.
            for unread_region, error in unread:
                formatter.print_error(f"{unread_region}: {error}")
        else:
            target_region = region or config.default_region
            status = job_manager.get_queue_status(target_region)
            formatter.print(status)

    except Exception as e:
        raise GCOError(f"Failed to get queue status: {e}") from e

    if unread:
        sys.exit(1)


@jobs.command("list")
@click.option("--namespace", "-n", help="Filter by namespace")
@click.option("--region", "-r", help="Target region (required unless --all-regions)")
@click.option(
    "--status",
    "-s",
    type=click.Choice(["pending", "running", "succeeded", "failed"]),
    help="Filter by status (the status gco jobs get reports)",
)
@click.option("--all-regions", "-a", is_flag=True, help="Query all regions via global API")
@click.option(
    "--limit",
    "-l",
    default=50,
    type=click.IntRange(min=1),
    help=(
        f"Maximum jobs to return, newest first (at most {JOBS_PAGE_MAX} with --all-regions; "
        "with --region, read across as many API pages as needed)"
    ),
)
@pass_config
def list_jobs(
    config: Any, namespace: Any, region: Any, status: Any, all_regions: Any, limit: Any
) -> None:
    """List jobs in GCO clusters.

    You must specify either --region for a specific cluster or --all-regions
    to query all clusters via the global aggregation API. A region that
    cannot be read fails the command (exit 1): with --region the error is
    printed on stderr; with --all-regions the other regions' jobs are still
    printed and each unreadable region is listed under "errors" (named on
    stderr in table mode).

    \b
    Examples:
        gco jobs list --region us-east-1
        gco jobs list --all-regions
        gco jobs list -r us-west-2 -n gco-jobs --status running
    """
    formatter = get_output_formatter(config)
    job_manager = get_job_manager(config)

    # Require explicit region or --all-regions
    if not region and not all_regions:
        formatter.print_error("You must specify --region or --all-regions")
        formatter.print_info("  Use --region/-r to query a specific cluster")
        formatter.print_info("  Use --all-regions/-a to query all clusters")
        sys.exit(1)

    # The global API answers in one page and refuses a larger limit (HTTP
    # 400); the single-Region list reads pages of the same size until --limit.
    if all_regions and limit > JOBS_PAGE_MAX:
        formatter.print_error(f"--limit can be at most {JOBS_PAGE_MAX} with --all-regions")
        formatter.print_info("  Use --region/-r to read more jobs from one cluster")
        sys.exit(1)

    unread_regions = False
    try:
        if all_regions:
            # Use global aggregation API
            result = job_manager.list_jobs_global(
                namespace=namespace,
                status=status,
                limit=limit,
            )

            if config.output_format == "table":
                # Print summary
                print("\n  Global Jobs Summary")
                print("  " + "-" * 50)
                print(f"  Total jobs: {result.get('total', 0)}")
                print(f"  Regions queried: {result.get('regions_queried', 0)}")
                print(f"  Regions successful: {result.get('regions_successful', 0)}")

                # Print region summaries
                if result.get("region_summaries"):
                    print("\n  REGION          COUNT  TOTAL")
                    print("  " + "-" * 35)
                    for r in result["region_summaries"]:
                        print(f"  {r['region']:<15} {r['count']:>5}  {r['total']:>5}")

                # Print jobs
                jobs_data = result.get("jobs", [])
                if jobs_data:
                    print(
                        "\n  NAME                           NAMESPACE       REGION          STATUS"
                    )
                    print("  " + "-" * 75)
                    for job in jobs_data[:limit]:
                        name = job.get("metadata", {}).get("name", "")[:30]
                        ns = job.get("metadata", {}).get("namespace", "")[:14]
                        job_region = job.get("_source_region", "")[:14]
                        verdict = job_status(job)[:10]
                        print(f"  {name:<30} {ns:<15} {job_region:<15} {verdict}")

                # Print errors if any
                if result.get("errors"):
                    print("\n  Errors:")
                    for err in result["errors"]:
                        formatter.print_warning(f"  {err['region']}: {err['error']}")
            else:
                formatter.print(result)
            # A region the aggregator could not read is not a region with no
            # jobs: report the others, then fail like `gco costs workloads`.
            unread_regions = bool(result.get("errors"))
        else:
            # Query specific region
            jobs_list = job_manager.list_jobs(
                region=region,
                namespace=namespace,
                status=status,
                all_regions=False,
                limit=limit,
            )

            if config.output_format == "table":
                print(format_job_table(jobs_list))
            else:
                formatter.print(jobs_list)

    except Exception as e:
        raise GCOError(f"Failed to list jobs: {e}") from e

    if unread_regions:
        sys.exit(1)


def _print_job_placement(job: JobInfo) -> None:
    """Print where the job's pods landed, and on what hardware.

    The wide generic table renders ``node_labels``/``nodes`` as placeholders,
    so the hardware — the reason those fields exist — gets its own block.
    """
    if not job.nodes and not job.node_name:
        return

    print("\n  Placement")
    print("  " + "-" * 78)
    print("  NODE                                      INSTANCE TYPE     CAPACITY   PODS")
    print("  " + "-" * 78)
    for node in job.nodes or [{"name": job.node_name, "pods": []}]:
        name = str(node.get("name") or "-")[:40]
        instance_type = str(node.get("instance_type") or "-")[:17]
        capacity_type = str(node.get("capacity_type") or "-")[:10]
        pod_count = len(node.get("pods") or [])
        print(f"  {name:<41} {instance_type:<17} {capacity_type:<10} {pod_count}")

    if job.node_labels:
        for key in sorted(job.node_labels):
            print(f"    {key}: {job.node_labels[key]}")


def _print_keep_warm_idle(job: JobInfo) -> None:
    """Print the keep-warm GPU node idle time this Job's pods left behind.

    One row per interval the health monitor recorded on the Job: the node,
    when it went idle, when the next pod took it or it was reclaimed, and the
    seconds in between. An interval still open has no end yet.
    """
    summary = job.keep_warm or {}
    records = [entry for entry in summary.get("idle") or [] if isinstance(entry, dict)]
    if not records:
        return
    print("\n  Keep-warm idle time")
    print("  " + "-" * 78)
    print("  NODE                          INSTANCE TYPE  SINCE                 SECONDS  ENDED BY")
    print("  " + "-" * 78)
    for entry in records:
        name = str(entry.get("node") or "-")[:29]
        instance_type = str(entry.get("instance_type") or "-")[:14]
        since = str(entry.get("since") or "-")[:21]
        seconds = str(entry["seconds"]) if entry.get("until") else "-"
        ended_by = str(entry.get("ended_by") or "still idle")
        print(f"  {name:<29} {instance_type:<14} {since:<21} {seconds:<8} {ended_by}")
    open_note = " (one or more still open)" if summary.get("open") else ""
    print(f"  Closed idle time: {summary.get('idle_seconds', 0)} s{open_note}")


def _print_job_ending(job: JobInfo) -> None:
    """Print the condition Kubernetes ended the Job with, and its backoff limit.

    The condition's type and reason (``Failed: BackoffLimitExceeded``), when
    it turned true, and its message, which for a ``PodFailurePolicy`` failure
    names the pod, the container and the exit code. Nothing is printed while
    the Job has not ended.
    """
    condition = job.terminal_condition
    if not condition:
        return
    print("\n  How the Job ended")
    print("  " + "-" * 78)
    since = condition.get("lastTransitionTime")
    reason = condition.get("reason") or "no reason"
    print(f"  {condition.get('type')}: {reason}" + (f" at {since}" if since else ""))
    if condition.get("message"):
        print(f"  {condition['message']}")
    if job.backoff_limit is not None:
        print(f"  Backoff limit: {job.backoff_limit} (failed pods: {job.failed_pods})")


def _container_ending(record: dict[str, Any]) -> str:
    """How a recorded pod's containers ended, as one short cell.

    The first container that exited non-zero (or was killed by a signal)
    speaks for the pod; else the first container. ``OOMKilled (137)``,
    ``Error (1)``, ``running`` for one deleted before it exited.
    """
    containers = [c for c in record.get("containers") or [] if isinstance(c, dict)]
    failing = [
        c
        for c in containers
        if c.get("state") == "terminated" and (c.get("exitCode") or c.get("signal"))
    ]
    container = (failing or containers or [{}])[0]
    state = container.get("state")
    if state == "terminated":
        exit_code = container.get("exitCode")
        reason = container.get("reason") or "exited"
        return f"{reason} ({exit_code})" if exit_code is not None else str(reason)
    if state == "waiting":
        return f"waiting: {container.get('reason') or '?'}"
    return str(state or "-")


def _print_pod_terminations(summary: dict[str, Any] | None) -> None:
    """Print how each recorded pod ended: the records the health monitor keeps on the Job.

    One row per pod that did not simply succeed, oldest first, with the EC2
    instance it ran on (or the node name when the name is not an instance),
    the instance type, the pod phase, how its containers ended and when. A
    disruption and a pod-level reason (``Evicted``, ``DeadlineExceeded``)
    follow as notes, then how many records the Job could not keep.
    """
    records = [r for r in (summary or {}).get("pods") or [] if isinstance(r, dict)]
    omitted = (summary or {}).get("omitted") or 0
    if not records and not omitted:
        return
    print("\n  How pods ended (kept on the Job)")
    print("  " + "-" * 126)
    print(
        "  POD                                 INSTANCE             TYPE          "
        "PHASE      CONTAINERS              ENDED"
    )
    print("  " + "-" * 126)
    notes: list[str] = []
    for record in records:
        name = str(record.get("name") or "-")
        instance = str(record.get("instance_id") or record.get("node") or "-")[:20]
        instance_type = str(record.get("instance_type") or "-")[:13]
        phase = str(record.get("phase") or "-")[:10]
        ended = str(record.get("ended_at") or "-")
        print(
            f"  {name[:35]:<35} {instance:<20} {instance_type:<13} {phase:<10} "
            f"{_container_ending(record)[:23]:<23} {ended}"
        )
        disruption = record.get("disruption_target")
        if isinstance(disruption, dict):
            notes.append(
                f"{name}: disrupted, {disruption.get('reason') or 'no reason'}"
                f" ({disruption.get('message') or 'no message'})"
            )
        if record.get("reason"):
            notes.append(f"{name}: {record['reason']} ({record.get('message') or 'no message'})")
    for note in notes:
        print(f"  ⚠ {note}")
    if omitted:
        print(
            f"  {omitted} earlier pod(s) are not listed: the Job keeps the records of the "
            "pods that ended last, up to 100 and 64 KiB."
        )


def _print_unscheduled_pods(job: JobInfo) -> None:
    """Print the pods that have no node yet, and why Kubernetes says so.

    The Job's ``status`` says ``running`` as long as a pod exists, placed or
    not; this block is what tells an operator the run is actually waiting on
    capacity. Absent (not zero) counts come from a bridge that predates the
    fields, so nothing is printed rather than a wrong verdict.
    """
    if not job.unscheduled_pods and not job.unscheduled:
        return
    print("\n  Unscheduled pods")
    print("  " + "-" * 78)
    entries = job.unscheduled or [{}] * (job.unscheduled_pods or 0)
    for pod in entries:
        name = str(pod.get("name") or "-")[:60]
        phase = str(pod.get("phase") or "-")
        reason = str(pod.get("reason") or "-")
        print(f"  {name:<61} {phase}")
        print(f"    reason: {reason}")
        if pod.get("since"):
            print(f"    since: {pod['since']}")
        if pod.get("message"):
            print(f"    message: {pod['message']}")


@jobs.command("get")
@click.argument("job_name")
@click.option("--namespace", "-n", default="gco-jobs", help="Job namespace")
@click.option("--region", "-r", required=True, help="Job region (required)")
@pass_config
def get_job(config: Any, job_name: Any, namespace: Any, region: Any) -> None:
    """Get details of a specific job.

    Reports the node each pod landed on along with that node's instance type
    and spot/on-demand capacity type, so a job authorized to run on a set of
    interchangeable instance types shows which one it actually used. Pods that
    have no node yet are listed with the scheduler's own reason, so a Job that
    is waiting on capacity is distinguishable from one that is training.

    Each pod that ended other than by succeeding is listed with how it ended:
    its phase, the EC2 instance and instance type it ran on, its containers'
    reason and exit code (OOMKilled (137), Error (1)), and any disruption
    (EvictionByEvictionAPI for a drain). The health monitor keeps this on the
    Job, so it is there after the pods, their nodes and their events are gone.

    A Job that has ended also shows why Kubernetes ended it: the Failed or
    Complete condition's reason (BackoffLimitExceeded, PodFailurePolicy,
    DeadlineExceeded), its message and when, and the Job's backoff limit next
    to its failed pods. The condition stays on the Job after its events
    expire.

    \b
    Examples:
        gco jobs get my-job --region us-east-1
        gco jobs get training-job -r us-west-2 -n ml-jobs
    """
    formatter = get_output_formatter(config)
    job_manager = get_job_manager(config)

    try:
        job = job_manager.get_job(job_name, namespace, region)
        if job:
            formatter.print(job)
            if config.output_format == "table" and isinstance(job, JobInfo):
                _print_job_placement(job)
                _print_unscheduled_pods(job)
                _print_keep_warm_idle(job)
                _print_job_ending(job)
                _print_pod_terminations(job.pod_terminations)
        else:
            raise GCOError(f"Job {job_name} not found")
    except GCOError:
        raise
    except Exception as e:
        raise GCOError(f"Failed to get job: {e}") from e


@jobs.command("logs")
@click.argument("job_name")
@click.option("--namespace", "-n", default="gco-jobs", help="Job namespace")
@click.option("--region", "-r", required=True, help="Job region (required)")
@click.option("--tail", "-t", default=100, help="Number of lines to show")
@click.option(
    "--since", "-s", default=24, type=int, help="Hours to look back in CloudWatch (default: 24)"
)
@click.option(
    "--container",
    "-c",
    help="Container to read in a multi-container pod (default: the pod's first container)",
)
@click.option(
    "--node",
    default=0,
    type=int,
    help="Node rank to fetch for a distributed TrainJob (default: 0)",
)
@pass_config
def get_logs(
    config: Any,
    job_name: Any,
    namespace: Any,
    region: Any,
    tail: Any,
    since: Any,
    container: Any,
    node: Any,
) -> None:
    """Get logs from a job.

    Fetches logs from the Kubernetes API if the pod is still running.
    If the pod is gone, falls back to CloudWatch Logs automatically: the
    newest --tail lines from this job's pods in --namespace (and only the
    --container stream when given). Use --since to control how far back
    CloudWatch searches.

    Kubeflow TrainJobs are resolved automatically; use --node to pick a
    node rank other than 0.

    \b
    Examples:
        gco jobs logs my-job --region us-east-1
        gco jobs logs training-job -r us-west-2 -n ml-jobs --tail 500
        gco jobs logs old-job -r us-east-1 --since 72
        gco jobs logs multi-container-job -r us-east-1 --container sidecar
        gco jobs logs my-trainjob -r us-east-1 --node 1
    """
    job_manager = get_job_manager(config)

    try:
        logs = job_manager.get_job_logs(
            job_name,
            namespace,
            region,
            tail_lines=tail,
            since_hours=since,
            node=node,
            container=container,
        )
        print(logs)
    except Exception as e:
        raise GCOError(f"Failed to get logs: {e}") from e


@jobs.command("delete")
@click.argument("job_name")
@click.option("--namespace", "-n", default="gco-jobs", help="Job namespace")
@click.option("--region", "-r", required=True, help="Job region (required)")
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation")
@pass_config
def delete_job(config: Any, job_name: Any, namespace: Any, region: Any, yes: Any) -> None:
    """Delete a job.

    \b
    Examples:
        gco jobs delete my-job --region us-east-1
        gco jobs delete old-job -r us-west-2 -n ml-jobs -y
    """
    formatter = get_output_formatter(config)
    job_manager = get_job_manager(config)

    if not yes:
        confirm(
            f"Delete job {job_name} in namespace {namespace} ({region})?",
            abort=True,
            err=config.output_format != "table",
        )

    try:
        result = job_manager.delete_job(job_name, namespace, region)
        if config.output_format == "table":
            formatter.print_success(f"Job {job_name} deleted")
        else:
            formatter.print(
                {
                    **result,
                    "deleted": True,
                    "job_name": job_name,
                    "namespace": namespace,
                    "region": region,
                }
            )
    except Exception as e:
        raise GCOError(f"Failed to delete job: {e}") from e


@jobs.command("events")
@click.argument("job_name")
@click.option("--namespace", "-n", default="gco-jobs", help="Job namespace")
@click.option("--region", "-r", required=True, help="Job region (required)")
@pass_config
def get_job_events(config: Any, job_name: Any, namespace: Any, region: Any) -> None:
    """Get Kubernetes events for a job, its pods, and the nodes they ran on.

    Shows the job's own events, the events of every pod it has had (including
    pods an eviction already deleted), and the events of each pod's Node and
    Karpenter NodeClaim, where the cause of a node's departure is recorded
    (SpotInterrupted, InstanceTerminating, DisruptionTerminating, ...).
    Useful for debugging scheduling issues, resource problems, startup
    failures, and interrupted runs.

    \b
    Examples:
        gco jobs events my-job --region us-east-1
        gco jobs events training-job -n ml-jobs -r us-west-2
    """
    formatter = get_output_formatter(config)
    job_manager = get_job_manager(config)

    try:
        result = job_manager.get_job_events(job_name, namespace, region)

        if config.output_format == "table":
            events = result.get("events", [])
            scope = result.get("scope") or {}
            if not events:
                formatter.print_info("No events found for this job")
                _print_job_event_scope_notes(formatter, scope)
                return

            print(f"\n  Events for {job_name} ({result.get('count', 0)} total)")
            print("  " + "-" * 100)
            for event in events:
                event_type = event.get("type") or "Normal"
                involved = event.get("involvedObject") or {}
                target = f"{involved.get('kind') or '?'}/{involved.get('name') or '?'}"[:34]
                reason = (event.get("reason") or "")[:20]
                message = (event.get("message") or "")[:50]
                timestamp = (
                    event.get("lastTimestamp")
                    or event.get("firstTimestamp")
                    or event.get("eventTime")
                    or ""
                )[:19]
                marker = "⚠" if event_type == "Warning" else "✓"
                print(f"  {marker} [{timestamp}] {target:<34} {reason:<20} {message}")
            _print_job_event_scope_notes(formatter, scope)
        else:
            formatter.print(result)

    except Exception as e:
        raise GCOError(f"Failed to get job events: {e}") from e


def _print_job_event_scope_notes(formatter: Any, scope: dict[str, Any]) -> None:
    """Say what the events read covered beyond the live pods, and what it could not.

    The table above lists events by involved object; these notes explain
    where a ``Pod/…`` row for a pod that no longer exists came from, and name
    any Node / NodeClaim lookup the cluster refused, so an empty node section
    reads as "not resolved" rather than "nothing happened".
    """
    deleted_pods = scope.get("deleted_pods") or []
    if deleted_pods:
        formatter.print_info(
            "Includes events of pods that no longer exist: " + ", ".join(deleted_pods)
        )
    for error in scope.get("errors") or []:
        formatter.print_warning(f"Lookup failed: {error}")


@jobs.command("pods")
@click.argument("job_name")
@click.option("--namespace", "-n", default="gco-jobs", help="Job namespace")
@click.option("--region", "-r", required=True, help="Job region (required)")
@pass_config
def get_job_pods(config: Any, job_name: Any, namespace: Any, region: Any) -> None:
    """Get pod details for a job.

    Shows all pods created by the job with their status, node placement,
    the instance type each node is, and container information.

    Then, from the record the health monitor keeps on the Job, how each pod
    that did not simply succeed ended, including pods that no longer exist:
    the EC2 instance it ran on, its containers' reason and exit code, and
    any disruption. A Job whose pods went with their nodes still answers.

    \b
    Examples:
        gco jobs pods my-job -r us-east-1
        gco jobs pods training-job -n ml-jobs -r us-west-2
    """
    formatter = get_output_formatter(config)
    job_manager = get_job_manager(config)

    try:
        result = job_manager.get_job_pods(job_name, namespace, region)

        if config.output_format == "table":
            pods = result.get("pods", [])
            terminations = result.get("pod_terminations")
            if not pods:
                formatter.print_info("No pods found for this job")
                _print_pod_terminations(terminations if isinstance(terminations, dict) else None)
                return

            print(f"\n  Pods for {job_name} ({result.get('count', 0)} total)")
            print("  " + "-" * 98)
            print(
                "  NAME                                    NODE                    "
                "INSTANCE TYPE     STATUS       RESTARTS"
            )
            print("  " + "-" * 98)
            disruptions: list[str] = []
            for pod in pods:
                metadata = pod.get("metadata", {})
                status = pod.get("status", {})
                name = (metadata.get("name") or "")[:40]
                node = (pod.get("spec", {}).get("nodeName") or "")[:22]
                node_info = pod.get("node") or {}
                instance_type = str(node_info.get("instance_type") or "-")[:17]
                # A pod with a deletionTimestamp is on its way out whatever its
                # phase still says; kubectl shows the same.
                phase = (
                    "Terminating"
                    if metadata.get("deletionTimestamp")
                    else (status.get("phase") or "Unknown")
                )[:12]
                restarts = sum(
                    c.get("restartCount", 0) for c in (status.get("containerStatuses") or [])
                )
                print(f"  {name:<40} {node:<23} {instance_type:<17} {phase:<12} {restarts}")
                disruption = status.get("disruptionTarget")
                if disruption:
                    disruptions.append(
                        f"{metadata.get('name')}: {disruption.get('reason') or 'disruption'}"
                        f" ({disruption.get('message') or 'no message'})"
                    )
            for line in disruptions:
                formatter.print_warning(f"Being disrupted: {line}")
            _print_pod_terminations(terminations if isinstance(terminations, dict) else None)
        else:
            formatter.print(result)

    except Exception as e:
        raise GCOError(f"Failed to get job pods: {e}") from e


@jobs.command("pod-logs")
@click.argument("job_name")
@click.argument("pod_name")
@click.option("--namespace", "-n", default="gco-jobs", help="Job namespace")
@click.option("--region", "-r", required=True, help="Job region (required)")
@click.option("--tail", "-t", default=100, help="Number of lines to show")
@click.option("--container", "-c", help="Container name (for multi-container pods)")
@pass_config
def get_pod_logs_cmd(
    config: Any,
    job_name: Any,
    pod_name: Any,
    namespace: Any,
    region: Any,
    tail: Any,
    container: Any,
) -> None:
    """Get logs from a specific pod of a job.

    Use 'gco jobs pods' first to list available pods, then use this
    command to get logs from a specific pod.

    \b
    Examples:
        gco jobs pod-logs my-job my-job-abc123 -r us-east-1
        gco jobs pod-logs training-job training-job-xyz789 -r us-west-2 --tail 500
        gco jobs pod-logs multi-job multi-job-pod1 -r us-east-1 --container sidecar
    """
    formatter = get_output_formatter(config)
    job_manager = get_job_manager(config)

    try:
        result = job_manager.get_pod_logs(
            job_name=job_name,
            pod_name=pod_name,
            namespace=namespace,
            region=region,
            tail_lines=tail,
            container=container,
        )

        # Print logs directly
        logs = result.get("logs", "")
        if logs:
            print(logs)
        else:
            formatter.print_info("No logs available")

    except Exception as e:
        raise GCOError(f"Failed to get pod logs: {e}") from e


@jobs.command("metrics")
@click.argument("job_name")
@click.option("--namespace", "-n", default="gco-jobs", help="Job namespace")
@click.option("--region", "-r", required=True, help="Job region (required)")
@pass_config
def get_job_metrics(config: Any, job_name: Any, namespace: Any, region: Any) -> None:
    """Get resource usage metrics for a job.

    Shows CPU and memory usage for all pods in the job. Requires
    metrics-server to be installed in the cluster.

    \b
    Examples:
        gco jobs metrics my-job --region us-east-1
        gco jobs metrics training-job -n ml-jobs -r us-west-2
    """
    formatter = get_output_formatter(config)
    job_manager = get_job_manager(config)

    try:
        result = job_manager.get_job_metrics(job_name, namespace, region)

        if config.output_format == "table":
            summary = result.get("summary", {})
            pods = result.get("pods", [])

            print(f"\n  Resource Metrics for {job_name}")
            print("  " + "-" * 50)
            print(f"  Total CPU: {summary.get('total_cpu_millicores', 0)}m")
            print(f"  Total Memory: {summary.get('total_memory_mib', 0):.1f} MiB")
            print(f"  Pod Count: {summary.get('pod_count', 0)}")

            if pods:
                print("\n  POD                                     CPU(m)    MEMORY(MiB)")
                print("  " + "-" * 65)
                for pod in pods:
                    pod_name = pod.get("pod_name", "")[:40]
                    cpu = sum(c.get("cpu_millicores", 0) for c in pod.get("containers", []))
                    mem = sum(c.get("memory_mib", 0) for c in pod.get("containers", []))
                    print(f"  {pod_name:<40} {cpu:>6}    {mem:>10.1f}")
        else:
            formatter.print(result)

    except Exception as e:
        raise GCOError(f"Failed to get job metrics: {e}") from e


@jobs.command("retry")
@click.argument("job_name")
@click.option("--namespace", "-n", default="gco-jobs", help="Job namespace")
@click.option("--region", "-r", required=True, help="Job region (required)")
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation")
@pass_config
def retry_job(config: Any, job_name: Any, namespace: Any, region: Any, yes: Any) -> None:
    """Retry a failed job.

    Creates a new job from the failed job's spec with a new name.
    The original job is preserved for debugging.

    \b
    Examples:
        gco jobs retry failed-job --region us-east-1
        gco jobs retry training-job -n ml-jobs -r us-west-2 -y
    """
    formatter = get_output_formatter(config)
    job_manager = get_job_manager(config)

    if not yes:
        confirm(f"Retry job {job_name} in namespace {namespace} ({region})?", abort=True)

    try:
        result = job_manager.retry_job(job_name, namespace, region)
        # The API answers 201 only when it created the retry Job; a refusal
        # raises with the server's validation errors, reported below.
        formatter.print_success(f"Job retry created: {result.get('new_job')}")
        formatter.print(result)

    except Exception as e:
        raise GCOError(f"Failed to retry job: {e}") from e


@jobs.command("bulk-delete")
@click.option("--namespace", "-n", help="Filter by namespace")
@click.option(
    "--status",
    "-s",
    type=click.Choice(["completed", "succeeded", "failed"]),
    help="Filter by status (completed is a synonym of succeeded)",
)
@click.option("--older-than-days", "-d", type=int, help="Delete jobs older than N days")
@click.option("--label-selector", "-l", help="Kubernetes label selector")
@click.option("--region", "-r", help="Target region (required unless --all-regions)")
@click.option("--all-regions", "-a", is_flag=True, help="Delete across all regions")
@click.option("--dry-run", is_flag=True, default=True, help="Only show what would be deleted")
@click.option("--execute", is_flag=True, help="Actually delete (disables dry-run)")
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation")
@pass_config
def bulk_delete_jobs(
    config: Any,
    namespace: Any,
    status: Any,
    older_than_days: Any,
    label_selector: Any,
    region: Any,
    all_regions: Any,
    dry_run: Any,
    execute: Any,
    yes: Any,
) -> None:
    """Bulk delete jobs based on filters.

    You must specify either --region for a specific cluster or --all-regions
    to delete across all clusters.

    By default runs in dry-run mode. Use --execute to actually delete.

    \b
    Examples:
        gco jobs bulk-delete --region us-east-1 --status completed --older-than-days 7
        gco jobs bulk-delete -r us-west-2 -n gco-jobs -s failed --execute -y
        gco jobs bulk-delete --all-regions --status failed --older-than-days 30 --execute
    """
    formatter = get_output_formatter(config)
    job_manager = get_job_manager(config)

    # Require explicit region or --all-regions
    if not region and not all_regions:
        formatter.print_error("You must specify --region or --all-regions")
        formatter.print_info("  Use --region/-r to delete from a specific cluster")
        formatter.print_info("  Use --all-regions/-a to delete across all clusters")
        sys.exit(1)

    # --execute disables dry-run
    if execute:
        dry_run = False

    if not dry_run and not yes:
        scope = f"region {region}" if region else "ALL regions"
        confirm(f"This will permanently delete matching jobs in {scope}. Continue?", abort=True)

    try:
        if region:
            # Single region delete
            result = job_manager.bulk_delete_jobs(
                namespace=namespace,
                status=status,
                older_than_days=older_than_days,
                label_selector=label_selector,
                region=region,
                dry_run=dry_run,
            )
        else:
            # Global delete across all regions
            result = job_manager.bulk_delete_global(
                namespace=namespace,
                status=status,
                older_than_days=older_than_days,
                label_selector=label_selector,
                dry_run=dry_run,
            )

        if dry_run:
            formatter.print_info("DRY RUN - No jobs were deleted")
            formatter.print_info(f"Would delete {result.get('total_matched', 0)} jobs")
        else:
            formatter.print_success(
                f"Deleted {result.get('deleted_count', result.get('total_deleted', 0))} jobs"
            )

        formatter.print(result)

    except Exception as e:
        raise GCOError(f"Failed to bulk delete jobs: {e}") from e


@jobs.command("health")
@click.option("--region", "-r", help="Target region (required unless --all-regions)")
@click.option("--all-regions", "-a", is_flag=True, help="Get health across all regions")
@pass_config
def job_health(config: Any, region: Any, all_regions: Any) -> None:
    """Get health status of GCO clusters.

    You must specify either --region for a specific cluster or --all-regions
    to get health status across all clusters.

    \b
    Examples:
        gco jobs health --region us-east-1
        gco jobs health --all-regions
    """
    formatter = get_output_formatter(config)
    job_manager = get_job_manager(config)

    # Require explicit region or --all-regions
    if not region and not all_regions:
        formatter.print_error("You must specify --region or --all-regions")
        formatter.print_info("  Use --region/-r to check a specific cluster")
        formatter.print_info("  Use --all-regions/-a to check all clusters")
        sys.exit(1)

    try:
        if all_regions:
            result = job_manager.get_global_health()

            if config.output_format == "table":
                print(
                    f"\n  Global Health Status: {result.get('overall_status', 'unknown').upper()}"
                )
                print("  " + "-" * 50)
                print(
                    f"  Healthy regions: {result.get('healthy_regions', 0)}/{result.get('total_regions', 0)}"
                )

                regions = result.get("regions", [])
                if regions:
                    print("\n  REGION          STATUS       CLUSTER")
                    print("  " + "-" * 50)
                    for r in regions:
                        status_icon = "✓" if r.get("status") == "healthy" else "✗"
                        print(
                            f"  {status_icon} {r.get('region', ''):<13} {r.get('status', ''):<12} {r.get('cluster_id', '')}"
                        )
            else:
                formatter.print(result)
        else:
            # Single region health check via API
            result = job_manager._aws_client.get_health(region=region)
            formatter.print(result)

    except Exception as e:
        raise GCOError(f"Failed to get health status: {e}") from e


@jobs.command("policy")
@click.option("--region", "-r", required=True, help="Target region")
@pass_config
def job_policy(config: Any, region: Any) -> None:
    """Show the job validation policy a region actually enforces.

    Reads the deployed manifest processor, not your local cdk.json — those
    diverge whenever the stack was deployed from a different checkout, and CDK
    adds the project's own ECR registries to the trusted list at synth time.

    Use this before submitting to know whether a manifest will be admitted.
    Three layers must all pass: the front-door policy, the per-container
    ceilings (the namespace LimitRange for CPU and memory, the GPU cap
    admission policy for GPUs), and the namespace ResourceQuota (aggregate).

    \b
    Examples:
        gco jobs policy --region us-east-1
        gco -o json jobs policy -r us-east-1
    """
    formatter = get_output_formatter(config)
    job_manager = get_job_manager(config)

    try:
        result = job_manager._aws_client.get_job_validation_policy(region=region)

        if config.output_format != "table":
            formatter.print(result)
            return

        policy = result.get("policy", {})
        caps = policy.get("manifest_caps", {})

        print(f"\n  Job Validation Policy — {result.get('region', region)}")
        print(f"  Cluster: {result.get('cluster_id', 'unknown')}")
        print("  " + "-" * 60)
        print(f"  Validation enabled:  {policy.get('validation_enabled')}")
        print("\n  PER-MANIFEST CAPS (front door)")
        print(f"    max CPU:     {caps.get('max_cpu_millicores')}m")
        print(f"    max memory:  {caps.get('max_memory_bytes')} bytes")
        print(f"    max GPU:     {caps.get('max_gpu_count')}")
        print("\n  ALLOWLISTS")
        print(f"    namespaces:       {', '.join(policy.get('allowed_namespaces', []))}")
        print(f"    kinds:            {', '.join(policy.get('allowed_kinds', []))}")
        print(f"    registries:       {', '.join(policy.get('trusted_registries', []))}")
        print(f"    dockerhub orgs:   {', '.join(policy.get('trusted_dockerhub_orgs', []))}")
        print("\n  OTHER CHECKS")
        print(
            f"    accelerator toleration required: {policy.get('require_accelerator_toleration')}"
        )
        print(f"    YAML max depth:                  {policy.get('yaml_max_depth')}")

        security = policy.get("manifest_security_policy", {})
        if security:
            enabled = sorted(name for name, on in security.items() if on)
            disabled = sorted(name for name, on in security.items() if not on)
            print(f"    blocked:     {', '.join(enabled) if enabled else 'none'}")
            print(f"    not blocked: {', '.join(disabled) if disabled else 'none'}")

        enforcement = result.get("cluster_enforcement", {})
        if enforcement:
            print("\n  CLUSTER ENFORCEMENT (live from the Kubernetes API)")
            for namespace, layer in sorted(enforcement.items()):
                status = layer.get("status", "unknown")
                if status != "ok":
                    print(f"    {namespace}: {status} — {layer.get('reason', 'no reason given')}")
                    continue
                for name, hard in sorted(layer.get("resource_quotas", {}).items()):
                    print(f"    {namespace} ResourceQuota/{name}:")
                    for key, value in sorted(hard.items()):
                        print(f"      {key}: {value}")
                for name, limits in sorted(layer.get("limit_ranges", {}).items()):
                    print(f"    {namespace} LimitRange/{name}:")
                    for limit in limits:
                        maximum = limit.get("max", {})
                        if maximum:
                            print(f"      {limit.get('type', '?')} max: {maximum}")
                # The GPU cap: a LimitRange GPU entry would make every pod
                # tolerate the GPU node taint, so an admission policy holds it.
                for name, caps in sorted(layer.get("admission_policies", {}).items()):
                    print(f"    {namespace} ValidatingAdmissionPolicy/{name}:")
                    maximum = caps.get("container_max", {})
                    if maximum:
                        print(f"      Container max: {maximum}")
        print()

    except Exception as e:
        raise GCOError(f"Failed to get job validation policy: {e}") from e


# ---------------------------------------------------------------------------
# Policy pre-checks (advisory)
# ---------------------------------------------------------------------------


def _policy_regions(config: Any, requested: tuple[str, ...] | None) -> list[str]:
    """Regions to read policy from: those asked for, else the configured set."""
    if requested:
        seen: dict[str, None] = {}
        for region in requested:
            seen.setdefault(region, None)
        return list(seen)

    from ..status import _workload_regions, resolve_regions

    regions = _workload_regions(resolve_regions(config))
    return regions or [config.default_region]


def _render_verdicts(verdicts: Any, *, indent: str = "  ", err: bool = False) -> None:
    """Print one line per region plus its reasons, for a terminal reader.

    ``err`` writes them to stderr, so the stdout of a command that prints a
    JSON or YAML document after them stays that one document.
    """
    from ..job_policy import VERDICT_ADMIT, VERDICT_REJECT, VERDICT_UNKNOWN

    out = sys.stderr if err else sys.stdout
    marks = {VERDICT_ADMIT: "admit ", VERDICT_REJECT: "REJECT", VERDICT_UNKNOWN: "  ?   "}
    for verdict in verdicts:
        print(f"{indent}[{marks.get(verdict.verdict, '?')}] {verdict.region}", file=out)
        if verdict.verdict == VERDICT_UNKNOWN:
            print(f"{indent}    policy unreadable: {verdict.reason}", file=out)
            continue
        for issue in verdict.issues:
            where = f"{issue.manifest} " if issue.manifest else ""
            print(f"{indent}    {where}[{issue.check}] {issue.message}", file=out)
        if verdict.enforcement_gaps:
            print(
                f"{indent}    note: live quota/LimitRange/GPU cap unreadable for "
                f"{', '.join(verdict.enforcement_gaps)} — only the front-door "
                f"caps were checked",
                file=out,
            )


def _run_pre_submit_policy_check(
    config: Any,
    job_manager: Any,
    formatter: Any,
    *,
    manifest_path: str,
    namespace: str | None,
    target_region: str | None,
    sandbox: str | None = None,
    keep_warm: bool = False,
    local_zone: str | None = None,
    allow_local_zones: bool = False,
) -> None:
    """Advisory pre-submit check against the target region's live policy.

    Deliberately non-blocking. The cluster is the authoritative gate and this
    reads a snapshot of its policy over the network, so a check that refused to
    submit on its own opinion would block valid jobs whenever it is stale or
    wrong. It prints what it found and returns.

    A failure to read the policy is also non-fatal for the same reason: not
    being able to check is not evidence of a problem, and the submission that
    follows would have happened anyway without the flag.
    """
    from ..job_policy import VERDICT_REJECT, fetch_region_policies, region_verdicts

    try:
        manifests = job_manager.load_manifests(manifest_path)
        # Match what the server will see: submit_job fills in the namespace for
        # manifests that do not declare one, and the namespace allowlist check
        # is against that resolved value.
        effective_namespace = namespace or config.default_namespace
        for manifest in manifests:
            if isinstance(manifest, dict):
                manifest.setdefault("metadata", {}).setdefault("namespace", effective_namespace)
        if sandbox:
            # Judge what will be sent: --sandbox changes the pod templates.
            apply_sandbox(manifests, sandbox)
        if keep_warm:
            # And so does --keep-warm.
            apply_keep_warm(manifests)
        apply_local_zone_placement(
            manifests, local_zone=local_zone, allow_local_zones=allow_local_zones
        )

        regions = [target_region] if target_region else _policy_regions(config, None)
        policies = fetch_region_policies(job_manager._aws_client, regions)
        verdicts = region_verdicts(manifests, policies)
    except Exception as e:
        formatter.print_warning(f"Policy pre-check could not run ({e}); submitting anyway")
        return

    # The findings are advice next to the submission's own output: in JSON
    # or YAML mode they go to stderr with the warnings, so stdout stays the
    # one submission document.
    machine_output = config.output_format != "table"
    rejecting = [v for v in verdicts if v.verdict == VERDICT_REJECT]
    if rejecting:
        formatter.print_warning(
            f"Policy pre-check: {len(rejecting)} of {len(verdicts)} region(s) would "
            f"reject these manifests. Submitting anyway (advisory)."
        )
        _render_verdicts(verdicts, err=machine_output)
    else:
        readable = [v for v in verdicts if v.verdict != "unknown"]
        if readable:
            formatter.print_success(
                f"Policy pre-check: admissible in {', '.join(v.region for v in readable)}"
            )
        else:
            formatter.print_warning(
                "Policy pre-check: no region's policy could be read; submitting anyway"
            )
            _render_verdicts(verdicts, err=machine_output)


def _cdk_job_validation_policy() -> tuple[dict[str, Any], str]:
    """Read ``context.job_validation_policy`` out of the local cdk.json.

    Returns the raw sub-document and the path it came from. Raises when there is
    no cdk.json to read, because silently checking against shipped defaults
    would look like a successful check of the user's configuration.
    """
    import json

    from gco.cdk_json_paths import working_directory_cdk_json

    path = working_directory_cdk_json()
    if not path.is_file():
        raise FileNotFoundError(
            f"no cdk.json at {path}; --offline reads the policy from a checkout"
        )
    context = json.loads(path.read_text(encoding="utf-8")).get("context", {}) or {}
    policy = context.get("job_validation_policy", {}) or {}
    return policy, str(path)


def _check_policy_offline(
    config: Any,
    job_manager: Any,
    formatter: Any,
    *,
    manifest_path: str | None,
    namespace: str | None,
    fail_on_reject: bool,
) -> None:
    """Judge manifests against cdk.json, with no AWS calls.

    Strictly weaker than the online path and says so in its output. Two reasons
    it cannot be authoritative, both real rather than theoretical: a region may
    have been deployed from a different checkout of this file, and CDK appends
    the project's own ECR registry hostnames to ``trusted_registries`` at synth
    time, so a deployed region trusts registries that appear nowhere here. An
    image-provenance rejection offline is therefore a maybe, not a no.
    """
    import dataclasses

    from gco.job_admission import JobValidationPolicy

    from ..job_policy import evaluate_manifests

    if not manifest_path:
        raise GCOError("--offline needs a MANIFEST_PATH to check")

    try:
        configured, source = _cdk_job_validation_policy()
        policy = JobValidationPolicy.from_cdk_context(configured)
        manifests = job_manager.load_manifests(manifest_path)
        effective_namespace = namespace or config.default_namespace
        for manifest in manifests:
            if isinstance(manifest, dict):
                manifest.setdefault("metadata", {}).setdefault("namespace", effective_namespace)
        issues = evaluate_manifests(manifests, policy)
    except Exception as e:
        raise GCOError(f"Offline policy check failed: {e}") from e

    caveat = (
        "checked the CONFIGURED policy from cdk.json, not what any region has "
        "deployed; CDK also adds project ECR registries at synth time, so an "
        "image rejection here may pass in a real region"
    )

    if config.output_format != "table":
        formatter.print(
            {
                "source": source,
                "mode": "offline",
                "caveat": caveat,
                "admissible": not issues,
                "issues": [dataclasses.asdict(issue) for issue in issues],
            }
        )
        if fail_on_reject and issues:
            sys.exit(1)
        return

    print(f"\n  Offline policy check — {source}")
    print("  " + "-" * 60)
    if issues:
        for issue in issues:
            where = f"{issue.manifest} " if issue.manifest else ""
            print(f"    {where}[{issue.check}] {issue.message}")
    else:
        print("    no violations of the configured policy")
    print(f"\n  Note: {caveat}")
    print()

    if fail_on_reject and issues:
        sys.exit(1)


@jobs.command("check-policy")
@click.argument("manifest_path", type=click.Path(exists=True), required=False)
@click.option(
    "--region",
    "-r",
    "regions",
    multiple=True,
    help="Region to check (repeatable). Defaults to every configured region.",
)
@click.option(
    "--namespace",
    "-n",
    help="Namespace to assume for manifests that don't declare their own",
)
@click.option(
    "--offline",
    is_flag=True,
    help=(
        "Check against cdk.json instead of calling AWS. Needs no credentials, "
        "but reports the CONFIGURED policy, not the deployed one"
    ),
)
@click.option(
    "--fail-on-reject",
    is_flag=True,
    help="Exit 1 when any checked region would reject (after printing)",
)
@pass_config
def check_policy(
    config: Any,
    manifest_path: Any,
    regions: Any,
    namespace: Any,
    offline: Any,
    fail_on_reject: Any,
) -> None:
    """Check which regions would admit a manifest, and compare their policies.

    Reads the policy each region actually enforces and evaluates the manifest
    against it with the same code the manifest processor runs. Two things this
    answers that submitting cannot:

    A job can be admissible in one region and over-cap in another. Without
    this you discover that by submitting and being rejected.

    There are no per-region policy overrides, so any field that differs
    between regions means a region was deployed from a different checkout.
    That stays invisible until a manifest that worked yesterday is refused.

    Omit MANIFEST_PATH to compare policies without judging anything.

    --offline answers the same question from cdk.json with no AWS calls, for
    pre-commit hooks and air-gapped checkouts. It is strictly weaker: it reports
    what the file configures, and a deployed region trusts ECR registries the
    file never mentions, so an image rejection may be a false positive.

    Advisory only: the cluster is the real gate and this reads a snapshot of
    its policy, so it exits 0 unless you pass --fail-on-reject.

    Regions are read in parallel; one that has not answered after 45 seconds
    is reported as unreadable instead of holding up the others.

    \b
    Examples:
        gco jobs check-policy examples/gpu-job.yaml
        gco jobs check-policy examples/gpu-job.yaml -r us-east-1 -r us-east-2
        gco jobs check-policy                      # policy comparison only
        gco -o json jobs check-policy examples/gpu-job.yaml
        gco jobs check-policy examples/gpu-job.yaml --offline
    """
    import dataclasses

    from ..job_policy import (
        VERDICT_REJECT,
        detect_policy_drift,
        ecr_augmentation,
        fetch_region_policies,
        region_verdicts,
        registry_drift,
    )

    formatter = get_output_formatter(config)
    job_manager = get_job_manager(config)

    if offline:
        _check_policy_offline(
            config,
            job_manager,
            formatter,
            manifest_path=manifest_path,
            namespace=namespace,
            fail_on_reject=fail_on_reject,
        )
        return

    try:
        target_regions = _policy_regions(config, regions)
        policies = fetch_region_policies(job_manager._aws_client, target_regions)

        manifests: list[dict[str, Any]] = []
        if manifest_path:
            manifests = job_manager.load_manifests(manifest_path)
            effective_namespace = namespace or config.default_namespace
            for manifest in manifests:
                if isinstance(manifest, dict):
                    manifest.setdefault("metadata", {}).setdefault("namespace", effective_namespace)

        verdicts = region_verdicts(manifests, policies) if manifests else []
        drift = detect_policy_drift(policies)
        registries = registry_drift(policies)
        if registries is not None:
            drift = [*drift, registries]
        augmentation = ecr_augmentation(policies)
    except Exception as e:
        raise GCOError(f"Failed to check policy: {e}") from e

    if config.output_format != "table":
        formatter.print(
            {
                "regions": target_regions,
                "unreadable": {entry.region: entry.reason for entry in policies if not entry.ok},
                "verdicts": [dataclasses.asdict(verdict) for verdict in verdicts],
                "policy_drift": [dataclasses.asdict(item) for item in drift],
                "ecr_augmentation": augmentation,
            }
        )
        if fail_on_reject and any(v.verdict == VERDICT_REJECT for v in verdicts):
            sys.exit(1)
        return

    if verdicts:
        print(f"\n  Admissibility — {len(verdicts)} region(s)")
        print("  " + "-" * 60)
        _render_verdicts(verdicts)

    print(f"\n  Cross-region policy agreement — {len(policies)} region(s) read")
    print("  " + "-" * 60)
    readable = [entry for entry in policies if entry.ok]
    if len(readable) < 2:
        print("    only one region readable; nothing to compare")
    elif not drift:
        print(f"    identical across {', '.join(entry.region for entry in readable)}")
    else:
        print("    these fields differ, which means a region is running a")
        print("    different deployment of cdk.json than the others:")
        for item in drift:
            print(f"      {item.field}:")
            for region, value in sorted(item.values.items()):
                print(f"        {region}: {value}")

    added = {region: hosts for region, hosts in augmentation.items() if hosts}
    if added:
        print("\n  ECR hostnames CDK added at synth time (absent from cdk.json)")
        print("  " + "-" * 60)
        for region, hosts in sorted(added.items()):
            for host in hosts:
                print(f"    {region}: {host}")
    print()

    if fail_on_reject and any(v.verdict == VERDICT_REJECT for v in verdicts):
        sys.exit(1)


# ``gco jobs submit-queue`` is ``gco queue submit`` registered under a second
# name: one command object, so the two cannot drift apart in options,
# validation or routing again.
jobs.add_command(queue_submit, name="submit-queue")
