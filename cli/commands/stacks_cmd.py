"""Stack deployment and management commands."""

import re
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import ModuleType
from typing import Any

import click

from gco.fsx_lustre_config import FSX_DEFAULT_THROUGHPUT, FSX_THROUGHPUT_CHOICES

from ..config import GCOConfig, _load_cdk_json
from ..errors import GCOError
from ..kubectl_helpers import kubectl_could_not_connect
from ..output import confirm, get_output_formatter, interactive_echo

pass_config = click.make_pass_decorator(GCOConfig, ensure=True)

_ENABLE_OPTION_HELP = (
    "Force-enable an off-by-default feature or Helm chart for this run only "
    "(repeatable, or comma-separated). Threads the request through CDK context "
    "rather than rewriting cdk.json, so the committed opt-in defaults survive."
)


def _validate_enable(
    ctx: click.Context, param: click.Parameter, value: tuple[str, ...]
) -> dict[str, str]:
    """Resolve ``--enable`` names into CDK context pairs at parse time.

    Validating in the callback means a typo fails before any AWS call and
    before the command's own ``try`` block, so an unknown name reports as a
    bad parameter instead of masquerading as a deployment failure.
    """
    from gco.enablement_overrides import EnablementOverrideError, route_enablement_overrides

    try:
        return route_enablement_overrides(value)
    except EnablementOverrideError as exc:
        raise click.BadParameter(str(exc)) from exc


def _apply_enable_overrides(formatter: Any, manager: Any, enable: Mapping[str, str]) -> None:
    """Register run-scoped enablement context and disclose it before mutating AWS.

    The context rides every CDK invocation of the command so ``list``, ``synth``,
    and the lifecycle call all evaluate the same app.

    On ``destroy`` this is about synth symmetry, not about what gets deleted:
    ``cdk destroy`` issues a CloudFormation ``DeleteStack``, which removes
    whatever the *deployed* template contains, and none of the override names
    gates a whole stack. The hazard runs the other way — see the ``--enable``
    warning in docs/CUSTOMIZATION.md: re-deploying *without* the overrides
    synthesizes a template that no longer declares the forced-on resources, and
    CloudFormation deletes them as an ordinary stack update.
    """
    if not enable:
        return
    manager.set_extra_cdk_context(dict(enable))
    for key, value in sorted(enable.items()):
        formatter.print_info(f"Run-scoped override: {key}={value}")


@click.group()
@pass_config
def stacks(config: Any) -> None:
    """Deploy and manage GCO CDK stacks."""


@stacks.command("list")
@click.option(
    "--refresh",
    is_flag=True,
    help="Compatibility flag; stack discovery already runs live",
)
@pass_config
def list_stacks(config: Any, refresh: Any) -> None:
    """List stacks synthesized by the local CDK app."""
    from ..stacks import get_stack_manager

    formatter = get_output_formatter(config)

    try:
        manager = get_stack_manager(config)
        if refresh:
            formatter.print_info(
                "Stack discovery runs live on every invocation; --refresh is retained "
                "for compatibility."
            )
        local_stacks = manager.list_stacks()

        formatter.print_info("Available CDK stacks:")
        for stack in local_stacks:
            print(f"  - {stack}")

    except Exception as e:
        raise GCOError(f"Failed to list stacks: {e}") from e


@stacks.command("synth")
@click.argument("stack_name", required=False)
@click.option(
    "--quiet/--no-quiet",
    "-q",
    default=True,
    help="Run cdk synth with --quiet, which prints no template; --no-quiet shows cdk's full output",
)
@pass_config
def synth_stack(config: Any, stack_name: Any, quiet: Any) -> None:
    """Synthesize CloudFormation templates."""
    from ..stacks import get_stack_manager

    formatter = get_output_formatter(config)

    try:
        manager = get_stack_manager(config)
        output = manager.synth(stack_name, quiet=quiet)
        if output:
            print(output)
        formatter.print_success("CDK synthesis completed")
    except Exception as e:
        raise GCOError(f"CDK synth failed: {e}") from e


@stacks.command("diff")
@click.argument("stack_name", required=False)
@pass_config
def diff_stack(config: Any, stack_name: Any) -> None:
    """Show differences between deployed and local stacks."""
    from ..stacks import get_stack_manager

    formatter = get_output_formatter(config)

    try:
        manager = get_stack_manager(config)
        diff_output = manager.diff(stack_name)
        if diff_output:
            print(diff_output)
        else:
            formatter.print_success("No differences found")
    except Exception as e:
        raise GCOError(f"CDK diff failed: {e}") from e


def _print_cluster_access_hint(formatter: Any, config: Any, stack_name: str) -> None:
    """Point at the cluster-access commands after a regional deploy.

    Reaching the cluster API needs an access entry (authn/authz) on top of
    endpoint reachability, and neither is discoverable from the deploy
    output alone — the misdirection that stretched the original outage's
    diagnosis. Printed only for base regional stacks (the ones that own an
    EKS cluster).
    """
    prefix = f"{config.project_name}-"
    if not stack_name.startswith(prefix):
        return
    suffix = stack_name[len(prefix) :]
    if (
        not suffix
        or suffix in ("global", "api-gateway", "monitoring")
        or suffix.startswith("regional-api")
        or suffix.endswith("-persistent")
    ):
        return
    formatter.print_info(
        f"kubectl access to {stack_name}: run 'gco stacks access -r {suffix}' to create "
        "your EKS access entry (required even over a tunnel). Private endpoint? "
        "'gco cluster tunnel --via-ssm auto' reaches it over SSM; 'gco cluster doctor' "
        "diagnoses reachability, authentication, and authorization separately."
    )


_SKIP_PCS_PREFLIGHT_HELP = (
    "Deploy without the AWS PCS preflight that runs for regional stacks with pcs enabled "
    "(see 'gco stacks pcs preflight')."
)
_SKIP_HYPERPOD_PREFLIGHT_HELP = (
    "Deploy without the SageMaker HyperPod preflight that runs for regional stacks with "
    "hyperpod enabled (see 'gco stacks hyperpod preflight')."
)


@stacks.command("deploy")
@click.argument("stack_name")
@click.option("--yes", "-y", is_flag=True, help="Skip approval prompts")
@click.option("--outputs-file", "-o", help="Write outputs to file")
@click.option("--tag", "-t", multiple=True, help="Add tags (key=value)")
@click.option(
    "--enable",
    "enable",
    multiple=True,
    metavar="NAME[,NAME...]",
    callback=_validate_enable,
    help=_ENABLE_OPTION_HELP,
)
@click.option("--skip-pcs-preflight", is_flag=True, help=_SKIP_PCS_PREFLIGHT_HELP)
@click.option("--skip-hyperpod-preflight", is_flag=True, help=_SKIP_HYPERPOD_PREFLIGHT_HELP)
@pass_config
def deploy_stack(
    config: Any,
    stack_name: Any,
    yes: Any,
    outputs_file: Any,
    tag: Any,
    enable: Mapping[str, str],
    skip_pcs_preflight: bool,
    skip_hyperpod_preflight: bool,
) -> None:
    """Deploy a single CDK stack to AWS.

    For deploying all stacks in the correct order, use 'deploy-all'.

    \b
    Examples:
        gco stacks deploy gco-us-east-1
        gco stacks deploy gco-global -y
        gco stacks deploy gco-us-east-1 -t Environment=prod
        gco stacks deploy gco-us-east-1 -y --enable fsx_lustre,valkey

    --enable is scoped to this one stack, and no override name is confined to a
    single stack (vector_store's table lives in the global stack; FSx, Valkey,
    and Aurora add monitoring-stack dashboard widgets). A single-stack override
    therefore deploys a partially wired feature without complaining. Prefer
    'deploy-all --enable' unless you specifically want that.

    A regional stack with AWS PCS or SageMaker HyperPod on is preflighted
    first ('gco stacks pcs preflight', 'gco stacks hyperpod preflight'); a
    failure stops the deploy before CloudFormation starts. So does an API
    Gateway that refuses the TLS security policy (api_gateway.tls_security_policy)
    of an API the deploy creates or updates: it is asked first, through a REST
    API created and deleted for the purpose.
    """
    from ..stacks import get_stack_manager

    formatter = get_output_formatter(config)

    # Parse tags
    tags = {}
    for t in tag:
        if "=" in t:
            k, v = t.split("=", 1)
            tags[k] = v

    _preflight_before_deploy(
        formatter,
        config,
        _PCS_PREFLIGHT,
        stack_name=str(stack_name),
        enable=enable,
        skip=skip_pcs_preflight,
    )
    _preflight_before_deploy(
        formatter,
        config,
        _HYPERPOD_PREFLIGHT,
        stack_name=str(stack_name),
        enable=enable,
        skip=skip_hyperpod_preflight,
    )

    try:
        manager = get_stack_manager(config)
        _apply_enable_overrides(formatter, manager, enable)

        formatter.print_info(f"Deploying {stack_name}...")

        success = manager.deploy(
            stack_name=stack_name,
            require_approval=not yes,
            outputs_file=outputs_file,
            tags=tags if tags else None,
        )

        if success:
            formatter.print_success("Deployment completed successfully")
            _print_cluster_access_hint(formatter, config, str(stack_name))
        else:
            raise GCOError("Deployment failed")

    except GCOError:
        raise
    except Exception as e:
        raise GCOError(f"Deployment failed: {e}") from e


@stacks.command("destroy")
@click.argument("stack_name")
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation")
@click.option(
    "--retain-volumes",
    is_flag=True,
    help="Report the cluster's orphaned EBS volumes instead of deleting them",
)
@click.option(
    "--enable",
    "enable",
    multiple=True,
    metavar="NAME[,NAME...]",
    callback=_validate_enable,
    help=_ENABLE_OPTION_HELP,
)
@pass_config
def destroy_stack(
    config: Any,
    stack_name: Any,
    yes: Any,
    retain_volumes: Any,
    enable: Mapping[str, str],
) -> None:
    """Destroy a single CDK stack.

    For destroying all stacks in the correct order, use 'destroy-all'.

    For a regional stack this also deletes the EBS volumes the cluster's CSI
    driver provisioned for in-cluster PVCs (Prometheus, Grafana, Alertmanager,
    MLflow). Deleting an EKS cluster does not delete them, so they would
    otherwise remain billable forever with nothing able to reattach them. Pass
    --retain-volumes to list them instead of deleting them.

    \b
    Examples:
        gco stacks destroy gco-us-east-1
        gco stacks destroy gco-us-east-1 -y
        gco stacks destroy gco-us-east-1 -y --retain-volumes
        gco stacks destroy gco-us-east-1 -y --enable fsx_lustre,valkey
    """
    from ..stacks import get_stack_manager

    formatter = get_output_formatter(config)

    if not yes:
        confirm(f"Are you sure you want to destroy {stack_name}?", abort=True)

    try:
        manager = get_stack_manager(config)
        _apply_enable_overrides(formatter, manager, enable)

        formatter.print_info(f"Destroying {stack_name}...")

        success = manager.destroy(
            stack_name=stack_name,
            force=yes,
        )

        if success:
            formatter.print_success(f"Stack {stack_name} destroyed successfully")
        else:
            raise GCOError("Destroy failed")

        # Unlike destroy-all, this path has no orchestrated cleanup barrier, so
        # the cluster's dynamically provisioned volumes are swept here. Runs only
        # after a reported success, and the sweep itself re-proves the cluster is
        # absent before touching anything (#268).
        manager.cleanup_cluster_volumes(stack_name, retain=retain_volumes)

    except GCOError:
        raise
    except Exception as e:
        raise GCOError(f"Destroy failed: {e}") from e


@stacks.command("deploy-all")
@click.option("--yes", "-y", is_flag=True, help="Skip approval prompts")
@click.option("--outputs-file", "-o", help="Write outputs to file")
@click.option("--tag", "-t", multiple=True, help="Add tags (key=value)")
@click.option("--parallel", "-p", is_flag=True, help="Deploy regional stacks in parallel")
@click.option("--max-workers", "-w", default=4, help="Max parallel deployments (default: 4)")
@click.option(
    "--enable",
    "enable",
    multiple=True,
    metavar="NAME[,NAME...]",
    callback=_validate_enable,
    help=_ENABLE_OPTION_HELP,
)
@click.option("--skip-pcs-preflight", is_flag=True, help=_SKIP_PCS_PREFLIGHT_HELP)
@click.option("--skip-hyperpod-preflight", is_flag=True, help=_SKIP_HYPERPOD_PREFLIGHT_HELP)
@pass_config
def deploy_all_orchestrated(
    config: Any,
    yes: Any,
    outputs_file: Any,
    tag: Any,
    parallel: Any,
    max_workers: Any,
    enable: Mapping[str, str],
    skip_pcs_preflight: bool,
    skip_hyperpod_preflight: bool,
) -> None:
    """Deploy all stacks in the correct order.

    \b
    Deploys in four phases:
    1. Global stacks (gco-global, then gco-analytics when enabled, then
       gco-api-gateway, which imports the analytics stack's Studio wiring)
    2. Regional stacks (gco-us-east-1, etc.) - can be parallelized
    3. Regional API bridges (gco-regional-api-us-east-1, etc.) - depend on
       their regional stacks
    4. Monitoring stack (gco-monitoring) - depends on regional stacks

    Use --parallel to deploy regional stacks concurrently, which can
    significantly reduce total deployment time when deploying to
    multiple regions.

    Regions with AWS PCS or SageMaker HyperPod on are preflighted first
    ('gco stacks pcs preflight', 'gco stacks hyperpod preflight'); a failure
    stops the deploy before CloudFormation starts. So does an API Gateway that
    refuses the TLS security policy (api_gateway.tls_security_policy) of one of
    the APIs: each Region is asked first, through a REST API created and
    deleted for the purpose.

    \b
    Examples:
        gco stacks deploy-all -y
        gco stacks deploy-all -y --parallel
        gco stacks deploy-all -y -p --max-workers 8
        gco stacks deploy-all -y -t Environment=prod
        gco stacks deploy-all -y --enable fsx_lustre,valkey,aurora_pgvector,slurm,yunikorn,pcs
        gco stacks deploy-all -y --enable hyperpod
    """
    from ..stacks import get_stack_manager

    formatter = get_output_formatter(config)

    # Parse tags
    tags = {}
    for t in tag:
        if "=" in t:
            k, v = t.split("=", 1)
            tags[k] = v

    _preflight_before_deploy(
        formatter, config, _PCS_PREFLIGHT, stack_name=None, enable=enable, skip=skip_pcs_preflight
    )
    _preflight_before_deploy(
        formatter,
        config,
        _HYPERPOD_PREFLIGHT,
        stack_name=None,
        enable=enable,
        skip=skip_hyperpod_preflight,
    )

    try:
        manager = get_stack_manager(config)
        _apply_enable_overrides(formatter, manager, enable)
        stacks = manager.list_stacks()

        formatter.print_info(f"Found {len(stacks)} stacks to deploy")
        if parallel:
            formatter.print_info(f"Parallel mode enabled (max workers: {max_workers})")

        def on_start(stack_name: str) -> None:
            formatter.print_info(f"Deploying {stack_name}...")

        def on_complete(stack_name: str, success: bool) -> None:
            if success:
                formatter.print_success(f"  ✓ {stack_name} deployed")
            else:
                formatter.print_error(f"  ✗ {stack_name} failed")

        success, successful, failed = manager.deploy_orchestrated(
            require_approval=not yes,
            outputs_file=outputs_file,
            tags=tags if tags else None,
            on_stack_start=on_start,
            on_stack_complete=on_complete,
            parallel=parallel,
            max_workers=max_workers,
        )

        formatter.print_info("")
        formatter.print_info(f"Deployed: {len(successful)}/{len(stacks)} stacks")

        if success:
            formatter.print_success("All stacks deployed successfully")
        else:
            raise GCOError(f"Deployment failed. Failed stacks: {', '.join(failed)}")

    except GCOError:
        raise
    except Exception as e:
        raise GCOError(f"Deployment failed: {e}") from e


@stacks.command("destroy-all")
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation")
@click.option("--parallel", "-p", is_flag=True, help="Destroy regional stacks in parallel")
@click.option("--max-workers", "-w", default=4, help="Max parallel destructions (default: 4)")
@click.option(
    "--retain-volumes",
    is_flag=True,
    help="Report each cluster's orphaned EBS volumes instead of deleting them",
)
@click.option(
    "--keep-control-plane",
    is_flag=True,
    help=(
        "Destroy only the regional API bridges and regional stacks; leave the global, "
        "API Gateway, monitoring and analytics stacks standing (scale to zero workload "
        "Regions)"
    ),
)
@click.option(
    "--enable",
    "enable",
    multiple=True,
    metavar="NAME[,NAME...]",
    callback=_validate_enable,
    help=_ENABLE_OPTION_HELP,
)
@pass_config
def destroy_all_orchestrated(
    config: Any,
    yes: Any,
    parallel: Any,
    max_workers: Any,
    retain_volumes: Any,
    keep_control_plane: Any,
    enable: Mapping[str, str],
) -> None:
    """Destroy all stacks in the correct order.

    \b
    Destroys in four dependency phases:
    1. Monitoring stack (<project>-monitoring)
    2. Regional API bridges (<project>-regional-api-<region>)
    3. Base regional stacks (<project>-<region>) - can be parallelized
    4. Global stacks (<project>-api-gateway, then <project>-analytics when
       deployed, then <project>-global)

    Automatically retries up to 3 times (with 30s waits) if any stacks fail,
    which handles transient issues like orphaned resources during teardown.

    Once every regional stack is gone this deletes the EBS volumes their
    clusters' CSI drivers provisioned for in-cluster PVCs, which CloudFormation
    does not own and deleting an EKS cluster does not remove. Pass
    --retain-volumes to list them instead of deleting them. It also deletes
    each Region's /{project}/addons/{region} SSM parameters (add-on status
    records, the convergence replay input, the teardown fence), which the
    add-on tooling writes outside CloudFormation.

    After a fully successful teardown this also purges the runtime
    /{project}/traffic-dial SSM parameters (controller state and manual
    overrides), which are written outside CloudFormation.

    --keep-control-plane scales the deployment to zero workload Regions
    instead of removing it: only phases 2 and 3 run, after the monitoring
    stack is updated in place so it stops referencing the regional stacks.
    The global, API Gateway and monitoring stacks, each Region's
    persistent-bucket stack, the analytics stack when deployed, and the
    shared state they own (DynamoDB tables, the model, cluster-shared and
    persistent buckets, the image registry, EFS recovery points, cost
    reports, Studio home directories and Cognito users) stay. Data inside the
    regional stacks (EFS and FSx file systems, Valkey, Aurora, in-cluster
    volumes) is still deleted, so stage it in the Region's persistent bucket
    or the cluster-shared bucket first. Remove the Regions from cdk.json afterwards ('gco stacks regions
    remove') if the scale-down is meant to last; 'gco upgrade' uses this
    same teardown before recreating the regional stacks.

    Use --parallel to destroy regional stacks concurrently, which can
    significantly reduce total teardown time when destroying multiple
    regional stacks.

    \b
    Examples:
        gco stacks destroy-all -y
        gco stacks destroy-all -y --parallel
        gco stacks destroy-all -y -p --max-workers 8
        gco stacks destroy-all -y --keep-control-plane
        gco stacks destroy-all -y --enable fsx_lustre,valkey,aurora_pgvector,slurm,yunikorn
    """
    import time

    from ..stacks import get_stack_destroy_order, get_stack_manager

    formatter = get_output_formatter(config)
    # Retry up to 3 times total. CloudFormation stack deletions can fail
    # transiently — e.g., EKS leaves behind a cluster security group that
    # blocks VPC deletion, but it gets cleaned up async. A 30-second wait
    # between attempts is usually enough for the orphaned resources to clear.
    max_attempts = 3

    try:
        manager = get_stack_manager(config)
        _apply_enable_overrides(formatter, manager, enable)
        stacks = manager.list_stacks()
        ordered = get_stack_destroy_order(
            stacks,
            project_name=config.project_name,
            keep_control_plane=keep_control_plane,
        )
        if keep_control_plane:
            # Only the workload tier goes; the control-plane stacks are updated
            # in place (monitoring) or left alone (global, API Gateway, analytics).
            stacks = list(ordered)

        if not yes:
            if keep_control_plane:
                formatter.print_warning(
                    "This will destroy the workload tier (regional API bridges and regional "
                    "stacks) and keep the control plane:"
                )
            else:
                formatter.print_warning("This will destroy ALL GCO stacks:")
            for stack in ordered:
                if config.output_format == "table":
                    formatter.print_info(f"  - {stack}")
                else:
                    interactive_echo(f"  - {stack}")
            if keep_control_plane:
                formatter.print_warning(
                    "Data inside these stacks (EFS/FSx file systems, Valkey, Aurora, "
                    "in-cluster volumes) is deleted with them."
                )
                confirm("\nAre you sure you want to destroy the workload tier?", abort=True)
            else:
                confirm("\nAre you sure you want to destroy all stacks?", abort=True)

        total_stacks = len(stacks)
        destroy_set = set(stacks)
        # Every attempt re-runs the whole teardown and reports only what it
        # reached before stopping, so a stack counts as destroyed when any
        # attempt deleted it and the last one did not report it as failed.
        destroyed: set[str] = set()

        for attempt in range(1, max_attempts + 1):
            if attempt > 1:
                # Inspect each regional VPC for resources that block teardown
                # (the EKS cluster security group EKS leaves behind, plus any
                # lingering ENIs from ELB / Global Accelerator), clear what's
                # safe to remove, and report what the next attempt is waiting
                # on. The service-managed ENIs drain asynchronously, which is
                # what the 30s wait is for.
                formatter.print_info(
                    "Inspecting VPCs for resources that can block teardown "
                    "(orphaned ENIs, EKS security groups)..."
                )
                manager.cleanup_orphaned_network_interfaces(keep_control_plane=keep_control_plane)
                formatter.print_warning(
                    f"Attempt {attempt}/{max_attempts}: waiting 30 seconds before retrying..."
                )
                time.sleep(30)

            formatter.print_info(f"Destroying {len(stacks)} stacks...")
            if parallel:
                formatter.print_info(f"Parallel mode enabled (max workers: {max_workers})")

            def on_start(stack_name: str) -> None:
                formatter.print_info(f"Destroying {stack_name}...")

            def on_complete(stack_name: str, success: bool) -> None:
                if success:
                    formatter.print_success(f"  ✓ {stack_name} destroyed")
                else:
                    formatter.print_error(f"  ✗ {stack_name} failed")

            success, successful, failed = manager.destroy_orchestrated(
                force=True,
                on_stack_start=on_start,
                on_stack_complete=on_complete,
                parallel=parallel,
                max_workers=max_workers,
                retain_volumes=retain_volumes,
                keep_control_plane=keep_control_plane,
            )
            destroyed.update(name for name in successful if name in destroy_set)
            # With --keep-control-plane the monitoring stack is updated in
            # place, not destroyed; when that update fails it is reported here.
            not_updated = [name for name in failed if name not in destroy_set]
            failed = [name for name in failed if name in destroy_set]

            if success:
                break

            if attempt < max_attempts:
                for name in not_updated:
                    formatter.print_warning(
                        f"Could not update {name} to stop referencing the regional stacks"
                    )
                if failed:
                    formatter.print_warning(f"{len(failed)} stack(s) failed: {', '.join(failed)}")

        destroyed.difference_update(failed)
        formatter.print_info("")
        formatter.print_info(f"Destroyed: {len(destroyed)}/{total_stacks} stacks")

        if success and keep_control_plane:
            formatter.print_success(
                "Workload tier destroyed; the global, API Gateway and monitoring stacks (and "
                "the analytics stack, when deployed) are standing. Run "
                "'gco stacks regions remove <region>' to make the scale-down "
                "permanent, or 'gco stacks deploy-all' to recreate the regional stacks."
            )
        elif success:
            formatter.print_success("All stacks destroyed successfully")
        else:
            for name in not_updated:
                formatter.print_error(
                    f"Could not update {name} to stop referencing the regional stacks, so "
                    "the workload stacks still standing were not destroyed"
                )
            if failed:
                formatter.print_error(f"Some stacks failed to destroy: {', '.join(failed)}")
            sys.exit(1)

    except Exception as e:
        raise GCOError(f"Destroy failed: {e}") from e


@stacks.command("bootstrap")
@click.option("--account", "-a", help="AWS account ID (defaults to the active credentials)")
@click.option("--region", "-r", required=True, help="AWS region")
@pass_config
def bootstrap_cdk(config: Any, account: Any, region: Any) -> None:
    """Bootstrap CDK in an AWS account/region.

    This is required before deploying stacks to a new account/region.

    \b
    Example:
        gco stacks bootstrap --region us-east-1
        gco stacks bootstrap -a 123456789012 -r eu-west-1
    """
    from ..stacks import get_stack_manager

    formatter = get_output_formatter(config)

    try:
        manager = get_stack_manager(config)
        formatter.print_info(f"Bootstrapping CDK in {region}...")

        success = manager.bootstrap(account=account, region=region)

        if success:
            formatter.print_success(f"CDK bootstrapped in {region}")
        else:
            raise GCOError("Bootstrap failed")

    except GCOError:
        raise
    except Exception as e:
        raise GCOError(f"Bootstrap failed: {e}") from e


def _print_eks_endpoint_drift(formatter: Any, config: Any, stack_name: str, region: str) -> None:
    """Report configured-vs-live EKS endpoint drift for a regional stack.

    An endpoint flip that was configured (``gco stacks eks endpoint set``)
    but not deployed — or applied out-of-band and never written back to
    cdk.json — must be visible in ``gco stacks status`` rather than
    silently diverging. Best-effort: any probe or config-read failure
    skips the drift report, never the status output.
    """
    if stack_name != f"{config.project_name}-{region}":
        return  # Only base regional stacks own an EKS cluster.
    try:
        from ..cluster_doctor import endpoint_drift
        from ..kubectl_helpers import describe_cluster_access
        from ..stacks import get_eks_cluster_config

        eks_config = get_eks_cluster_config()
        live = describe_cluster_access(stack_name, region)
        drift = endpoint_drift(
            str(eks_config.get("endpoint_access", "PRIVATE")),
            [str(cidr) for cidr in eks_config.get("public_access_cidrs") or []],
            live,
        )
    except Exception:
        return
    if drift:
        formatter.print_warning(
            f"Config drift: {drift}. Run 'gco stacks deploy {stack_name} -y' to "
            "converge the endpoint, or update cdk.json to match what is deployed."
        )


@stacks.command("status")
@click.argument("stack_name")
@click.option("--region", "-r", required=True, help="AWS region")
@pass_config
def stack_status(config: Any, stack_name: Any, region: Any) -> None:
    """Get detailed status of a deployed stack.

    For a base regional stack this also compares the configured EKS endpoint
    access (cdk.json eks_cluster) against the live cluster and reports any
    drift.
    """
    from ..stacks import get_stack_manager

    formatter = get_output_formatter(config)

    try:
        manager = get_stack_manager(config)
        status = manager.get_stack_status(stack_name, region)

        if status:
            formatter.print(status.to_dict())
            _print_eks_endpoint_drift(formatter, config, str(stack_name), str(region))
        else:
            raise GCOError(f"Stack {stack_name} not found in {region}")

    except GCOError:
        raise
    except Exception as e:
        raise GCOError(f"Failed to get stack status: {e}") from e


@stacks.command("outputs")
@click.argument("stack_name")
@click.option("--region", "-r", required=True, help="AWS region")
@pass_config
def stack_outputs(config: Any, stack_name: Any, region: Any) -> None:
    """Get outputs from a deployed stack."""
    from ..stacks import get_stack_manager

    formatter = get_output_formatter(config)

    try:
        manager = get_stack_manager(config)
        outputs = manager.get_outputs(stack_name, region)

        if outputs:
            formatter.print(outputs)
        else:
            formatter.print_warning(f"No outputs found for {stack_name}")

    except Exception as e:
        raise GCOError(f"Failed to get outputs: {e}") from e


@stacks.command("access")
@click.option("--cluster", "-c", help="Cluster name (default: <project_name>-<region>)")
@click.option("--region", "-r", help="AWS region (default: first deployment region)")
@pass_config
def setup_access(config: Any, cluster: Any, region: Any) -> None:
    """Configure kubectl access to a GCO EKS cluster.

    Updates kubeconfig, creates an EKS access entry for your IAM principal,
    and associates the cluster admin policy. Handles assumed roles automatically.

    Exits non-zero when a step fails: an access entry that cannot be created
    (one that already exists is fine), a policy that cannot be associated, or
    a final 'kubectl get nodes' that fails for any reason but reaching the
    API server, whose error is printed. An API server this host cannot reach
    (a private endpoint, a CIDR allowlist) is a warning: the access still
    applies from inside the network.

    With -o json or -o yaml a successful run prints one document with
    cluster, region, principal_arn, api_server_reachable, node_count,
    kubectl_error and warning. When kubectl reached the API server,
    kubectl_error and warning are null; when it could not, node_count is.

    \b
    Examples:
        gco stacks access
        gco stacks access -r us-west-2
        gco stacks access -c my-cluster -r eu-west-1
    """
    import subprocess

    from .._image_uri import aws_partition
    from ..config import _load_cdk_json

    formatter = get_output_formatter(config)
    table = config.output_format == "table"

    # Determine region. An explicitly empty workload list (a control-plane-only
    # deployment) has no cluster to reach, so say so instead of guessing.
    if not region:
        cdk_regions = _load_cdk_json()
        if cdk_regions and cdk_regions.get("regional"):
            region = cdk_regions["regional"][0]
        elif cdk_regions and cdk_regions.get("regional") == []:
            raise GCOError(
                "No workload Regions are configured (deployment_regions.regional is empty), "
                "so there is no EKS cluster to set up access for. Add one with "
                "'gco stacks regions add <region>' and deploy it, or pass --region "
                "for a cluster that is still deployed."
            )
        else:
            region = config.default_region or "us-east-1"

    partition = aws_partition(str(region))

    # Determine cluster name
    if not cluster:
        cluster = f"{config.project_name}-{region}"

    formatter.print_info(f"Setting up access to cluster: {cluster} in region: {region}")

    # Cluster endpoint access mode — warn early if the API server is
    # private-only, since every kubectl call from outside the VPC will
    # fail. We still try every step so the access entry + policy
    # association land (those use the EKS control plane via boto3,
    # which doesn't go through the cluster endpoint), but the verify
    # step at the end will hit a connection timeout from the laptop.
    private_endpoint_only = False
    public_cidrs: list[str] = []
    try:
        endpoint_check = subprocess.run(
            [
                "aws",
                "eks",
                "describe-cluster",
                "--name",
                cluster,
                "--region",
                region,
                "--query",
                # Explicit ``+`` rather than implicit string concatenation
                # so static analysers don't flag the multi-line literal as
                # a possibly-missing comma between two list elements. The
                # value is one JMESPath expression passed as a single
                # ``--query`` argument.
                "cluster.resourcesVpcConfig.{public:endpointPublicAccess,"
                + "private:endpointPrivateAccess,publicCidrs:publicAccessCidrs}",
                "--output",
                "json",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        import json

        endpoint_cfg = json.loads(endpoint_check.stdout or "{}")
        is_public = bool(endpoint_cfg.get("public"))
        public_cidrs = endpoint_cfg.get("publicCidrs") or []
        if not is_public:
            private_endpoint_only = True
            formatter.print_warning(
                f"Cluster {cluster!r} has endpointPublicAccess=false — kubectl from "
                "outside the VPC will not be able to reach the API server. The access "
                "entry and policy association below still apply, but the verify step "
                "at the end will time out from this host."
            )
            formatter.print_warning(
                "To enable kubectl from your laptop or CI runner, set "
                '``eks_cluster.endpoint_access`` to ``"PUBLIC_AND_PRIVATE"`` in '
                "``cdk.json`` and redeploy the regional stack: ``gco stacks deploy "
                f"{config.project_name}-{region} -y``."
            )
        elif public_cidrs:
            # Public access is on but restricted to a CIDR allowlist — the
            # caller's IP may or may not be in it.
            formatter.print_info(
                "Cluster API endpoint is public+private with a CIDR allowlist; "
                f"verify your egress IP is covered by one of: {', '.join(public_cidrs)}"
            )
    except (subprocess.CalledProcessError, FileNotFoundError) as exc:
        # Don't block setup if describe-cluster fails — the access steps
        # below may still succeed (e.g. for a brand new cluster the caller
        # already has permission to update).
        formatter.print_info(f"Could not determine endpoint access mode: {exc}")

    try:
        # Step 1: Update kubeconfig
        formatter.print_info("Updating kubeconfig...")
        subprocess.run(
            ["aws", "eks", "update-kubeconfig", "--name", cluster, "--region", region],
            check=True,
            capture_output=True,
            text=True,
        )

        # Step 2: Get IAM principal
        formatter.print_info("Getting your IAM principal...")
        result = subprocess.run(
            ["aws", "sts", "get-caller-identity", "--query", "Arn", "--output", "text"],
            check=True,
            capture_output=True,
            text=True,
        )
        principal_arn = result.stdout.strip()
        formatter.print_info(f"Principal: {principal_arn}")

        # Handle assumed roles — extract the role ARN from the assumed-role ARN
        if ":assumed-role/" in principal_arn:
            import re

            role_name = re.search(r":assumed-role/([^/]+)/", principal_arn)
            if role_name:
                account_result = subprocess.run(
                    [
                        "aws",
                        "sts",
                        "get-caller-identity",
                        "--query",
                        "Account",
                        "--output",
                        "text",
                    ],
                    check=True,
                    capture_output=True,
                    text=True,
                )
                account_id = account_result.stdout.strip()
                principal_arn = f"arn:{partition}:iam::{account_id}:role/{role_name.group(1)}"
                formatter.print_info(f"Using role ARN: {principal_arn}")

        # Step 3: Create access entry. Only ResourceInUseException means the
        # entry exists; anything else (AccessDenied, an unknown cluster, an
        # authentication mode without access entries) stops here.
        formatter.print_info("Creating EKS access entry...")
        try:
            subprocess.run(
                [
                    "aws",
                    "eks",
                    "create-access-entry",
                    "--cluster-name",
                    cluster,
                    "--region",
                    region,
                    "--principal-arn",
                    principal_arn,
                ],
                check=True,
                capture_output=True,
                text=True,
            )
        except subprocess.CalledProcessError as exc:
            if "ResourceInUseException" not in (exc.stderr or ""):
                raise
            formatter.print_info("Access entry already exists")

        # Step 4: Associate admin policy
        formatter.print_info("Associating cluster admin policy...")
        try:
            subprocess.run(
                [
                    "aws",
                    "eks",
                    "associate-access-policy",
                    "--cluster-name",
                    cluster,
                    "--region",
                    region,
                    "--principal-arn",
                    principal_arn,
                    "--policy-arn",
                    f"arn:{partition}:eks::aws:cluster-access-policy/AmazonEKSClusterAdminPolicy",
                    "--access-scope",
                    "type=cluster",
                ],
                check=True,
                capture_output=True,
                text=True,
            )
        except subprocess.CalledProcessError as exc:
            # The API re-associates an existing policy without error; tolerate
            # only an explicit conflict, never AccessDenied or a missing entry.
            detail = exc.stderr or ""
            if "ResourceInUseException" not in detail and "already associated" not in (
                detail.lower()
            ):
                raise
            formatter.print_info("Policy already associated")

        # Step 5: Verify access
        formatter.print_info("Waiting for permissions to propagate...")
        import time

        time.sleep(10)

        result = subprocess.run(
            ["kubectl", "get", "nodes", "--request-timeout=10s"],
            capture_output=True,
            text=True,
            check=False,
        )
        stderr = (result.stderr or "").strip()
        document: dict[str, Any] = {
            "cluster": cluster,
            "region": region,
            "principal_arn": principal_arn,
            "api_server_reachable": result.returncode == 0,
            "node_count": None,
            "kubectl_error": None,
            "warning": None,
        }
        if result.returncode == 0:
            node_count = len(
                [line for line in result.stdout.strip().split("\n")[1:] if line.strip()]
            )
            document["node_count"] = node_count
            if table:
                print(result.stdout)
            formatter.print_info(f"Access configured successfully. {node_count} node(s) ready.")
        elif kubectl_could_not_connect(stderr):
            # Reachability is a property of this host's network path, not of
            # the access just granted, so it warns rather than fails.
            formatter.print_info(f"kubectl: {stderr}")
            if private_endpoint_only:
                # Don't double-warn — we already explained this above. Just
                # restate the fix so the operator doesn't have to scroll up.
                warning = (
                    "kubectl could not reach the API server, as expected for a "
                    "private-only cluster from outside the VPC. The IAM access entry "
                    "and admin policy association above did succeed, so kubectl will "
                    "work from inside the VPC (e.g. SSM Session Manager into a node) "
                    "or after redeploying with endpoint_access=PUBLIC_AND_PRIVATE."
                )
            else:
                # When the laptop's egress IP isn't in the CIDR allowlist, AWS
                # returns the API server endpoint but kubectl times out at the
                # TLS handshake.
                warning = (
                    "kubectl could not reach the API server. If the cluster's "
                    "endpoint_access is restricted to a CIDR allowlist, confirm "
                    "your egress IP is covered, or set endpoint_access to "
                    '"PUBLIC_AND_PRIVATE" in cdk.json and run: gco stacks deploy '
                    f"{config.project_name}-{region} -y"
                )
            formatter.print_warning(warning)
            document["kubectl_error"] = stderr
            document["warning"] = warning
        else:
            # The API server answered (Unauthorized, Forbidden) or kubectl
            # could not even build a request (a broken credential plugin).
            formatter.print_error(
                f"kubectl get nodes failed: {stderr or f'exit status {result.returncode}'}"
            )
            raise GCOError(
                "The access entry and the admin policy association were applied, but "
                "kubectl cannot use them yet. A new access entry can take a minute to "
                "reach the cluster: rerun 'gco stacks access', and run 'gco cluster "
                "doctor' if it still fails."
            )
        if not table:
            formatter.print(document)

    except GCOError:
        raise
    except subprocess.CalledProcessError as e:
        raise GCOError(f"Command failed: {e.stderr or e.stdout or str(e)}") from e
    except FileNotFoundError as e:
        raise GCOError(f"Required tool not found: {e}") from e
    except Exception as e:
        raise GCOError(f"Failed to set up access: {e}") from e


# =============================================================================
# EKS access configuration commands
# =============================================================================


_CIDR_RE = re.compile(r"^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})/(\d{1,2})$")


def _valid_cidr(value: str) -> bool:
    """True for a syntactically valid IPv4 CIDR (octets 0-255, prefix 0-32)."""
    match = _CIDR_RE.fullmatch(value)
    if not match:
        return False
    octets = [int(part) for part in match.groups()[:4]]
    prefix = int(match.group(5))
    return all(octet <= 255 for octet in octets) and prefix <= 32


@stacks.group("eks")
@pass_config
def eks_cmd(config: Any) -> None:
    """EKS cluster access configuration (cdk.json, synth-time only)."""


@eks_cmd.group("endpoint")
@pass_config
def eks_endpoint_cmd(config: Any) -> None:
    """EKS API endpoint access mode and CIDR allowlist."""


@eks_endpoint_cmd.command("set")
@click.argument("mode", type=click.Choice(["PRIVATE", "PUBLIC_AND_PRIVATE"], case_sensitive=False))
@click.option(
    "--cidr",
    "cidrs",
    multiple=True,
    metavar="CIDR",
    help=(
        "Public-endpoint CIDR allowlist entry (repeatable). Required for "
        "PUBLIC_AND_PRIVATE — widening access without an explicit allowlist is refused."
    ),
)
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation")
@pass_config
def eks_endpoint_set(config: Any, mode: str, cidrs: tuple[str, ...], yes: bool) -> None:
    """Set the EKS API endpoint access mode in cdk.json (audited, config only).

    Synth-time only: nothing changes on AWS until 'gco stacks deploy'. Setting
    PUBLIC_AND_PRIVATE requires at least one --cidr — opening the control
    plane to 0.0.0.0/0 must be spelled out explicitly (--cidr 0.0.0.0/0), never
    implied. The configured value appears in 'gco stacks status' as config
    drift until the deploy converges the live endpoint.

    \b
    Examples:
        gco stacks eks endpoint set PUBLIC_AND_PRIVATE --cidr 203.0.113.7/32
        gco stacks eks endpoint set PRIVATE -y
    """
    formatter = get_output_formatter(config)
    normalized_mode = mode.upper()

    if normalized_mode == "PUBLIC_AND_PRIVATE" and not cidrs:
        raise GCOError(
            "Refusing to widen the EKS API endpoint without an explicit CIDR "
            "allowlist. Pass at least one --cidr (e.g. --cidr 203.0.113.7/32); "
            "an internet-open endpoint must be spelled out as --cidr 0.0.0.0/0."
        )

    invalid = [cidr for cidr in cidrs if not _valid_cidr(cidr)]
    if invalid:
        raise GCOError(f"Invalid CIDR(s): {', '.join(invalid)} (expected e.g. 203.0.113.0/24)")

    summary = f"eks_cluster.endpoint_access -> {normalized_mode}"
    if cidrs:
        summary += f", public_access_cidrs -> [{', '.join(cidrs)}]"
    if normalized_mode == "PRIVATE" and cidrs:
        formatter.print_info(
            "Note: public_access_cidrs only takes effect while endpoint_access is "
            "PUBLIC_AND_PRIVATE; storing the allowlist for a later flip."
        )
    if not yes:
        confirm(f"Update cdk.json: {summary}?", abort=True)

    from ..stacks import update_eks_cluster_config

    settings: dict[str, Any] = {"endpoint_access": normalized_mode}
    if cidrs:
        settings["public_access_cidrs"] = list(cidrs)
    try:
        update_eks_cluster_config(settings)
    except RuntimeError as exc:
        raise GCOError(str(exc)) from exc

    formatter.print_success(summary)
    formatter.print_info(
        "Config only — no stacks were deployed. Run 'gco stacks deploy "
        f"{config.project_name}-<region> -y' per regional stack to apply, then "
        "'gco stacks access' / 'gco cluster doctor' to verify access."
    )


# =============================================================================
# EKS Capabilities (AWS-managed ACK / kro) — read-only surface
# =============================================================================


@stacks.group("capabilities")
@pass_config
def capabilities_cmd(config: Any) -> None:
    """EKS Capabilities (AWS-managed ACK and kro) attached to GCO clusters.

    The capabilities themselves are declared in cdk.json (eks_capabilities,
    all off by default) and created by 'gco stacks deploy'; 'status' reads
    what is configured and what is live. Argo CD is not a capability here:
    GCO runs it in the cluster ('gco gitops'). See docs/EKS_CAPABILITIES.md.
    """


@capabilities_cmd.command("status")
@click.option("--region", "-r", help="AWS region (default: first deployment region)")
@click.option("--all-regions", "-A", is_flag=True, help="Show status across all deployment regions")
@pass_config
def capabilities_status(config: Any, region: Any, all_regions: bool) -> None:
    """Show configured versus live EKS Capabilities for a regional cluster.

    Reads cdk.json eks_capabilities and the EKS API (ListCapabilities /
    DescribeCapability) and reports, per capability type, whether it is
    configured for the region, whether it is attached, its status, and any
    drift between the two. Exits nonzero when a region drifts (a configured
    capability missing, an attached one disabled in cdk.json, or a status
    other than ACTIVE).

    \b
    Examples:
        gco stacks capabilities status
        gco stacks capabilities status -r us-west-2
        gco -o json stacks capabilities status --all-regions
    """
    from ..eks_capabilities import capabilities_status as _capabilities_status
    from ..eks_capabilities import load_eks_capabilities_config

    formatter = get_output_formatter(config)
    project = _project_name()
    try:
        capabilities_config = load_eks_capabilities_config()
    except (RuntimeError, ValueError) as exc:
        raise GCOError(f"Failed to read eks_capabilities from cdk.json: {exc}") from exc

    failures = 0
    documents: list[dict[str, Any]] = []
    for target in _target_regions(config, region, all_regions):
        try:
            status = _capabilities_status(target, project, config=capabilities_config)
        except Exception as exc:
            formatter.print_error(f"[{target}] Failed to describe EKS Capabilities: {exc}")
            failures += 1
            continue
        documents.append(status)
        _print_capabilities_status(formatter, status, structured=config.output_format != "table")
        if not status["healthy"]:
            failures += 1
    if documents and config.output_format != "table":
        # One machine-readable document per invocation: a list under
        # --all-regions, the single region's document otherwise.
        formatter.print(documents if all_regions else documents[0])
    if failures:
        sys.exit(1)


def _print_capabilities_status(
    formatter: Any, status: Mapping[str, Any], *, structured: bool = False
) -> None:
    """Render one region's status: the table plus human hints (stderr) about drift.

    In structured (json/yaml) mode the caller prints the documents once at the
    end, so only the stderr hints are emitted here.
    """
    region = status["region"]
    if not structured:
        formatter.print_info(f"EKS Capabilities for {status['cluster_name']} in {region}:")
        formatter.print(
            status["capabilities"],
            columns=["type", "configured", "deployed", "status", "version", "drift"],
        )
    if not status["cluster_found"]:
        formatter.print_warning(
            f"[{region}] Cluster {status['cluster_name']} is not deployed; only the "
            "configured intent is shown."
        )
    for row in status["capabilities"]:
        if row["drift"]:
            formatter.print_warning(f"[{region}] {row['type']}: {row['drift']}")
    for item in status["unmanaged"]:
        formatter.print_warning(
            f"[{region}] capability {item['capability_name']} ({item['type']}, "
            f"{item['status']}) is attached but not managed by GCO"
        )


# =============================================================================
# Deployment-region commands (managed-config engine veneers)
# =============================================================================


@stacks.group("regions")
@pass_config
def regions_cmd(config: Any) -> None:
    """Manage workload deployment Regions in cdk.json.

    These commands edit context.deployment_regions.regional through the
    managed-config engine: validated against the same rules CDK synth
    enforces, atomic, idempotent, and audited. They never deploy — run
    'gco stacks deploy' afterwards to apply the change.
    """


@regions_cmd.command("list")
@click.option("--config-path", help="Explicit cdk.json to use (default: the working directory's)")
@pass_config
def regions_list(config: Any, config_path: Any) -> None:
    """Show the configured deployment-region topology.

    Reports the global/api_gateway/monitoring Regions, the workload Region
    list, the resolved AWS partition, and the cdk.json path backing the
    answer. On a broken configuration, partition_error explains what CDK
    synth would reject.
    """
    from ..managed_config import ManagedConfigError, get_deployment_regions_status

    formatter = get_output_formatter(config)

    try:
        status = get_deployment_regions_status(config_path=config_path)
    except ManagedConfigError as e:
        raise GCOError(str(e)) from e
    if config.output_format == "table":
        # The table cell renderer collapses lists to "[N items]"; join for
        # humans. JSON/YAML (the MCP path) keep the real list.
        status["regional"] = ", ".join(status["regional"])
    formatter.print(status)


@regions_cmd.command("add")
@click.argument("region")
@click.option("--config-path", help="Explicit cdk.json to use (default: the working directory's)")
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation")
@pass_config
def regions_add(config: Any, region: Any, config_path: Any, yes: Any) -> None:
    """Add a workload Region to deployment_regions.regional.

    The Region must expose CloudFormation in the AWS SDK's endpoint data and
    belong to the same AWS partition as the already-configured Regions.
    Re-adding a present Region is a reported no-op.

    \b
    Examples:
        gco stacks regions add us-west-2
        gco stacks regions add eu-west-1 -y
    """
    from ..managed_config import ManagedConfigError, add_deployment_region

    formatter = get_output_formatter(config)

    if not yes:
        confirm(f"Add {region} to deployment_regions.regional in cdk.json?", abort=True)

    try:
        report = add_deployment_region(region, config_path=config_path)
    except ManagedConfigError as e:
        raise GCOError(str(e)) from e

    if report.changed:
        formatter.print_success(report.summary())
        formatter.print_info(
            "Config only — no stacks were deployed. Run 'gco stacks deploy-all' to apply: "
            f"deploying only '{config.project_name}-{region}' skips the Region's API bridge "
            "and the monitoring update"
        )
    else:
        formatter.print_info(report.summary())


@regions_cmd.command("remove")
@click.argument("region")
@click.option("--config-path", help="Explicit cdk.json to use (default: the working directory's)")
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation")
@pass_config
def regions_remove(config: Any, region: Any, config_path: Any, yes: Any) -> None:
    """Remove a workload Region from deployment_regions.regional.

    The resulting list must stay valid (SDK-known, unique Regions in one AWS
    partition). Removing the last Region is allowed: an empty list is a
    control-plane-only topology, where 'gco stacks deploy-all' stands up only
    the global, API Gateway, and monitoring stacks until a Region is added
    back. Removing an absent Region is a reported no-op. Removing an
    unknown/typo'd entry from a hand-edited config is allowed — validation
    applies to the result, so this is also the repair path.

    \b
    Examples:
        gco stacks regions remove us-west-2
        gco stacks regions remove xx-typo-1 -y
    """
    from ..managed_config import ManagedConfigError, remove_deployment_region

    formatter = get_output_formatter(config)

    if not yes:
        formatter.print_warning(
            f"This only edits cdk.json — a deployed {config.project_name}-{region} "
            f"stack (or {config.project_name}-{region}-persistent, the Region's persistent "
            "bucket) is NOT destroyed by this change, and once the Region leaves cdk.json "
            "it is no longer part of the CDK app. Retire a deployed Region first: see "
            "'Removing a Region' in docs/CUSTOMIZATION.md."
        )
        confirm(f"Remove {region} from deployment_regions.regional in cdk.json?", abort=True)

    try:
        report = remove_deployment_region(region, config_path=config_path)
    except ManagedConfigError as e:
        raise GCOError(str(e)) from e

    if report.changed:
        formatter.print_success(report.summary())
        formatter.print_info(
            f"Config only — {config.project_name}-{region} was not destroyed. If it is still "
            "deployed it is now outside the CDK app, where 'gco stacks destroy' cannot reach "
            f"it: add the Region back with 'gco stacks regions add {region} -y' and follow "
            "'Removing a Region' in docs/CUSTOMIZATION.md"
        )
        if not report.new:
            formatter.print_warning(
                "deployment_regions.regional is now empty: this is a control-plane-only "
                "topology. 'gco stacks deploy-all' will deploy only the global, API Gateway, "
                "and monitoring stacks until you add a Region back with "
                "'gco stacks regions add <region>'."
            )
    else:
        formatter.print_info(report.summary())


@regions_cmd.command("set")
@click.argument("role", type=click.Choice(["global", "api_gateway", "monitoring"]))
@click.argument("region")
@click.option("--config-path", help="Explicit cdk.json to use (default: the working directory's)")
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation")
@pass_config
def regions_set(config: Any, role: Any, region: Any, config_path: Any, yes: Any) -> None:
    """Set a control-plane Region scalar (global/api_gateway/monitoring).

    The Region must be SDK-known and keep the whole topology (all three
    scalars plus the workload list) in one AWS partition. Setting the
    current value is a reported no-op.

    \b
    Examples:
        gco stacks regions set monitoring us-west-2
        gco stacks regions set global us-east-2 -y
    """
    from ..managed_config import ManagedConfigError, set_deployment_region_role

    formatter = get_output_formatter(config)

    if not yes:
        formatter.print_warning(
            "This only edits cdk.json — already-deployed stacks are not moved "
            "or destroyed; the next deploy creates the stack in the new Region."
        )
        confirm(f"Set deployment_regions.{role} to {region} in cdk.json?", abort=True)

    try:
        report = set_deployment_region_role(role, region, config_path=config_path)
    except ManagedConfigError as e:
        raise GCOError(str(e)) from e

    if report.changed:
        formatter.print_success(report.summary())
        formatter.print_info(
            "Config only — no stacks were deployed. Run 'gco stacks deploy-all' to apply, "
            "and clean up the stack in the previous Region yourself if it was deployed"
        )
    else:
        formatter.print_info(report.summary())


# =============================================================================
# Local Zones (cdk.json local_zones; docs/LOCAL_ZONES.md)
# =============================================================================


@stacks.group("local-zones")
@pass_config
def local_zones_cmd(config: Any) -> None:
    """Manage opt-in AWS Local Zone capacity (cdk.json local_zones).

    A Local Zone in cdk.json gets a subnet and an EKS Auto Mode CPU and GPU
    NodePool in its Region's cluster, with a taint that keeps every workload
    out unless it opts in ('gco jobs submit --local-zone' or
    '--allow-local-zones'). 'check' says whether zones will work with GCO;
    the other commands edit the block and opt the account in, and never
    deploy, so run 'gco stacks deploy-all' afterwards.
    """


def _local_zone_rows(checks: Any) -> list[dict[str, str]]:
    """Table rows for check findings, the finding's zone shown once per zone."""
    rows = []
    previous = None
    for finding in checks:
        row = finding.as_row()
        if row["zone"] == previous:
            row["zone"] = ""
        previous = finding.zone
        rows.append(row)
    return rows


@local_zones_cmd.command("list")
@click.option(
    "--region",
    "-r",
    multiple=True,
    help="Region to list (repeatable; default: every deployment_regions.regional Region)",
)
@pass_config
def local_zones_list(config: Any, region: Any) -> None:
    """Show each Region's Local Zones: zone group, opt-in, gp3, cdk.json CIDR, instance families.

    gp3 and the instance families come from EC2, which reports them only for
    zones the account is opted in to; for the others they read unknown.
    'gco stacks local-zones check' explains whether a zone will work.
    """
    from ..local_zones import describe_local_zones, instance_families, zone_supports_gp3
    from ..stacks import get_local_zones_config

    formatter = get_output_formatter(config)
    try:
        configured = get_local_zones_config()
        regions = list(region) or configured["regional"]
        cidrs = {entry["zone"]: entry["cidr"] for entry in configured["zones"]}
        rows = []
        for name in regions:
            for zone in describe_local_zones(name):
                opted_in = zone["opt_in_status"] == "opted-in"
                gp3 = zone_supports_gp3(name, zone["zone"]) if opted_in else None
                rows.append(
                    {
                        "region": name,
                        "zone": zone["zone"],
                        "group": zone["group"],
                        "opt_in_status": zone["opt_in_status"],
                        "gp3": "unknown" if gp3 is None else ("yes" if gp3 else "no"),
                        "cidr": cidrs.get(zone["zone"], ""),
                        "instance_families": (
                            ", ".join(instance_families(name, zone["zone"])) if opted_in else ""
                        ),
                    }
                )
    except Exception as e:
        raise GCOError(f"Failed to list Local Zones: {e}") from e
    if not configured["enabled"] and cidrs:
        formatter.print_warning("local_zones.enabled is false: no zone in cdk.json is deployed")
    formatter.print(rows)


@local_zones_cmd.command("check")
@click.argument("zones", nargs=-1, required=True)
@click.option(
    "--instance-type",
    "-i",
    "instance_types",
    multiple=True,
    help="An instance type to check in each zone: offered there, and launched by a NodePool "
    "(repeatable)",
)
@click.option(
    "--cidr",
    help="The subnet CIDR to check for the zone (one zone only; default: its CIDR in cdk.json)",
)
@pass_config
def local_zones_check(config: Any, zones: Any, instance_types: Any, cidr: Any) -> None:
    """Check whether Local Zones will work with GCO.

    For each ZONE, with EC2: that it is a Local Zone of a Region in
    deployment_regions.regional; that the account is opted in to its group;
    that it offers gp3 EBS volumes (EKS Auto Mode gives every node gp3); and
    the instance types its CPU and GPU NodePools would launch there. With
    --instance-type, whether each type is offered in the zone and launched by
    one of those pools; with --cidr (or the zone's cdk.json CIDR), that the
    subnet fits. EC2 answers for a zone's volume and instance types only
    after the opt-in, so for any other zone those checks read unknown.

    Exits 0 when every zone is ready, and 1 when a check failed or a required
    one could not be answered.

    \b
    Examples:
        gco stacks local-zones check us-west-2-lax-1a us-west-2-lax-1b
        gco stacks local-zones check us-west-2-lax-1b -i g7e.4xlarge
        gco stacks local-zones check us-east-1-atl-2a --cidr 10.0.224.0/20
    """
    from ..local_zones import check_local_zone, zone_verdict
    from ..stacks import get_local_zones_config

    formatter = get_output_formatter(config)
    if cidr and len(zones) > 1:
        raise click.BadParameter("--cidr checks one zone; name a single ZONE", param_hint="--cidr")
    try:
        configured = get_local_zones_config()
        cidrs = {entry["zone"]: entry["cidr"] for entry in configured["zones"]}
        findings = []
        verdicts = {}
        for zone in zones:
            checks = check_local_zone(
                zone,
                regional=configured["regional"],
                configured=cidrs,
                cidr=cidr,
                instance_types=list(instance_types),
            )
            findings.extend(checks)
            verdicts[zone] = zone_verdict(checks)
    except Exception as e:
        raise GCOError(f"Failed to check Local Zones: {e}") from e
    if config.output_format == "table":
        formatter.print(_local_zone_rows(findings))
    else:
        formatter.print(
            [
                {
                    "zone": zone,
                    "verdict": verdict,
                    "checks": [f.as_row() for f in findings if f.zone == zone],
                }
                for zone, verdict in verdicts.items()
            ]
        )
    for zone, verdict in verdicts.items():
        if verdict == "ready":
            formatter.print_success(f"{zone}: ready for GCO")
        elif verdict == "unconfirmed":
            formatter.print_warning(f"{zone}: not confirmed; see the unknown checks")
        else:
            formatter.print_warning(f"{zone}: will not work as checked; see the failed checks")
    if any(verdict != "ready" for verdict in verdicts.values()):
        sys.exit(1)


@local_zones_cmd.command("add")
@click.argument("zone")
@click.option(
    "--cidr",
    help=("The zone's subnet, a /17 to /28 inside 10.0.128.0/17 (default: the highest free /20)"),
)
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation, including the opt-in")
@pass_config
def local_zones_add(config: Any, zone: Any, cidr: Any, yes: Any) -> None:
    """Add a Local Zone to cdk.json local_zones, opting the account in to its group.

    The zone's Region must be in deployment_regions.regional. Runs the
    'check' checks first and refuses a zone that cannot work. Opting in
    covers every zone of the group (us-west-2-lax-1 holds lax-1a and lax-1b)
    and turning it off again needs an AWS Support case; EC2 reports whether a
    zone offers gp3 only after the opt-in, so a zone without gp3 is refused
    after it, with the account left opted in. Sets local_zones.enabled.
    Re-adding a listed zone is a reported no-op.

    \b
    Examples:
        gco stacks local-zones add us-west-2-lax-1a
        gco stacks local-zones add us-east-1-atl-2a --cidr 10.0.224.0/20 -y
    """
    from gco.local_zones import allocate_local_zone_cidr, parent_region

    from ..local_zones import (
        FAIL,
        UNKNOWN,
        WARN,
        check_local_zone,
        describe_local_zones,
        opt_in_zone_group,
        wait_for_opt_in,
    )
    from ..stacks import get_local_zones_config, update_local_zones_config

    formatter = get_output_formatter(config)
    region = parent_region(zone)
    if region is None:
        raise GCOError(f"{zone} is not a Local Zone name (such as us-west-2-lax-1a)")
    try:
        configured = get_local_zones_config()
    except Exception as e:
        raise GCOError(f"Failed to read cdk.json local_zones: {e}") from e
    if region not in configured["regional"]:
        raise GCOError(
            f"{zone} is a Local Zone of {region}, which is not in deployment_regions.regional; "
            f"add the Region first with 'gco stacks regions add {region}'"
        )
    zones = [dict(entry) for entry in configured["zones"]]
    existing = next((entry for entry in zones if entry["zone"] == zone), None)
    if existing is not None and cidr and cidr != existing["cidr"]:
        raise GCOError(
            f"{zone} is already in cdk.json local_zones with {existing['cidr']}; remove it "
            "first to give it another CIDR"
        )
    if existing is not None and configured["enabled"]:
        formatter.print_info(f"{zone} is already in cdk.json local_zones")
        return
    if existing is None:
        try:
            zone_cidr = cidr or allocate_local_zone_cidr(entry["cidr"] for entry in zones)
        except ValueError as e:
            raise GCOError(str(e)) from e
        zones.append({"zone": zone, "cidr": zone_cidr})
    entry = next(item for item in zones if item["zone"] == zone)
    cidrs = {item["zone"]: item["cidr"] for item in zones}

    def failed(checks: Any) -> list[Any]:
        return [finding for finding in checks if finding.status == FAIL]

    def refuse(checks: Any, note: str = "") -> None:
        reasons = "; ".join(f"{finding.check}: {finding.detail}" for finding in failed(checks))
        raise GCOError(f"{zone} will not work with GCO ({reasons}){note}")

    try:
        found = describe_local_zones(region, [zone])
        checks = check_local_zone(
            zone, regional=configured["regional"], configured=cidrs, cidr=entry["cidr"]
        )
    except Exception as e:
        raise GCOError(f"Failed to check {zone}: {e}") from e
    if failed(checks):
        refuse(checks)
    details = found[0]
    if details["opt_in_status"] != "opted-in":
        formatter.print_warning(
            f"The account is not opted in to {details['group']}. Opting in applies to the whole "
            "account and every zone of the group, and undoing it needs an AWS Support case. "
            "EC2 reports whether the zone offers gp3 EBS volumes, which EKS Auto Mode needs, "
            "only after the opt-in: if it offers none, the account stays opted in and cdk.json "
            "is not changed. The AWS Local Zones features page lists each zone's volume types."
        )
        if not yes:
            confirm(f"Opt the account in to {details['group']}?", abort=True)
        try:
            opt_in_zone_group(region, details["group"])
        except Exception as e:
            raise GCOError(f"Failed to opt in to {details['group']}: {e}") from e
        formatter.print_success(f"Opted the account in to {details['group']}")
        formatter.print_info("Waiting for EC2 to answer for the zone (a few minutes)...")
        try:
            settled = wait_for_opt_in(region, zone)
            checks = check_local_zone(
                zone, regional=configured["regional"], configured=cidrs, cidr=entry["cidr"]
            )
        except Exception as e:
            raise GCOError(f"Failed to check {zone} after the opt-in: {e}") from e
        if not settled:
            formatter.print_warning(
                f"EC2 has not caught up with the opt-in yet; run 'gco stacks local-zones check "
                f"{zone}' in a few minutes"
            )
        if failed(checks):
            refuse(checks, f"; the account stays opted in to {details['group']}")
    for finding in checks:
        if finding.status in (UNKNOWN, WARN):
            formatter.print_warning(f"{finding.check}: {finding.detail}")
    if not configured["enabled"] and len(zones) > 1 and not yes:
        confirm(
            "local_zones.enabled is false; set it to true, deploying every zone it lists?",
            abort=True,
        )
    try:
        update_local_zones_config(True, zones)
    except Exception as e:
        raise GCOError(f"Failed to update cdk.json: {e}") from e
    formatter.print_success(f"Added {zone} ({entry['cidr']}) to cdk.json local_zones")
    formatter.print_info(
        "Config only: run 'gco stacks deploy-all' to create the zone's subnet and NodePools"
    )


@local_zones_cmd.command("remove")
@click.argument("zone")
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation")
@pass_config
def local_zones_remove(config: Any, zone: Any, yes: Any) -> None:
    """Remove a Local Zone from cdk.json local_zones.

    The next deploy drains the zone's nodes and deletes its NodePools and
    subnet. The account stays opted in to the zone's group. Removing an
    absent zone is a reported no-op.

    \b
    Examples:
        gco stacks local-zones remove us-west-2-lax-1a
    """
    from ..stacks import get_local_zones_config, update_local_zones_config

    formatter = get_output_formatter(config)
    try:
        configured = get_local_zones_config()
    except Exception as e:
        raise GCOError(f"Failed to read cdk.json local_zones: {e}") from e
    zones = [dict(entry) for entry in configured["zones"] if entry["zone"] != zone]
    if len(zones) == len(configured["zones"]):
        formatter.print_info(f"{zone} is not in cdk.json local_zones")
        return
    if not yes:
        formatter.print_warning(
            f"The next deploy deletes the NodePools and subnet of {zone}, ending every pod "
            "running there."
        )
        confirm(f"Remove {zone} from cdk.json local_zones?", abort=True)
    try:
        update_local_zones_config(configured["enabled"], zones)
    except Exception as e:
        raise GCOError(f"Failed to update cdk.json: {e}") from e
    formatter.print_success(f"Removed {zone} from cdk.json local_zones")
    formatter.print_info("Config only: run 'gco stacks deploy-all' to apply")


# =============================================================================
# Bedrock model default (managed-config engine veneer)
# =============================================================================


@stacks.group("bedrock")
@pass_config
def bedrock_cmd(config: Any) -> None:
    """Manage Bedrock model and reasoning defaults in cdk.json.

    Five independent model keys serve Mission sampling, the capacity advisor,
    Claude Code, Codex, and OpenCode. Codex also owns a reviewed
    reasoning-effort sibling. Every edit uses the shared managed-config
    engine: validated, atomic, idempotent, and audited.
    """


@bedrock_cmd.command("show")
@click.option("--config-path", help="Explicit cdk.json to use (default: the working directory's)")
@pass_config
def bedrock_show(config: Any, config_path: Any) -> None:
    """Show every managed Bedrock model/reasoning default and its path."""
    from ..managed_config import ManagedConfigError, get_bedrock_model_status

    formatter = get_output_formatter(config)

    try:
        status = get_bedrock_model_status(config_path=config_path)
    except ManagedConfigError as e:
        raise GCOError(str(e)) from e
    formatter.print(status)


@bedrock_cmd.command("set-mission-model")
@click.argument("model_id")
@click.option("--config-path", help="Explicit cdk.json to use (default: the working directory's)")
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation")
@pass_config
def bedrock_set_mission_model(config: Any, model_id: Any, config_path: Any, yes: Any) -> None:
    """Set context.bedrock.mission_default_model_id (Mission sampling).

    This is the default Mission sampling uses; the capacity advisor and
    `gco autopilot` have their own keys (see set-capacity-advisor-model and
    set-claude-code-model). Model and inference-profile IDs are free-form
    (custom profiles, marketplace models), so validation mirrors the runtime
    reader: a non-empty string without surrounding whitespace. Sibling
    settings (bedrock.generation_reasoning, the other model keys) are preserved.

    \b
    Examples:
        gco stacks bedrock set-mission-model us.amazon.nova-pro-v1:0
        gco stacks bedrock set-mission-model us.amazon.nova-2-lite-v1:0 -y
    """
    from ..managed_config import ManagedConfigError, set_mission_default_model

    formatter = get_output_formatter(config)

    if not yes:
        confirm(f"Set bedrock.mission_default_model_id to {model_id} in cdk.json?", abort=True)

    try:
        report = set_mission_default_model(model_id, config_path=config_path)
    except ManagedConfigError as e:
        raise GCOError(str(e)) from e

    if report.changed:
        formatter.print_success(report.summary())
        formatter.print_info(
            "Mission sampling picks this up on its next run; explicit "
            "--bedrock-model-id/env overrides still take precedence"
        )
    else:
        formatter.print_info(report.summary())


@bedrock_cmd.command("set-capacity-advisor-model")
@click.argument("model_id")
@click.option("--config-path", help="Explicit cdk.json to use (default: the working directory's)")
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation")
@pass_config
def bedrock_set_capacity_advisor_model(
    config: Any, model_id: Any, config_path: Any, yes: Any
) -> None:
    """Set context.bedrock.capacity_advisor_default_model_id.

    This is the default `gco capacity ai-recommend` and `gco capacity predict`
    use; Mission sampling and `gco autopilot` have their own keys (see
    set-mission-model and set-claude-code-model). Model and inference-profile
    IDs are free-form (custom profiles, marketplace models), so validation
    mirrors the runtime reader: a non-empty string without surrounding
    whitespace. Sibling settings (bedrock.generation_reasoning, the other model keys)
    are preserved.

    \b
    Examples:
        gco stacks bedrock set-capacity-advisor-model us.amazon.nova-pro-v1:0
        gco stacks bedrock set-capacity-advisor-model us.amazon.nova-2-lite-v1:0 -y
    """
    from ..managed_config import ManagedConfigError, set_capacity_advisor_default_model

    formatter = get_output_formatter(config)

    if not yes:
        confirm(
            f"Set bedrock.capacity_advisor_default_model_id to {model_id} in cdk.json?",
            abort=True,
        )

    try:
        report = set_capacity_advisor_default_model(model_id, config_path=config_path)
    except ManagedConfigError as e:
        raise GCOError(str(e)) from e

    if report.changed:
        formatter.print_success(report.summary())
        formatter.print_info(
            "The capacity advisor picks this up on its next run; explicit "
            "--model overrides still take precedence"
        )
    else:
        formatter.print_info(report.summary())


@bedrock_cmd.command("set-claude-code-model")
@click.argument("model_id")
@click.option("--config-path", help="Explicit cdk.json to use (default: the working directory's)")
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation")
@pass_config
def bedrock_set_claude_code_model(config: Any, model_id: Any, config_path: Any, yes: Any) -> None:
    """Set context.bedrock.claude_code_default_model_id.

    This is the session model `gco autopilot` hands to Claude Code, kept
    separate from the generation defaults (see set-mission-model and
    set-capacity-advisor-model) so repointing the interactive agent never
    repoints Mission sampling or the capacity advisor. Validation mirrors the runtime reader: a non-empty string
    without surrounding whitespace. Sibling settings are preserved.

    \b
    Examples:
        gco stacks bedrock set-claude-code-model us.anthropic.claude-sonnet-4-6
        gco stacks bedrock set-claude-code-model us.anthropic.claude-opus-4-7 -y
    """
    from ..managed_config import ManagedConfigError, set_claude_code_default_model

    formatter = get_output_formatter(config)

    if not yes:
        confirm(
            f"Set bedrock.claude_code_default_model_id to {model_id} in cdk.json?",
            abort=True,
        )

    try:
        report = set_claude_code_default_model(model_id, config_path=config_path)
    except ManagedConfigError as e:
        raise GCOError(str(e)) from e

    if report.changed:
        formatter.print_success(report.summary())
        formatter.print_info(
            "New autopilot sessions pick this up at launch; explicit "
            "--model/GCO_AUTOPILOT_MODEL overrides still take precedence"
        )
    else:
        formatter.print_info(report.summary())


@bedrock_cmd.command("set-codex-model")
@click.argument("model_id")
@click.option("--config-path", help="Explicit cdk.json to use (default: the working directory's)")
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation")
@pass_config
def bedrock_set_codex_model(config: Any, model_id: Any, config_path: Any, yes: Any) -> None:
    """Set context.bedrock.codex_default_model_id.

    This is the canonical model for Codex Autopilot sessions. The reviewed
    context.bedrock.codex.reasoning_effort remains independent and is preserved;
    review that pair together when changing model families. Explicit --model,
    GCO_AUTOPILOT_CODEX_MODEL, and GCO_AUTOPILOT_MODEL overrides still win.

    \b
    Examples:
        gco stacks bedrock set-codex-model global.openai.<model-id>
        gco stacks bedrock set-codex-model global.openai.<model-id> -y
    """
    from ..managed_config import ManagedConfigError, set_codex_default_model

    formatter = get_output_formatter(config)

    if not yes:
        confirm(
            f"Set bedrock.codex_default_model_id to {model_id} in cdk.json?",
            abort=True,
        )

    try:
        report = set_codex_default_model(model_id, config_path=config_path)
    except ManagedConfigError as e:
        raise GCOError(str(e)) from e

    if report.changed:
        formatter.print_success(report.summary())
        formatter.print_info(
            "Canonical Codex sessions pick this up at launch; explicit "
            "--model/GCO_AUTOPILOT_CODEX_MODEL/GCO_AUTOPILOT_MODEL overrides "
            "still take precedence"
        )
    else:
        formatter.print_info(report.summary())


@bedrock_cmd.command("set-codex-reasoning-effort")
@click.argument(
    "reasoning_effort",
    type=click.Choice(["minimal", "low", "medium", "high", "xhigh"], case_sensitive=True),
)
@click.option("--config-path", help="Explicit cdk.json to use (default: the working directory's)")
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation")
@pass_config
def bedrock_set_codex_reasoning_effort(
    config: Any, reasoning_effort: Any, config_path: Any, yes: Any
) -> None:
    """Set context.bedrock.codex.reasoning_effort.

    The effort applies only when Codex uses the canonical default model; any
    explicit model override omits it. Allowed values are minimal, low, medium,
    high, and xhigh.

    \b
    Examples:
        gco stacks bedrock set-codex-reasoning-effort high
        gco stacks bedrock set-codex-reasoning-effort xhigh -y
    """
    from ..managed_config import ManagedConfigError, set_codex_reasoning_effort

    formatter = get_output_formatter(config)

    if not yes:
        confirm(
            f"Set bedrock.codex.reasoning_effort to {reasoning_effort} in cdk.json?",
            abort=True,
        )

    try:
        report = set_codex_reasoning_effort(reasoning_effort, config_path=config_path)
    except ManagedConfigError as e:
        raise GCOError(str(e)) from e

    if report.changed:
        formatter.print_success(report.summary())
        formatter.print_info(
            "Canonical Codex sessions pick this up at launch; explicit model "
            "overrides intentionally omit canonical reasoning"
        )
    else:
        formatter.print_info(report.summary())


@bedrock_cmd.command("set-opencode-model")
@click.argument("model_id")
@click.option("--config-path", help="Explicit cdk.json to use (default: the working directory's)")
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation")
@pass_config
def bedrock_set_opencode_model(config: Any, model_id: Any, config_path: Any, yes: Any) -> None:
    """Set context.bedrock.opencode_default_model_id.

    This is the canonical model for OpenCode Autopilot sessions. OpenCode has
    no engine-owned reasoning sibling, so this single key is the whole
    default. Explicit --model, GCO_AUTOPILOT_OPENCODE_MODEL, and
    GCO_AUTOPILOT_MODEL overrides still win.

    \b
    Examples:
        gco stacks bedrock set-opencode-model global.moonshotai.<model-id>
        gco stacks bedrock set-opencode-model us.moonshotai.<model-id> -y
    """
    from ..managed_config import ManagedConfigError, set_opencode_default_model

    formatter = get_output_formatter(config)

    if not yes:
        confirm(
            f"Set bedrock.opencode_default_model_id to {model_id} in cdk.json?",
            abort=True,
        )

    try:
        report = set_opencode_default_model(model_id, config_path=config_path)
    except ManagedConfigError as e:
        raise GCOError(str(e)) from e

    if report.changed:
        formatter.print_success(report.summary())
        formatter.print_info(
            "Canonical OpenCode sessions pick this up at launch; explicit "
            "--model/GCO_AUTOPILOT_OPENCODE_MODEL/GCO_AUTOPILOT_MODEL overrides "
            "still take precedence"
        )
    else:
        formatter.print_info(report.summary())


# =============================================================================
# FSx commands
# =============================================================================


@stacks.group("fsx")
@pass_config
def fsx_cmd(config: Any) -> None:
    """Manage FSx for Lustre configuration."""


@fsx_cmd.command("status")
@click.option("--region", "-r", help="Show config for specific region")
@pass_config
def fsx_status(config: Any, region: Any) -> None:
    """Show current FSx for Lustre configuration status."""
    from ..stacks import get_fsx_config

    formatter = get_output_formatter(config)

    try:
        fsx_config = get_fsx_config(region)
        if region:
            formatter.print_info(f"FSx config for region: {region}")
        else:
            formatter.print_info("Global FSx config:")
        associations = fsx_config.get("data_repository_associations")
        if associations and config.output_format == "table":
            # A table cell would size its column by the whole list, so the
            # configuration shows the count and the associations get a table
            # of their own.
            formatter.print({**fsx_config, "data_repository_associations": len(associations)})
            formatter.print_info(f"Data repository associations ({len(associations)}):")
            formatter.print([_fsx_association_row(association) for association in associations])
        else:
            formatter.print(fsx_config)
    except Exception as e:
        raise GCOError(f"Failed to get FSx config: {e}") from e


def _fsx_association_row(association: Mapping[str, Any]) -> dict[str, Any]:
    """One data repository association as a table row, its event lists joined."""
    return {
        "file_system_path": association["file_system_path"],
        "data_repository_path": association["data_repository_path"],
        "auto_import": ", ".join(association["auto_import"]) or "off",
        "auto_export": ", ".join(association["auto_export"]) or "off",
        "batch_import_metadata_on_create": association["batch_import_metadata_on_create"],
        "imported_file_chunk_size_mib": association["imported_file_chunk_size_mib"],
    }


#: Per-unit storage throughput (MB/s per TiB) FSx for Lustre accepts for each
#: SSD deployment type, with the value ``fsx enable`` writes by default — the
#: same tables ConfigLoader validates against (gco/fsx_lustre_config.py).
#: SCRATCH file systems take none.
_FSX_THROUGHPUT_CHOICES: dict[str, tuple[tuple[int, ...], int]] = {
    deployment_type: (choices, FSX_DEFAULT_THROUGHPUT[deployment_type])
    for deployment_type, choices in FSX_THROUGHPUT_CHOICES.items()
}


@fsx_cmd.command("enable")
@click.option("--region", "-r", help="Enable FSx for specific region only")
@click.option("--storage-capacity", "-s", default=1200, help="Storage capacity in GiB (min 1200)")
@click.option(
    "--deployment-type",
    "-d",
    type=click.Choice(["SCRATCH_1", "SCRATCH_2", "PERSISTENT_1", "PERSISTENT_2"]),
    default="SCRATCH_2",
    help="FSx deployment type",
)
@click.option(
    "--throughput",
    "-t",
    type=int,
    default=None,
    help=(
        "Per-unit storage throughput in MB/s per TiB, PERSISTENT types only: 50, 100 or "
        "200 for PERSISTENT_1 (default 200); 125, 250, 500 or 1000 for PERSISTENT_2 "
        "(default 250)"
    ),
)
@click.option(
    "--compression",
    "-c",
    type=click.Choice(["LZ4", "NONE"]),
    default="LZ4",
    help="Data compression type (data_compression_type)",
)
@click.option(
    "--import-path",
    help=(
        "S3 path for data import (s3://bucket/prefix); not with PERSISTENT_2, which links "
        "to S3 through data_repository_associations in cdk.json"
    ),
)
@click.option(
    "--export-path",
    help="S3 path for data export in the import bucket (s3://bucket/prefix); not with PERSISTENT_2",
)
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation")
@pass_config
def fsx_enable(
    config: Any,
    region: Any,
    storage_capacity: Any,
    deployment_type: Any,
    throughput: Any,
    compression: Any,
    import_path: Any,
    export_path: Any,
    yes: Any,
) -> None:
    """Enable FSx for Lustre in the stack configuration.

    FSx for Lustre provides high-performance parallel file system storage
    ideal for ML training workloads requiring high throughput and low latency.

    --throughput sets the per-unit storage throughput of a PERSISTENT file
    system, which each type limits to its own values (PERSISTENT_2 rejects
    PERSISTENT_1's 200). SCRATCH file systems have no such setting, so none
    is written for them and the option is refused.

    --import-path and --export-path are the file system's own link to S3,
    which PERSISTENT_2 does not take: link a PERSISTENT_2 file system by
    listing its data_repository_associations in cdk.json instead (see
    docs/CUSTOMIZATION.md).

    The command writes the configuration it shows: an option you leave out
    is removed from the block, so an import path, export path or throughput
    from an earlier run does not carry over. Keys it has no option for, such
    as file_system_type_version and data_repository_associations, stay as
    they are.

    \b
    Examples:
        gco stacks fsx enable
        gco stacks fsx enable --region us-east-1
        gco stacks fsx enable --storage-capacity 2400 --deployment-type PERSISTENT_2
        gco stacks fsx enable -d PERSISTENT_2 --throughput 500
        gco stacks fsx enable -r us-west-2 --import-path s3://my-bucket/training-data
    """
    from ..stacks import update_fsx_config

    formatter = get_output_formatter(config)

    if storage_capacity < 1200:
        raise GCOError("Storage capacity must be at least 1200 GiB")

    if deployment_type == "PERSISTENT_2" and (import_path or export_path):
        raise GCOError(
            "--import-path and --export-path do not work with PERSISTENT_2: FSx for "
            "Lustre links a PERSISTENT_2 file system to S3 only through data repository "
            "associations. Leave both out and list the links under "
            "data_repository_associations in cdk.json (the fsx_lustre block, or the Region's "
            "fsx_lustre_regions entry; see docs/CUSTOMIZATION.md), or use --deployment-type "
            "PERSISTENT_1 or SCRATCH_2"
        )

    choices = _FSX_THROUGHPUT_CHOICES.get(deployment_type)
    if choices is None:
        if throughput is not None:
            raise GCOError(
                "--throughput applies only to PERSISTENT_1 and PERSISTENT_2; "
                f"{deployment_type} file systems have no per-unit storage throughput"
            )
    else:
        allowed, default_throughput = choices
        if throughput is None:
            throughput = default_throughput
        elif throughput not in allowed:
            accepted = ", ".join(str(value) for value in allowed[:-1])
            raise GCOError(
                f"{deployment_type} accepts {accepted} or {allowed[-1]} MB/s per TiB, "
                f"not {throughput}"
            )

    scope = f"region {region}" if region else "all regions (global)"

    if not yes:
        formatter.print_info(f"FSx for Lustre configuration for {scope}:")
        formatter.print_info(f"  Storage Capacity: {storage_capacity} GiB")
        formatter.print_info(f"  Deployment Type: {deployment_type}")
        if throughput is not None:
            formatter.print_info(f"  Throughput: {throughput} MB/s per TiB")
        formatter.print_info(f"  Compression: {compression}")
        if import_path:
            formatter.print_info(f"  Import Path: {import_path}")
        if export_path:
            formatter.print_info(f"  Export Path: {export_path}")
        confirm(f"\nEnable FSx for Lustre for {scope}?", abort=True)

    try:
        fsx_settings = {
            "enabled": True,
            "storage_capacity_gib": storage_capacity,
            "deployment_type": deployment_type,
            "per_unit_storage_throughput": throughput,
            "data_compression_type": compression,
            "import_path": import_path,
            "export_path": export_path,
            "auto_import_policy": "NEW_CHANGED_DELETED" if import_path else None,
        }

        # The options left out are removed, so the block holds what the
        # summary above showed: an import path, export path or PERSISTENT
        # throughput written by an earlier run does not linger, and the
        # deprecated node_group key goes. Only keys of fsx_settings are
        # removed, so the ones the command has no option for
        # (file_system_type_version, data_repository_associations) stay.
        unset = [key for key, value in fsx_settings.items() if value is None]
        update_fsx_config(fsx_settings, region, remove=[*unset, "node_group"])
        formatter.print_success(f"FSx for Lustre enabled in cdk.json for {scope}")
        if region:
            formatter.print_info(
                f"Run 'gco stacks deploy {config.project_name}-{region}' to apply changes"
            )
        else:
            formatter.print_info("Run 'gco stacks deploy' to apply changes")

    except Exception as e:
        raise GCOError(f"Failed to enable FSx: {e}") from e


@fsx_cmd.command("disable")
@click.option("--region", "-r", help="Disable FSx for specific region only")
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation")
@pass_config
def fsx_disable(config: Any, region: Any, yes: Any) -> None:
    """Disable FSx for Lustre in the stack configuration.

    Note: This only updates the configuration. Run 'gco stacks deploy'
    to apply changes. Existing FSx file systems will be deleted.

    \b
    Examples:
        gco stacks fsx disable
        gco stacks fsx disable --region us-east-1
    """
    from ..stacks import update_fsx_config

    formatter = get_output_formatter(config)

    scope = f"region {region}" if region else "all regions (global)"

    if not yes:
        formatter.print_warning(f"This will disable FSx for Lustre for {scope}.")
        formatter.print_warning("Existing FSx file systems will be deleted on next deploy.")
        confirm("Are you sure?", abort=True)

    try:
        update_fsx_config({"enabled": False}, region)
        formatter.print_success(f"FSx for Lustre disabled in cdk.json for {scope}")
        if region:
            formatter.print_info(
                f"Run 'gco stacks deploy {config.project_name}-{region}' to apply changes"
            )
        else:
            formatter.print_info("Run 'gco stacks deploy' to apply changes")

    except Exception as e:
        raise GCOError(f"Failed to disable FSx: {e}") from e


# =============================================================================
# AWS PCS commands
# =============================================================================


@stacks.group("pcs")
@pass_config
def pcs_cmd(config: Any) -> None:
    """AWS Parallel Computing Service as a Slurm backend (cdk.json pcs).

    'enable' / 'disable' edit the block (managed mode creates the cluster on
    the next deploy; existing mode fronts a cluster you already run),
    'status' shows what is configured and, once deployed, what the regional
    stack published, and 'preflight' checks the account before a deploy
    ('gco stacks deploy' runs it too). See docs/PCS.md.
    """


def _pcs_stack_name(config: Any, region: str) -> str:
    return f"{config.regional_stack_prefix}-{region}"


@pcs_cmd.command("status")
@click.option("--region", "-r", help="AWS region (default: first deployment region)")
@click.option("--all-regions", "-A", is_flag=True, help="Show status across all deployment regions")
@pass_config
def pcs_status(config: Any, region: Any, all_regions: bool) -> None:
    """Configured and deployed AWS PCS state per region.

    Reads the validated cdk.json block (mode, cluster, node groups, queues,
    identity) and the regional stack's PCS outputs when the stack is deployed
    (cluster id, Slurm version, REST mode, login node group).

    \b
    Examples:
        gco stacks pcs status
        gco -o json stacks pcs status --all-regions
    """
    from gco.pcs_config import managed_cluster_name

    from .. import pcs_login, pcs_preflight

    formatter = get_output_formatter(config)
    documents: list[dict[str, Any]] = []
    failures = 0
    for target in _target_regions(config, region, all_regions):
        try:
            block = pcs_preflight.load_pcs_config(target)
        except pcs_preflight.PcsPreflightError as exc:
            formatter.print_error(f"[{target}] {exc}")
            failures += 1
            continue
        managed = block["managed"]
        document: dict[str, Any] = {
            "region": target,
            "enabled": block["enabled"],
            "mode": block["mode"],
            "cluster_id": block["cluster_id"],
            "endpoint_cidr": block["endpoint_cidr"],
            "identity": block["identity"]["name"],
            "cluster_name": (
                managed_cluster_name(block, _project_name()) if block["mode"] == "managed" else None
            ),
            "slurm_version": managed["slurm_version"],
            "node_groups": [
                {
                    "name": g["name"],
                    "instance_types": g["instance_types"],
                    "min_nodes": g["min_nodes"],
                    "max_nodes": g["max_nodes"],
                    "purchase_option": g["purchase_option"],
                    "ami": g["ami"],
                    "efa": g["efa"],
                }
                for g in managed["node_groups"]
            ],
            "queues": [
                {"name": q["name"], "node_groups": q["node_groups"], "default": q["default"]}
                for q in managed["queues"]
            ],
            "login": managed["login"]["enabled"],
            "deployed": None,
        }
        try:
            outputs = pcs_login.stack_outputs(target, _pcs_stack_name(config, target))
        except pcs_login.PcsLoginError as exc:
            formatter.print_warning(f"[{target}] could not read the regional stack: {exc}")
            outputs = {}
        deployed = {
            key.removeprefix("Pcs"): value
            for key, value in outputs.items()
            if key.startswith("Pcs")
        }
        document["deployed"] = deployed or None
        documents.append(document)
        if config.output_format == "table":
            _print_pcs_status(formatter, document)
    if documents and config.output_format != "table":
        formatter.print(documents if all_regions else documents[0])
    if failures:
        sys.exit(1)


def _print_pcs_status(formatter: Any, document: Mapping[str, Any]) -> None:
    region = document["region"]
    state = "enabled" if document["enabled"] else "disabled"
    formatter.print_info(f"AWS PCS in {region}: {state}, {document['mode']} mode")
    if document["mode"] == "existing":
        formatter.print_info(f"  cluster: {document['cluster_id']}")
        if document["endpoint_cidr"]:
            formatter.print_info(f"  endpoint CIDR: {document['endpoint_cidr']}")
    else:
        formatter.print_info(
            f"  cluster: {document['cluster_name']} (Slurm {document['slurm_version']}), "
            f"login node {'on' if document['login'] else 'off'}"
        )
        formatter.print(
            document["node_groups"],
            columns=[
                "name",
                "instance_types",
                "min_nodes",
                "max_nodes",
                "purchase_option",
                "ami",
                "efa",
            ],
        )
        formatter.print(document["queues"], columns=["name", "node_groups", "default"])
    formatter.print_info(f"  identity: {document['identity']}")
    deployed = document["deployed"]
    if deployed:
        formatter.print_info(
            "  deployed: " + ", ".join(f"{key} {value}" for key, value in sorted(deployed.items()))
        )
    else:
        formatter.print_info("  deployed: no (the regional stack publishes no PCS outputs)")


@pcs_cmd.command("enable")
@click.option(
    "--region",
    "-r",
    help="Enable PCS for this region only (a pcs_regions overlay instead of the global block)",
)
@click.option(
    "--mode",
    type=click.Choice(["managed", "existing"]),
    default=None,
    help="managed: GCO creates the cluster (default); existing: front a cluster you run",
)
@click.option(
    "--cluster-id", help="The existing cluster's id (pcs_...), required for existing mode"
)
@click.option(
    "--endpoint-cidr",
    help="IPv4 range the API pod may reach slurmrestd in (existing mode, a peered VPC)",
)
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation")
@pass_config
def pcs_enable(
    config: Any,
    region: Any,
    mode: str | None,
    cluster_id: str | None,
    endpoint_cidr: str | None,
    yes: bool,
) -> None:
    """Turn AWS PCS on in cdk.json (apply with 'gco stacks deploy').

    Managed mode (the default) makes the regional stack create a PCS cluster
    from the pcs.managed block: node groups, queues, the login node, the EFS
    home and the lifecycle actions. Existing mode points the API at a cluster
    you already run; 'gco stacks pcs preflight' then checks it.

    \b
    Examples:
        gco stacks pcs enable
        gco stacks pcs enable --region us-east-1
        gco stacks pcs enable --mode existing --cluster-id pcs_0123456789abcdef
        gco stacks pcs enable --mode existing --cluster-id pcs_0123456789abcdef --endpoint-cidr 10.42.0.0/16
    """
    from gco.pcs_config import PcsConfigError, validate_pcs_config

    from ..stacks import get_pcs_config, update_pcs_config

    formatter = get_output_formatter(config)
    scope = f"region {region}" if region else "all regions (global)"
    settings: dict[str, Any] = {"enabled": True}
    if mode:
        settings["mode"] = mode
    if cluster_id:
        settings["cluster_id"] = cluster_id
    if endpoint_cidr:
        settings["endpoint_cidr"] = endpoint_cidr
    try:
        current = get_pcs_config(region)
        merged = {
            k: v for k, v in current.items() if k not in ("is_region_specific", "region")
        } | settings
        validate_pcs_config(merged)
    except PcsConfigError as exc:
        raise GCOError(f"Refusing to write an invalid pcs block: {exc}") from exc
    except Exception as exc:
        raise GCOError(f"Failed to read cdk.json: {exc}") from exc
    effective_mode = str(merged.get("mode") or "managed")
    if not yes:
        formatter.print_info(f"AWS PCS configuration for {scope}:")
        formatter.print_info(f"  Mode: {effective_mode}")
        if effective_mode == "existing":
            formatter.print_info(f"  Cluster: {merged.get('cluster_id')}")
            if merged.get("endpoint_cidr"):
                formatter.print_info(f"  Endpoint CIDR: {merged['endpoint_cidr']}")
        else:
            formatter.print_info("  The regional stack creates the cluster from pcs.managed")
        confirm(f"\nEnable AWS PCS for {scope}?", abort=True)
    try:
        update_pcs_config(settings, region)
    except Exception as exc:
        raise GCOError(f"Failed to enable PCS: {exc}") from exc
    formatter.print_success(f"AWS PCS enabled in cdk.json for {scope} ({effective_mode} mode)")
    formatter.print_info("Run 'gco stacks pcs preflight' to check the account, then")
    if region:
        formatter.print_info(f"'gco stacks deploy {_pcs_stack_name(config, str(region))}' to apply")
    else:
        formatter.print_info("'gco stacks deploy-all' to apply")


@pcs_cmd.command("disable")
@click.option(
    "--region",
    "-r",
    help="Disable PCS for this region only (a pcs_regions overlay instead of the global block)",
)
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation")
@pass_config
def pcs_disable(config: Any, region: Any, yes: bool) -> None:
    """Turn AWS PCS off in cdk.json (apply with 'gco stacks deploy').

    In managed mode the next deploy deletes the cluster, its node groups and
    queues (pcs.managed.removal_policy decides whether they are retained
    instead); the shared EFS home directory stays.

    \b
    Examples:
        gco stacks pcs disable
        gco stacks pcs disable --region us-east-1
    """
    from ..stacks import update_pcs_config

    formatter = get_output_formatter(config)
    scope = f"region {region}" if region else "all regions (global)"
    if not yes:
        formatter.print_warning(f"This will disable AWS PCS for {scope}.")
        formatter.print_warning(
            "A managed cluster, its node groups and queues are deleted on the next deploy "
            "unless pcs.managed.removal_policy is 'retain'."
        )
        confirm("Are you sure?", abort=True)
    try:
        update_pcs_config({"enabled": False}, region)
    except Exception as exc:
        raise GCOError(f"Failed to disable PCS: {exc}") from exc
    formatter.print_success(f"AWS PCS disabled in cdk.json for {scope}")
    if region:
        formatter.print_info(
            f"Run 'gco stacks deploy {_pcs_stack_name(config, str(region))}' to apply"
        )
    else:
        formatter.print_info("Run 'gco stacks deploy-all' to apply")


@pcs_cmd.command("preflight")
@click.option("--region", "-r", help="AWS region (default: first deployment region)")
@click.option("--all-regions", "-A", is_flag=True, help="Check every deployment region")
@pass_config
def pcs_preflight_command(config: Any, region: Any, all_regions: bool) -> None:
    """Check the account before a deploy with AWS PCS on.

    Existing mode: the cluster exists and is ACTIVE on Slurm 25.11/26.05 with
    the REST API on, its security group admits tcp/6820 from the EKS cluster,
    and it sits in the regional VPC (or pcs.endpoint_cidr covers its REST
    endpoint). Managed mode: PCS answers in the region, every instance type
    exists with the expected architecture (and EFA when asked), capacity
    reservations match their node groups, and the Spot service-linked role
    exists when a group buys Spot. AWS errors are warnings, never failures.
    Exits 1 when a region has a failure.

    \b
    Examples:
        gco stacks pcs preflight
        gco -o json stacks pcs preflight -r us-east-1
    """
    from .. import pcs_preflight

    formatter = get_output_formatter(config)
    regions = _target_regions(config, region, all_regions)
    reports, errors = _preflight_reports(formatter, _PCS_PREFLIGHT, regions, force_enabled=False)
    if config.output_format != "table":
        formatter.print(pcs_preflight.summarize(reports))
    else:
        for report in reports:
            print(pcs_preflight.render_report(report))
    if errors or any(not report.ok for report in reports):
        sys.exit(1)


def _import_pcs_preflight() -> ModuleType:
    from cli import pcs_preflight

    return pcs_preflight


def _import_hyperpod_preflight() -> ModuleType:
    from cli import hyperpod_preflight

    return hyperpod_preflight


@dataclass(frozen=True)
class _PreflightFeature:
    """A feature whose preflight module is shaped like :mod:`cli.pcs_preflight`.

    The module is imported when needed, through a literal import per feature
    (the CLI keeps boto3 off its import path until a command runs, the module
    set stays static for the import audit, and tests patch the module's
    functions on the module object the import returns).
    """

    key: str  # the cdk.json block and the --enable override name
    label: str  # how messages name the feature
    skip_flag: str  # the deploy flag that bypasses the preflight
    importer: Callable[[], ModuleType]  # the preflight module under cli/
    loader: str  # module function: (region, *, force_enabled) -> validated block
    error: str  # module exception for a block that cannot be read or validated
    #: Module function ``() -> dict`` of extra keyword arguments ``run_preflight``
    #: takes beyond the block (HyperPod: the cluster minor from cdk.json), or
    #: ``None`` when the block is all it needs.
    run_kwargs: str | None = None

    def module(self) -> ModuleType:
        return self.importer()

    def load(self, region: str, *, force_enabled: bool) -> dict[str, Any]:
        """The validated block, or raise the module's error."""
        block: dict[str, Any] = getattr(self.module(), self.loader)(
            region, force_enabled=force_enabled
        )
        return block

    def run(self, region: str, block: Mapping[str, Any], *, project: str) -> Any:
        """The module's ``run_preflight`` for one Region, or raise the module's error."""
        module = self.module()
        kwargs: dict[str, Any] = getattr(module, self.run_kwargs)() if self.run_kwargs else {}
        return module.run_preflight(region, block, project=project, **kwargs)

    def error_type(self) -> type[Exception]:
        error: type[Exception] = getattr(self.module(), self.error)
        return error


_PCS_PREFLIGHT = _PreflightFeature(
    key="pcs",
    label="AWS PCS",
    skip_flag="--skip-pcs-preflight",
    importer=_import_pcs_preflight,
    loader="load_pcs_config",
    error="PcsPreflightError",
)
_HYPERPOD_PREFLIGHT = _PreflightFeature(
    key="hyperpod",
    label="SageMaker HyperPod",
    skip_flag="--skip-hyperpod-preflight",
    importer=_import_hyperpod_preflight,
    loader="load_hyperpod_config",
    error="HyperpodPreflightError",
    run_kwargs="preflight_kwargs",
)


def _preflight_reports(
    formatter: Any, feature: _PreflightFeature, regions: list[str], *, force_enabled: bool
) -> tuple[list[Any], int]:
    """Run the feature's preflight for each region; a bad block (or cdk.json) counts as an error."""
    project = _project_name()
    reports: list[Any] = []
    errors = 0
    for target in regions:
        try:
            block = feature.load(target, force_enabled=force_enabled)
            reports.append(feature.run(target, block, project=project))
        except feature.error_type() as exc:
            formatter.print_error(f"[{target}] {exc}")
            errors += 1
    return reports, errors


def _feature_enabled_regions(
    feature: _PreflightFeature, regions: list[str], *, force_enabled: bool
) -> list[str]:
    """The regions whose cdk.json block (or the --enable override) turns the feature on."""
    enabled: list[str] = []
    for target in regions:
        try:
            block = feature.load(target, force_enabled=force_enabled)
        except feature.error_type():
            # The deploy's own synth reports the bad block with the full message.
            continue
        if block["enabled"]:
            enabled.append(target)
    return enabled


def _regional_stack_regions(config: Any, stack_name: str | None) -> list[str]:
    """The workload regions a deploy touches: one base regional stack's, or all of them."""
    cdk_regions = _load_cdk_json()
    regional = [str(r) for r in (cdk_regions.get("regional") or [])] if cdk_regions else []
    if stack_name is None:
        return regional
    prefix = f"{config.regional_stack_prefix}-"
    if not stack_name.startswith(prefix):
        return []
    region = stack_name.removeprefix(prefix)
    return [region] if region in regional else []


def _preflight_before_deploy(
    formatter: Any,
    config: Any,
    feature: _PreflightFeature,
    *,
    stack_name: str | None,
    enable: Mapping[str, str],
    skip: bool,
) -> None:
    """Run a feature's preflight for the regional stacks a deploy covers; exit 1 on a failure.

    Only regions with the feature on (in cdk.json, or through ``--enable``)
    are checked. The feature's skip flag bypasses it for a deploy that must
    go ahead regardless, for example to roll a fix to the cluster itself.
    """
    if skip:
        return
    module = feature.module()
    force_enabled = feature.key in (enable.get("feature_enabled_overrides") or "").split(",")
    regions = _feature_enabled_regions(
        feature, _regional_stack_regions(config, stack_name), force_enabled=force_enabled
    )
    if not regions:
        return
    formatter.print_info(f"{feature.label} preflight for {', '.join(regions)}...")
    reports, errors = _preflight_reports(formatter, feature, regions, force_enabled=force_enabled)
    failed = [report for report in reports if not report.ok]
    for report in failed:
        print(module.render_report(report))
    if errors or failed:
        raise GCOError(
            f"{feature.label} preflight failed; fix the findings above (or pass "
            f"{feature.skip_flag} to deploy anyway)"
        )
    for report in reports:
        warnings = [c for c in report.checks if c.status == module.WARN]
        for check in warnings:
            formatter.print_warning(f"[{report.region}] {check.name}: {check.detail}")
    formatter.print_success(f"{feature.label} preflight passed for {', '.join(regions)}")


# =============================================================================
# SageMaker HyperPod commands
# =============================================================================


@stacks.group("hyperpod")
@pass_config
def hyperpod_cmd(config: Any) -> None:
    """SageMaker HyperPod instance groups as nodes of the regional EKS cluster (cdk.json hyperpod).

    'enable' / 'disable' edit the block (the next deploy creates or deletes
    the HyperPod cluster), 'status' shows what is configured and, once
    deployed, the cluster SageMaker reports, and 'preflight' checks the
    account before a deploy ('gco stacks deploy' runs it too). See
    docs/HYPERPOD.md.
    """


def _hyperpod_stack_name(config: Any, region: str) -> str:
    return f"{config.regional_stack_prefix}-{region}"


@hyperpod_cmd.command("status")
@click.option("--region", "-r", help="AWS region (default: first deployment region)")
@click.option("--all-regions", "-A", is_flag=True, help="Show status across all deployment regions")
@pass_config
def hyperpod_status(config: Any, region: Any, all_regions: bool) -> None:
    """Configured and deployed SageMaker HyperPod state per region.

    Reads the validated cdk.json block (cluster name, node recovery, zone,
    instance groups, Kueue quotas) and, when the regional stack is deployed
    with HyperPod on, the cluster SageMaker describes under the published
    name: its status and every instance group's current and target counts.

    \b
    Examples:
        gco stacks hyperpod status
        gco -o json stacks hyperpod status --all-regions
    """
    from gco.hyperpod_config import cluster_name

    from .. import hyperpod_preflight, hyperpod_status

    formatter = get_output_formatter(config)
    documents: list[dict[str, Any]] = []
    failures = 0
    for target in _target_regions(config, region, all_regions):
        try:
            block = hyperpod_preflight.load_hyperpod_config(target)
        except hyperpod_preflight.HyperpodPreflightError as exc:
            formatter.print_error(f"[{target}] {exc}")
            failures += 1
            continue
        document: dict[str, Any] = {
            "region": target,
            "enabled": block["enabled"],
            "cluster_name": cluster_name(block, _project_name()),
            "node_recovery": block["node_recovery"],
            "availability_zone": block["availability_zone"],
            "removal_policy": block["removal_policy"],
            "instance_groups": [
                {
                    "name": g["name"],
                    "instance_type": g["instance_type"],
                    "instance_count": g["instance_count"],
                    "threads_per_core": g["threads_per_core"],
                    "training_plan_arn": g["training_plan_arn"],
                    "data_volume_size_gb": g["data_volume_size_gb"],
                }
                for g in block["instance_groups"]
            ],
            "queue": dict(block["queue"]),
            "deployed": None,
        }
        try:
            deployed = hyperpod_status.deployed_cluster(
                target, _hyperpod_stack_name(config, target)
            )
        except hyperpod_status.HyperpodStatusError as exc:
            formatter.print_warning(f"[{target}] could not read the deployed cluster: {exc}")
            deployed = None
        document["deployed"] = deployed.to_dict() if deployed else None
        documents.append(document)
        if config.output_format == "table":
            _print_hyperpod_status(formatter, document)
    if documents and config.output_format != "table":
        formatter.print(documents if all_regions else documents[0])
    if failures:
        sys.exit(1)


def _print_hyperpod_status(formatter: Any, document: Mapping[str, Any]) -> None:
    region = document["region"]
    state = "enabled" if document["enabled"] else "disabled"
    formatter.print_info(f"SageMaker HyperPod in {region}: {state}")
    zone = document["availability_zone"] or "first EKS-supported subnet"
    formatter.print_info(
        f"  cluster: {document['cluster_name']}, node recovery {document['node_recovery']}, "
        f"zone {zone}, removal policy {document['removal_policy']}"
    )
    formatter.print(
        document["instance_groups"],
        columns=[
            "name",
            "instance_type",
            "instance_count",
            "threads_per_core",
            "training_plan_arn",
            "data_volume_size_gb",
        ],
    )
    queue = document["queue"]
    formatter.print_info(
        f"  queue quotas: cpu {queue['max_cpu']}, memory {queue['max_memory']}, "
        f"gpu {queue['max_gpu']}"
    )
    deployed = document["deployed"]
    if not deployed:
        formatter.print_info("  deployed: no (the regional stack publishes no HyperPod cluster)")
        return
    formatter.print_info(f"  deployed: {deployed['name']} {deployed['status']} ({deployed['arn']})")
    if deployed["failure_message"]:
        formatter.print_warning(f"  failure: {deployed['failure_message']}")
    formatter.print(
        deployed["instance_groups"],
        columns=["name", "instance_type", "current", "target", "status"],
    )


@hyperpod_cmd.command("enable")
@click.option(
    "--region",
    "-r",
    help=(
        "Enable HyperPod for this region only (a hyperpod_regions overlay instead of the "
        "global block)"
    ),
)
@click.option(
    "--instance-type",
    help="The instance group's HyperPod instance type (default: ml.g5.8xlarge, or as configured)",
)
@click.option(
    "--instance-count",
    type=int,
    help=(
        "Instances in the instance group (default: 1, or as configured; 0 keeps the group "
        "defined but empty)"
    ),
)
@click.option(
    "--training-plan-arn",
    help="A SageMaker Training Plan the instance group launches into (see 'gco capacity training-plans')",
)
@click.option(
    "--availability-zone",
    help=(
        "The zone the instance groups launch into (default: the first EKS-supported "
        "private subnet's zone)"
    ),
)
@click.option("--cluster-name", help="The HyperPod cluster name (default: <project>-hyperpod)")
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation")
@pass_config
def hyperpod_enable(
    config: Any,
    region: Any,
    instance_type: Any,
    instance_count: Any,
    training_plan_arn: Any,
    availability_zone: Any,
    cluster_name: Any,
    yes: bool,
) -> None:
    """Turn SageMaker HyperPod on in cdk.json (apply with 'gco stacks deploy').

    The next deploy creates an EKS-orchestrated HyperPod cluster whose
    instance groups join the regional EKS cluster as nodes. The instance
    group options rewrite the block's first (or only) instance group; edit
    cdk.json directly for several groups. 'gco stacks hyperpod preflight'
    then checks the account.

    \b
    Examples:
        gco stacks hyperpod enable
        gco stacks hyperpod enable --instance-type ml.g5.8xlarge --instance-count 1
        gco stacks hyperpod enable --region us-east-1 --availability-zone us-east-1b
        gco stacks hyperpod enable --training-plan-arn arn:aws:sagemaker:us-east-1:123456789012:training-plan/p5
    """
    from gco.hyperpod_config import HyperpodConfigError, validate_hyperpod_config
    from gco.hyperpod_config import cluster_name as effective_cluster_name

    from ..stacks import get_hyperpod_config, update_hyperpod_config

    formatter = get_output_formatter(config)
    scope = f"region {region}" if region else "all regions (global)"
    settings: dict[str, Any] = {"enabled": True}
    if availability_zone:
        settings["availability_zone"] = availability_zone
    if cluster_name:
        settings["cluster_name"] = cluster_name
    try:
        current = get_hyperpod_config(region)
        group_options = {
            "instance_type": instance_type,
            "instance_count": instance_count,
            "training_plan_arn": training_plan_arn,
        }
        if any(value is not None for value in group_options.values()):
            existing = current.get("instance_groups")
            first = existing[0] if isinstance(existing, list) and existing else {}
            group = {
                **(first if isinstance(first, Mapping) else {}),
                **{key: value for key, value in group_options.items() if value is not None},
            }
            group.setdefault("name", "accelerated")
            settings["instance_groups"] = [group]
        merged = {
            k: v for k, v in current.items() if k not in ("is_region_specific", "region")
        } | settings
        validated = validate_hyperpod_config(merged)
    except HyperpodConfigError as exc:
        raise GCOError(f"Refusing to write an invalid hyperpod block: {exc}") from exc
    except Exception as exc:
        raise GCOError(f"Failed to read the HyperPod configuration: {exc}") from exc
    if not yes:
        formatter.print_info(f"SageMaker HyperPod configuration for {scope}:")
        formatter.print_info(
            f"  Cluster: {effective_cluster_name(validated, _project_name())}, "
            f"zone {validated['availability_zone'] or 'first EKS-supported subnet'}"
        )
        for group in validated["instance_groups"]:
            plan = (
                f", training plan {group['training_plan_arn']}"
                if group["training_plan_arn"]
                else ""
            )
            formatter.print_info(
                f"  Instance group {group['name']}: {group['instance_count']} x "
                f"{group['instance_type']}{plan}"
            )
        confirm(f"\nEnable SageMaker HyperPod for {scope}?", abort=True)
    try:
        update_hyperpod_config(settings, region)
    except Exception as exc:
        raise GCOError(f"Failed to enable HyperPod: {exc}") from exc
    formatter.print_success(f"SageMaker HyperPod enabled in cdk.json for {scope}")
    formatter.print_info("Run 'gco stacks hyperpod preflight' to check the account, then")
    if region:
        formatter.print_info(
            f"'gco stacks deploy {_hyperpod_stack_name(config, str(region))}' to apply"
        )
    else:
        formatter.print_info("'gco stacks deploy-all' to apply")


@hyperpod_cmd.command("disable")
@click.option(
    "--region",
    "-r",
    help=(
        "Disable HyperPod for this region only (a hyperpod_regions overlay instead of the "
        "global block)"
    ),
)
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation")
@pass_config
def hyperpod_disable(config: Any, region: Any, yes: bool) -> None:
    """Turn SageMaker HyperPod off in cdk.json (apply with 'gco stacks deploy').

    The next deploy deletes the HyperPod cluster and its instances
    (hyperpod.removal_policy 'retain' keeps the cluster, its execution role
    and security group when the stack itself is deleted).

    \b
    Examples:
        gco stacks hyperpod disable
        gco stacks hyperpod disable --region us-east-1
    """
    from ..stacks import update_hyperpod_config

    formatter = get_output_formatter(config)
    scope = f"region {region}" if region else "all regions (global)"
    if not yes:
        formatter.print_warning(f"This will disable SageMaker HyperPod for {scope}.")
        formatter.print_warning(
            "The HyperPod cluster and its instances are deleted on the next deploy; "
            "work running on them is lost."
        )
        confirm("Are you sure?", abort=True)
    try:
        update_hyperpod_config({"enabled": False}, region)
    except Exception as exc:
        raise GCOError(f"Failed to disable HyperPod: {exc}") from exc
    formatter.print_success(f"SageMaker HyperPod disabled in cdk.json for {scope}")
    if region:
        formatter.print_info(
            f"Run 'gco stacks deploy {_hyperpod_stack_name(config, str(region))}' to apply"
        )
    else:
        formatter.print_info("Run 'gco stacks deploy-all' to apply")


@hyperpod_cmd.command("preflight")
@click.option("--region", "-r", help="AWS region (default: first deployment region)")
@click.option("--all-regions", "-A", is_flag=True, help="Check every deployment region")
@pass_config
def hyperpod_preflight_command(config: Any, region: Any, all_regions: bool) -> None:
    """Check the account before a deploy with SageMaker HyperPod on.

    Per region: HyperPod publishes a health-monitoring agent image there,
    the account's '<instance type> for cluster usage' quotas cover every
    instance group, each group's instance type is one botocore's SageMaker
    model offers HyperPod (a warning otherwise; the check names the
    gco.aws/accelerator label and health-monitoring agent the group's nodes
    get), each training plan exists and fits its group, the configured zone
    exists, the EKS cluster (once deployed) is ACTIVE with access entries,
    and the cluster name is free or already this project's. AWS errors are
    warnings, never failures. Exits 1 when a region has a failure.

    \b
    Examples:
        gco stacks hyperpod preflight
        gco -o json stacks hyperpod preflight -r us-east-1
    """
    from .. import hyperpod_preflight

    formatter = get_output_formatter(config)
    regions = _target_regions(config, region, all_regions)
    reports, errors = _preflight_reports(
        formatter, _HYPERPOD_PREFLIGHT, regions, force_enabled=False
    )
    if config.output_format != "table":
        formatter.print(hyperpod_preflight.summarize(reports))
    else:
        for report in reports:
            print(hyperpod_preflight.render_report(report))
    if errors or any(not report.ok for report in reports):
        sys.exit(1)


# =============================================================================
# Valkey commands
# =============================================================================


@stacks.group("valkey")
@pass_config
def valkey_cmd(config: Any) -> None:
    """Manage Valkey Serverless cache configuration."""


@valkey_cmd.command("status")
@pass_config
def valkey_status(config: Any) -> None:
    """Show current Valkey Serverless configuration status."""
    from ..stacks import get_valkey_config

    formatter = get_output_formatter(config)

    try:
        valkey_config = get_valkey_config()
        formatter.print_info("Valkey config:")
        formatter.print(valkey_config)
    except Exception as e:
        raise GCOError(f"Failed to get Valkey config: {e}") from e


@valkey_cmd.command("enable")
@click.option("--max-storage", default=5, help="Max data storage in GB (default: 5)")
@click.option("--max-ecpu", default=5000, help="Max eCPU per second (default: 5000)")
@click.option("--snapshot-retention", default=1, help="Snapshot retention in days (default: 1)")
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation")
@pass_config
def valkey_enable(
    config: Any,
    max_storage: Any,
    max_ecpu: Any,
    snapshot_retention: Any,
    yes: Any,
) -> None:
    """Enable Valkey Serverless cache in the stack configuration.

    Valkey provides a serverless key-value cache for prompt caching,
    feature stores, session state, and low-latency data access.

    \b
    Examples:
        gco stacks valkey enable
        gco stacks valkey enable --max-storage 10 --max-ecpu 10000
    """
    from ..stacks import update_valkey_config

    formatter = get_output_formatter(config)

    if not yes:
        formatter.print_info("Valkey Serverless configuration:")
        formatter.print_info(f"  Max Data Storage: {max_storage} GB")
        formatter.print_info(f"  Max eCPU/second: {max_ecpu}")
        formatter.print_info(f"  Snapshot Retention: {snapshot_retention} days")
        confirm("\nEnable Valkey Serverless?", abort=True)

    try:
        valkey_settings = {
            "enabled": True,
            "max_data_storage_gb": max_storage,
            "max_ecpu_per_second": max_ecpu,
            "snapshot_retention_limit": snapshot_retention,
        }

        update_valkey_config(valkey_settings)
        formatter.print_success("Valkey Serverless enabled in cdk.json")
        formatter.print_info("Run 'gco stacks deploy-all -y' to apply changes")

    except Exception as e:
        raise GCOError(f"Failed to enable Valkey: {e}") from e


@valkey_cmd.command("disable")
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation")
@pass_config
def valkey_disable(config: Any, yes: Any) -> None:
    """Disable Valkey Serverless cache in the stack configuration.

    Note: This only updates the configuration. Run 'gco stacks deploy-all -y'
    to apply changes. Existing Valkey caches will be deleted.

    \b
    Examples:
        gco stacks valkey disable
    """
    from ..stacks import update_valkey_config

    formatter = get_output_formatter(config)

    if not yes:
        formatter.print_warning("This will disable Valkey Serverless.")
        formatter.print_warning("Existing Valkey caches will be deleted on next deploy.")
        confirm("Are you sure?", abort=True)

    try:
        update_valkey_config({"enabled": False})
        formatter.print_success("Valkey Serverless disabled in cdk.json")
        formatter.print_info("Run 'gco stacks deploy-all -y' to apply changes")

    except Exception as e:
        raise GCOError(f"Failed to disable Valkey: {e}") from e


# =============================================================================
# Aurora pgvector commands
# =============================================================================


@stacks.group("aurora")
@pass_config
def aurora_cmd(config: Any) -> None:
    """Manage Aurora PostgreSQL (pgvector) configuration."""


@aurora_cmd.command("status")
@pass_config
def aurora_status(config: Any) -> None:
    """Show current Aurora PostgreSQL (pgvector) configuration status."""
    from ..stacks import get_aurora_config

    formatter = get_output_formatter(config)

    try:
        aurora_config = get_aurora_config()
        formatter.print_info("Aurora pgvector config:")
        formatter.print(aurora_config)
    except Exception as e:
        raise GCOError(f"Failed to get Aurora config: {e}") from e


@aurora_cmd.command("enable")
@click.option("--min-acu", default=0, help="Minimum ACU (0 = scale to zero, default: 0)")
@click.option("--max-acu", default=16, help="Maximum ACU (default: 16)")
@click.option("--backup-retention", default=7, help="Backup retention in days (default: 7)")
@click.option(
    "--deletion-protection/--no-deletion-protection",
    default=False,
    help="Enable deletion protection",
)
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation")
@pass_config
def aurora_enable(
    config: Any,
    min_acu: Any,
    max_acu: Any,
    backup_retention: Any,
    deletion_protection: Any,
    yes: Any,
) -> None:
    """Enable Aurora PostgreSQL with pgvector in the stack configuration.

    Aurora Serverless v2 with pgvector provides vector similarity search
    for RAG applications, semantic search, and embedding storage.

    \b
    Examples:
        gco stacks aurora enable
        gco stacks aurora enable --min-acu 2 --max-acu 32 --deletion-protection
    """
    from ..stacks import update_aurora_config

    formatter = get_output_formatter(config)

    if min_acu < 0:
        raise GCOError("Minimum ACU must be >= 0")
    if max_acu < 1:
        raise GCOError("Maximum ACU must be >= 1")
    if max_acu < min_acu:
        raise GCOError("Maximum ACU must be >= minimum ACU")

    if not yes:
        formatter.print_info("Aurora pgvector configuration:")
        formatter.print_info(f"  Min ACU: {min_acu} {'(scale to zero)' if min_acu == 0 else ''}")
        formatter.print_info(f"  Max ACU: {max_acu}")
        formatter.print_info(f"  Backup Retention: {backup_retention} days")
        formatter.print_info(f"  Deletion Protection: {deletion_protection}")
        confirm("\nEnable Aurora pgvector?", abort=True)

    try:
        aurora_settings = {
            "enabled": True,
            "min_acu": min_acu,
            "max_acu": max_acu,
            "backup_retention_days": backup_retention,
            "deletion_protection": deletion_protection,
        }

        update_aurora_config(aurora_settings)
        formatter.print_success("Aurora pgvector enabled in cdk.json")
        formatter.print_info("Run 'gco stacks deploy-all -y' to apply changes")

    except Exception as e:
        raise GCOError(f"Failed to enable Aurora: {e}") from e


@aurora_cmd.command("disable")
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation")
@pass_config
def aurora_disable(config: Any, yes: Any) -> None:
    """Disable Aurora PostgreSQL (pgvector) in the stack configuration.

    Note: This only updates the configuration. Run 'gco stacks deploy-all -y'
    to apply changes. Existing Aurora clusters will be deleted unless
    deletion protection is enabled.

    \b
    Examples:
        gco stacks aurora disable
    """
    from ..stacks import update_aurora_config

    formatter = get_output_formatter(config)

    if not yes:
        formatter.print_warning("This will disable Aurora pgvector.")
        formatter.print_warning(
            "Existing Aurora clusters will be deleted on next deploy "
            "(unless deletion protection is enabled)."
        )
        confirm("Are you sure?", abort=True)

    try:
        update_aurora_config({"enabled": False})
        formatter.print_success("Aurora pgvector disabled in cdk.json")
        formatter.print_info("Run 'gco stacks deploy-all -y' to apply changes")

    except Exception as e:
        raise GCOError(f"Failed to disable Aurora: {e}") from e


def _project_name() -> str:
    """Read project_name from cdk.json context (default 'gco')."""
    import json

    from gco.cdk_json_paths import working_directory_cdk_json

    try:
        with open(working_directory_cdk_json(), encoding="utf-8") as f:
            document = json.load(f)
        if not isinstance(document, dict):
            return "gco"
        ctx = document.get("context")
        if not isinstance(ctx, dict):
            return "gco"
        return str(ctx.get("project_name") or "gco")
    except OSError, ValueError:
        return "gco"


def _target_regions(config: Any, region: Any, all_regions: bool) -> list[str]:
    """Resolve which regions a command acts on.

    ``--all-regions`` returns every configured regional deployment region;
    otherwise an explicit ``--region``, else the first regional region, else
    the configured default.
    """
    cdk_regions = _load_cdk_json()
    regional = (
        list(cdk_regions["regional"]) if (cdk_regions and cdk_regions.get("regional")) else []
    )

    if all_regions:
        return regional
    if region:
        return [str(region)]
    if regional:
        return [str(regional[0])]
    return [str(config.default_region or "us-east-1")]


@stacks.group("addons")
@pass_config
def addons_cmd(config: Any) -> None:
    """Inspect and re-converge cluster add-ons (Helm charts).

    Add-on installation is decoupled from the CloudFormation rollback path: a
    chart that fails to install never rolls back the cluster. Use these commands
    to see per-chart status and re-run the installer without a full redeploy.
    """


@addons_cmd.command("status")
@click.option("--region", "-r", help="AWS region (default: first deployment region)")
@click.option("--all-regions", "-A", is_flag=True, help="Show status across all deployment regions")
@pass_config
def addons_status(config: Any, region: Any, all_regions: bool) -> None:
    """Show per-chart add-on install status (from SSM).

    With -o json or -o yaml the output is one list of
    {region, name, status, message} rows across the Regions; a Region whose
    status cannot be read contributes a row with status "error" and no name.
    Exits 1 when a Region cannot be read or any row is not healthy.

    \b
    Examples:
        gco stacks addons status
        gco stacks addons status -r us-west-2
        gco stacks addons status --all-regions
        gco -o json stacks addons status --all-regions
    """
    formatter = get_output_formatter(config)
    project = _project_name()
    table = config.output_format == "table"
    rows: list[dict[str, Any]] = []
    healthy = True
    for target in _target_regions(config, region, all_regions):
        region_rows, region_healthy = _addons_status_one(formatter, project, target, table=table)
        rows.extend(region_rows)
        healthy = healthy and region_healthy
    if not table:
        formatter.print(rows)
    if not healthy:
        sys.exit(1)


def _addons_status_one(
    formatter: Any, project: str, region: str, *, table: bool = True
) -> tuple[list[dict[str, Any]], bool]:
    """Read one Region's add-on status records, printing them in table mode.

    Returns the Region's ``{region, name, status, message}`` rows and whether
    it is healthy: readable, with every row in a healthy state. The records
    come from :func:`cli.stacks.read_addon_status`, which ``gco status`` also
    reads them with.
    """
    from ..stacks import read_addon_status

    prefix = f"/{project}/addons/{region}/"

    try:
        records = read_addon_status(project, region)
    except Exception as e:
        message = f"Failed to read add-on status from SSM: {e}"
        formatter.print_error(f"[{region}] {message}")
        return [{"region": region, "name": None, "status": "error", "message": message}], False

    rows = [
        {"region": region, "name": record.name, "status": record.status, "message": record.message}
        for record in records
    ]
    healthy = all(record.healthy for record in records)
    if not table:
        return rows, healthy

    if not records:
        formatter.print_info(
            f"[{region}] No add-on status recorded under {prefix} yet. "
            "The installer writes status as charts are processed."
        )
        return rows, healthy

    formatter.print_info(f"Add-on status for {project} in {region}:")
    for record in records:
        line = f"  {record.name:<28} {record.status:<12} {record.message}"
        if record.healthy:
            formatter.print_success(line)
        else:
            formatter.print_error(line)
    return rows, healthy


@addons_cmd.command("install")
@click.option("--region", "-r", help="AWS region (default: first deployment region)")
@click.option(
    "--all-regions", "-A", is_flag=True, help="Re-converge add-ons in all deployment regions"
)
@pass_config
def addons_install(config: Any, region: Any, all_regions: bool) -> None:
    """Re-run the Helm add-on installer (idempotent; never rolls back the cluster).

    Replays the last execution input persisted by the deploy, so chart config
    and IAM role wiring stay in one place. Use this to re-converge after a
    transient failure instead of a full stack redeploy.

    \b
    Examples:
        gco stacks addons install
        gco stacks addons install -r us-west-2
        gco stacks addons install --all-regions
    """
    formatter = get_output_formatter(config)
    project = _project_name()
    failures = 0
    for target in _target_regions(config, region, all_regions):
        if not _addons_install_one(formatter, project, target):
            failures += 1
    if failures:
        sys.exit(1)


#: Construct id of the regional stack's Helm install state machine
#: (gco/stacks/regional/helm_installer.py); CDK appends a hash to form the logical id.
_HELM_INSTALL_STATE_MACHINE_ID = "HelmInstallStateMachine"


def _decode_addon_replay_input(stored_value: str) -> str:
    """Reverse the helm orchestrator's zlib+base64 replay-input encoding.

    The orchestrator stores the execution input encoded because SSM rejects
    raw ``{{PLACEHOLDER}}`` tokens (see lambda/helm-orchestrator/handler.py).
    A leading ``{`` means a raw legacy JSON value; pass it through unchanged.
    """
    import base64
    import zlib

    if stored_value.lstrip().startswith("{"):
        return stored_value
    compressed = base64.b64decode(stored_value.encode("ascii"), validate=True)
    return zlib.decompress(compressed).decode("utf-8")


#: ``_input`` value when the encoded replay input is stored in parts
#: (``_replay_input_writes`` in lambda/helm-orchestrator/handler.py).
_ADDON_CHUNKED_INPUT_HEADER = re.compile(
    r"chunked:v1:(?P<count>[1-9][0-9]*):(?P<sha256>[0-9a-f]{64})"
)


def _read_addon_replay_input(ssm: Any, input_param: str) -> str:
    """Read the replay input at ``input_param`` and return its execution-input JSON.

    ``input_param`` holds raw JSON (older releases), one zlib+base64 value, or,
    when that encoding is larger than one SSM value (8 KiB), the header
    ``chunked:v1:<n>:<sha256>``. The encoded value is then split across
    ``<input_param>.<sha256[:16]>.1`` to ``.<n>``, which are read in order and
    must join to the SHA-256 the header names. A malformed header, a missing
    part or a digest mismatch raises ``ValueError``.
    """
    import hashlib

    from botocore.exceptions import ClientError

    stored = ssm.get_parameter(Name=input_param)["Parameter"]["Value"]
    if not stored.startswith("chunked:"):
        return _decode_addon_replay_input(stored)
    header = _ADDON_CHUNKED_INPUT_HEADER.fullmatch(stored)
    if header is None:
        raise ValueError(f"malformed chunked-input header {stored[:120]!r}")
    count = int(header["count"])
    digest = header["sha256"]
    parts: list[str] = []
    for index in range(1, count + 1):
        part_param = f"{input_param}.{digest[:16]}.{index}"
        try:
            parts.append(ssm.get_parameter(Name=part_param)["Parameter"]["Value"])
        except ClientError as exc:
            reason = (
                "does not exist"
                if exc.response.get("Error", {}).get("Code") == "ParameterNotFound"
                else f"could not be read ({exc})"
            )
            raise ValueError(
                f"its header names {count} parts, and part {index}, {part_param}, {reason}"
            ) from exc
    encoded = "".join(parts)
    if hashlib.sha256(encoded.encode("utf-8")).hexdigest() != digest:
        raise ValueError(f"its {count}-part value does not match the SHA-256 in its header")
    return _decode_addon_replay_input(encoded)


def _helm_install_state_machine_arn(cloudformation: Any, stack_name: str) -> str | None:
    """ARN of the Helm install state machine the regional stack ``stack_name`` owns.

    The state machine has no explicit name, so CloudFormation generates one
    of the same shape for every deployment in the Region. It is found among
    the stack's own resources by its construct id instead; the physical id
    of a state machine is its ARN.
    """
    paginator = cloudformation.get_paginator("list_stack_resources")
    for page in paginator.paginate(StackName=stack_name):
        for resource in page.get("StackResourceSummaries", []):
            if resource.get("ResourceType") == "AWS::StepFunctions::StateMachine" and str(
                resource.get("LogicalResourceId", "")
            ).startswith(_HELM_INSTALL_STATE_MACHINE_ID):
                return str(resource.get("PhysicalResourceId") or "") or None
    return None


def _addons_install_one(formatter: Any, project: str, region: str) -> bool:
    """Start an add-on install for a single region. Returns True on success."""
    import boto3
    from botocore.exceptions import ClientError

    input_param = f"/{project}/addons/{region}/_input"
    fence_param = f"/{project}/addons/{region}/_teardown"

    try:
        ssm = boto3.client("ssm", region_name=region)
        try:
            ssm.get_parameter(Name=fence_param)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "ParameterNotFound":
                raise
        else:
            formatter.print_error(
                f"[{region}] Add-on teardown is active ({fence_param}); refusing to start."
            )
            return False
        execution_input = _read_addon_replay_input(ssm, input_param)
    except Exception as e:
        formatter.print_error(
            f"[{region}] Could not read {input_param}: {e}. "
            f"Deploy the regional stack at least once first (gco stacks deploy {project}-{region} -y)."
        )
        return False

    stack_name = f"{project}-{region}"
    try:
        cloudformation = boto3.client("cloudformation", region_name=region)
        arn = _helm_install_state_machine_arn(cloudformation, stack_name)
    except Exception as e:
        formatter.print_error(
            f"[{region}] Could not read the resources of stack {stack_name}: {e}. "
            f"Deploy the regional stack first (gco stacks deploy {stack_name} -y)."
        )
        return False
    if not arn:
        formatter.print_error(
            f"[{region}] Stack {stack_name} has no Helm install state machine. "
            f"Deploy the regional stack first (gco stacks deploy {stack_name} -y)."
        )
        return False

    try:
        sfn = boto3.client("stepfunctions", region_name=region)
        resp = sfn.start_execution(stateMachineArn=arn, input=execution_input)
    except Exception as e:
        formatter.print_error(f"[{region}] Failed to start add-on install: {e}")
        return False

    formatter.print_success(f"[{region}] Started add-on install (idempotent re-converge).")
    formatter.print_info(f"  execution: {resp['executionArn']}")
    formatter.print_info(f"  track status with: gco stacks addons status -r {region}")
    return True
