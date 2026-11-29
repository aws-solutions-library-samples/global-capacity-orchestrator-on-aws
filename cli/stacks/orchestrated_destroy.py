"""``gco stacks destroy-all``: every stack in reverse dependency order, with the sweeps around it.

CloudFormation must confirm each phase's stacks gone before the next phase
starts, and the ``cleanup_*`` mixins remove what CloudFormation leaves behind.
``keep_control_plane`` deletes only the regional tier, as ``gco upgrade`` does.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Collection, Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from threading import Event, Lock, Thread
from typing import Any

from botocore.exceptions import ClientError

from gco.stacks.constants import CONTROL_PLANE_ONLY_CONTEXT_KEY

from .base import (
    ChangeSetPreparedCallback,
    CleanupOutcomeCallback,
    EcrRepositoryCreatedCallback,
    PreparedChangeSetAuthority,
    StackAuthorizationCallback,
    _StackOperationSafetyKwargs,
    logger,
)
from .cdk_cli import _sigterm_raises_terminated
from .cleanup_backup import BackupCleanupMixin
from .cleanup_iam import IamCleanupMixin
from .cleanup_logs import LogGroupCleanupMixin
from .cleanup_network import NetworkCleanupMixin
from .cleanup_parameters import ParameterCleanupMixin
from .cleanup_volumes import VolumeCleanupMixin
from .destroy import DestroyMixin
from .ordering import _get_stack_destroy_phases

# <pyflowchart-code-diagram> BEGIN - auto-inserted, do not edit
# Flowchart(s) generated from this file:
#   * ``OrchestratedDestroyMixin.destroy_orchestrated`` -> ``diagrams/code_diagrams/cli/stacks/orchestrated_destroy.OrchestratedDestroyMixin_destroy_orchestrated.html``
#     (PNG: ``diagrams/code_diagrams/cli/stacks/orchestrated_destroy.OrchestratedDestroyMixin_destroy_orchestrated.png``)
# After changing one of these functions, run ``python diagrams/generate.py --code-only``.
# <pyflowchart-code-diagram> END


class OrchestratedDestroyMixin(
    DestroyMixin,
    BackupCleanupMixin,
    IamCleanupMixin,
    LogGroupCleanupMixin,
    NetworkCleanupMixin,
    ParameterCleanupMixin,
    VolumeCleanupMixin,
):
    """Destroy every stack in reverse dependency order."""

    def _resolve_strict_teardown_resources(
        self,
        *,
        stacks: Collection[str],
        regional_stacks: Collection[str],
        expected_stack_ids: Mapping[str, str | None],
        authorize_stack: StackAuthorizationCallback,
    ) -> dict[str, dict[str, str]]:
        """Authorize every live stack, then resolve helper IDs from exact stack ARNs."""
        import boto3

        live_targets: dict[str, tuple[str, Any, dict[str, Any]]] = {}
        for stack_name in stacks:
            expected_stack_id = expected_stack_ids[stack_name]
            target = self._describe_stack_target(
                stack_name,
                expected_stack_id=expected_stack_id,
                require_expected_identity=True,
            )
            if target is None:
                continue
            region, _cloudformation, stack = target
            stack_id = str(stack["StackId"])
            authorize_stack(stack_name, region, stack_id)
            live_targets[stack_name] = target

        project_name = self.config.project_name
        base_regional_stacks: list[str] = []
        for stack_name in regional_stacks:
            deploy_region = self._get_deploy_region(stack_name)
            if deploy_region and stack_name == f"{project_name}-{deploy_region}":
                base_regional_stacks.append(stack_name)

        resolved: dict[str, dict[str, str]] = {}
        for stack_name in base_regional_stacks:
            target = live_targets.get(stack_name)
            if target is None:
                continue
            region, cloudformation, stack = target
            stack_id = str(stack["StackId"])
            summaries: list[dict[str, Any]] = []
            paginator = cloudformation.get_paginator("list_stack_resources")
            for page in paginator.paginate(StackName=stack_id):
                summaries.extend(page.get("StackResourceSummaries", []))

            vpc_ids = {
                str(item["PhysicalResourceId"])
                for item in summaries
                if item.get("ResourceType") == "AWS::EC2::VPC" and item.get("PhysicalResourceId")
            }
            cluster_names = {
                str(item["PhysicalResourceId"])
                for item in summaries
                if item.get("ResourceType") == "AWS::EKS::Cluster"
                and item.get("PhysicalResourceId")
            }
            if len(vpc_ids) > 1 or len(cluster_names) > 1:
                raise RuntimeError(f"Exact stack {stack_id} returned ambiguous VPC/EKS resources")

            details = {
                "stack_name": stack_name,
                "stack_id": stack_id,
                "region": region,
            }
            vpc_id = next(iter(vpc_ids), "")
            cluster_name = next(iter(cluster_names), "")
            if vpc_id:
                details["vpc_id"] = vpc_id
            if cluster_name:
                details["cluster_name"] = cluster_name
                cluster: dict[str, Any] | None
                try:
                    cluster = boto3.client("eks", region_name=region).describe_cluster(
                        name=cluster_name
                    )["cluster"]
                except ClientError as exc:
                    if exc.response.get("Error", {}).get("Code") == "ResourceNotFoundException":
                        cluster = None
                    else:
                        raise
                if cluster is not None:
                    if str(cluster.get("name") or "") != cluster_name:
                        raise RuntimeError(
                            f"EKS returned a changed identity for {region}:{cluster_name}"
                        )
                    networking = cluster.get("resourcesVpcConfig") or {}
                    cluster_vpc_id = str(networking.get("vpcId") or "")
                    security_group_id = str(networking.get("clusterSecurityGroupId") or "")
                    if vpc_id and cluster_vpc_id != vpc_id:
                        raise RuntimeError(
                            f"EKS cluster {cluster_name} no longer belongs to exact VPC {vpc_id}"
                        )
                    if not security_group_id:
                        raise RuntimeError(
                            f"EKS cluster {cluster_name} omitted its security-group identity"
                        )
                    details["cluster_security_group_id"] = security_group_id
                elif vpc_id:
                    # On teardown resume the cluster may already be gone while
                    # its managed SG remains. Resolve the SG ID inside the exact
                    # stack VPC using the exact cluster physical ID.
                    ec2 = boto3.client("ec2", region_name=region)
                    groups = ec2.describe_security_groups(
                        Filters=[
                            {"Name": "vpc-id", "Values": [vpc_id]},
                            {
                                "Name": "tag:aws:eks:cluster-name",
                                "Values": [cluster_name],
                            },
                        ]
                    ).get("SecurityGroups", [])
                    group_ids = {str(group["GroupId"]) for group in groups if group.get("GroupId")}
                    if len(group_ids) > 1:
                        raise RuntimeError(
                            f"Exact VPC {vpc_id} has ambiguous EKS security groups for "
                            f"{cluster_name}"
                        )
                    if group_ids:
                        details["cluster_security_group_id"] = next(iter(group_ids))
            resolved[stack_name] = details
        return resolved

    def _destroy_phase_remaining_stacks(
        self,
        phase_name: str,
        stacks: Collection[str],
        expected_stack_ids: Mapping[str, str | None] | None = None,
    ) -> list[str]:
        """Return stacks still present after a dependency phase.

        A lookup error is treated as present: advancing when absence cannot be
        proven is less safe than stopping for an operator retry.
        """
        remaining: list[str] = []
        for stack_name in stacks:
            try:
                present = self._stack_exists_in_cloudformation(
                    stack_name,
                    expected_stack_id=(expected_stack_ids or {}).get(stack_name),
                    require_expected_identity=expected_stack_ids is not None,
                )
            except Exception:
                logger.exception(
                    "Could not verify %s absence after %s",
                    stack_name,
                    phase_name,
                )
                present = True
            if present:
                remaining.append(stack_name)
        if remaining:
            print(
                f"  {phase_name} barrier blocked: stack absence was not confirmed for "
                + ", ".join(remaining)
            )
        return remaining

    def detach_monitoring_from_regions(self) -> bool:
        """Update ``<project>-monitoring`` in place so it references no regional stack.

        The monitoring stack holds cross-region references into every regional
        stack (FSx file-system IDs, Aurora cluster identifiers, …), and
        CloudFormation refuses to delete a producing stack while a consumer
        still reads its exports. Synthesizing the app with the
        ``gco:control-plane-only`` context — the run-scoped equivalent of an
        empty ``deployment_regions.regional`` — and deploying only the
        monitoring stack drops those references first, which is what lets the
        regional stacks be destroyed while the monitoring stack (and the
        cost-report data it owns) stays. A monitoring stack that is not
        deployed has nothing to detach and is left alone. ``cdk.json`` is never
        edited; the caller's run-scoped context is restored afterwards.

        Raises:
            AssetPermissionError: when a deployable source is owner-only; the
                detach is a deploy, and it runs before any stack is deleted.
        """
        monitoring_stack = f"{self.config.project_name}-monitoring"
        if not self._stack_exists_in_cloudformation(monitoring_stack):
            return True
        saved_context = dict(self._extra_cdk_context)
        self.set_extra_cdk_context({**saved_context, CONTROL_PLANE_ONLY_CONTEXT_KEY: "true"})
        try:
            print(
                f"  Updating {monitoring_stack} so it no longer references the regional stacks..."
            )
            return self.deploy(
                stack_name=monitoring_stack,
                require_approval=False,
                exclusively=True,
            )
        finally:
            self.set_extra_cdk_context(saved_context)

    def destroy_orchestrated(  # noqa: C901 - predates the complexity limit
        self,
        force: bool = False,
        on_stack_start: Callable[[str], None] | None = None,
        on_stack_complete: Callable[[str, bool], None] | None = None,
        parallel: bool = False,
        max_workers: int = 4,
        expected_stack_ids: Mapping[str, str | None] | None = None,
        prepared_change_sets: PreparedChangeSetAuthority | None = None,
        authorize_stack: StackAuthorizationCallback | None = None,
        allow_bootstrap: bool = True,
        bootstrap_stacks: Mapping[str, Mapping[str, str]] | None = None,
        on_cleanup_complete: CleanupOutcomeCallback | None = None,
        strict_deployment_token: str | None = None,
        on_change_set_prepared: ChangeSetPreparedCallback | None = None,
        on_ecr_repository_created: EcrRepositoryCreatedCallback | None = None,
        retain_volumes: bool = False,
        keep_control_plane: bool = False,
    ) -> tuple[bool, list[str], list[str]]:
        """Destroy stacks in dependency order with optional exact-ARN authority.

        ``retain_volumes`` reports the destroyed clusters' orphaned CSI volumes
        instead of deleting them; see ``_cleanup_cluster_volumes``.

        ``keep_control_plane`` tears down only the workload tier — the regional
        API bridges and the base regional stacks — and leaves
        ``<project>-global``, ``<project>-api-gateway``,
        ``<project>-monitoring`` and, when deployed, ``<project>-analytics``
        standing. It first updates the monitoring
        stack in place so it no longer references the regional stacks (see
        :meth:`detach_monitoring_from_regions`), then skips every sweep that
        only makes sense when the whole deployment is going away: the
        image-registry preflight, the backup-vault purge, bastion IAM
        retirement, and the traffic-dial parameter purge. This is how a
        deployment is scaled to zero workload Regions and the teardown half
        of ``gco upgrade``.
        """
        app_stacks = self.list_stacks()
        strict_identity = expected_stack_ids is not None
        if strict_identity:
            assert expected_stack_ids is not None
            missing = sorted(set(app_stacks) - set(expected_stack_ids))
            if missing:
                raise RuntimeError(
                    f"Strict teardown target map is incomplete before cleanup; missing={missing}"
                )
            if authorize_stack is None:
                raise RuntimeError("Strict teardown requires an exact stack authorizer")
            invalid = sorted(
                name
                for name, stack_id in expected_stack_ids.items()
                if stack_id is not None and not str(stack_id).startswith("arn:")
            )
            if invalid:
                raise RuntimeError(
                    f"Strict teardown has invalid stack identities for: {', '.join(invalid)}"
                )

        strict_prepared_deployment = (
            strict_deployment_token is not None or on_change_set_prepared is not None
        )
        if strict_prepared_deployment:
            if not strict_deployment_token or on_change_set_prepared is None:
                raise RuntimeError(
                    "Strict teardown dependency deployment requires both a run token "
                    "and a prepared-change-set callback"
                )
            if prepared_change_sets is None:
                raise RuntimeError("Strict teardown lacks prepared change-set history")
            expected_history_keys = set(expected_stack_ids or {})
            if set(prepared_change_sets) != expected_history_keys:
                raise RuntimeError(
                    "Strict teardown change-set history does not match target identities"
                )

        stacks = list(app_stacks)
        if expected_stack_ids is not None:
            for stack_name in expected_stack_ids:
                if stack_name not in stacks:
                    stacks.append(stack_name)
        project_name = self.config.project_name
        (
            post_regional_stacks,
            regional_api_stacks,
            regional_stacks,
            pre_regional_stacks,
        ) = _get_stack_destroy_phases(stacks, project_name=project_name)

        removed_function_log_groups: dict[str, dict[str, Any]] = {}
        if keep_control_plane:
            # The monitoring stack stays, so its cross-region references to the
            # regional stacks must be dropped before those can be deleted.
            # Dropping the last one also removes the stack's cross-region
            # export reader: CloudFormation deletes the reader's Lambda
            # function, but not the log group Lambda created for it. The
            # stack's functions are listed before the update, so the log-group
            # sweep at the end of the teardown can delete the groups of the
            # functions the update removed. Strict teardowns list nothing, as
            # for the other log-group sweeps.
            monitoring_stack = f"{project_name}-monitoring"
            monitoring_functions = (
                None if strict_identity else self._collect_stack_functions(monitoring_stack)
            )
            if not self.detach_monitoring_from_regions():
                return False, [], [monitoring_stack]
            if monitoring_functions is not None:
                removed_function_log_groups = self._removed_function_log_groups(
                    monitoring_stack, monitoring_functions
                )
            workload_tier = set(regional_api_stacks) | set(regional_stacks)
            post_regional_stacks = []
            pre_regional_stacks = []
            stacks = [stack for stack in stacks if stack in workload_tier]

        strict_resources: dict[str, dict[str, str]] = {}
        if strict_identity:
            assert expected_stack_ids is not None
            assert authorize_stack is not None
            strict_resources = self._resolve_strict_teardown_resources(
                stacks=stacks,
                regional_stacks=regional_stacks,
                expected_stack_ids=expected_stack_ids,
                authorize_stack=authorize_stack,
            )

        destroy_safety: _StackOperationSafetyKwargs = {
            "expected_stack_ids": expected_stack_ids,
            "prepared_change_sets": prepared_change_sets,
            "authorize_stack": authorize_stack,
            "allow_bootstrap": allow_bootstrap,
            "bootstrap_stacks": bootstrap_stacks,
            "strict_deployment_token": strict_deployment_token,
            "on_change_set_prepared": on_change_set_prepared,
            "on_ecr_repository_created": on_ecr_repository_created,
        }

        def record_cleanup(name: str, details: dict[str, Any]) -> None:
            if on_cleanup_complete is not None:
                on_cleanup_complete(name, details)

        bastion_targets = {
            name: details for name, details in strict_resources.items() if details.get("vpc_id")
        }
        bastions = self.cleanup_orphaned_bastions(
            stacks,
            parallel=parallel,
            resource_targets=bastion_targets if strict_identity else None,
        )
        record_cleanup("bastions", {"terminated_instances": bastions})

        # A full teardown also retires the bastions' shared IAM role and
        # instance profile. Every ``--via-ssm auto`` bastion of the project
        # uses the pair and closing a tunnel leaves it in place, so nothing
        # else removes it; strict (live-validation) teardowns retire it too,
        # and the harness's final inventory proves it gone. Only non-strict
        # teardowns sweep the implicit log groups below: the harness owns
        # fenced log-group deletion.
        if not keep_control_plane:
            record_cleanup("bastion-iam", self._cleanup_bastion_iam())

        # A regional stack's role that something outside the stack put into an
        # instance profile makes IAM refuse the role delete, leaving the stack
        # DELETE_FAILED. Detach those memberships first. Runs for upgrades
        # (keep_control_plane) too, since they delete every regional stack.
        if not strict_identity:
            record_cleanup(
                "role-instance-profiles",
                self._detach_stack_roles_from_instance_profiles(list(regional_stacks)),
            )

        global_stack_name = f"{project_name}-global"

        def sweep_backup_vault(when: str) -> dict[str, Any]:
            """Stop the global vault's backup jobs and delete its recovery points.

            Strict teardowns fail closed on any error, before ``when``.
            """
            outcome = self._cleanup_backup_vault(
                expected_stack_id=(expected_stack_ids or {}).get(global_stack_name),
                authorize_stack=authorize_stack,
                require_expected_identity=strict_identity,
            )
            record_cleanup("backup-vault", outcome)
            if strict_identity and outcome.get("errors"):
                raise RuntimeError(
                    f"Strict backup-vault cleanup failed {when}: "
                    + json.dumps(outcome["errors"], sort_keys=True)
                )
            return outcome

        # The backup vault belongs to the global stack. When that stack stays,
        # so do its recovery points: they are the EFS backups an operator may
        # restore from once the regional stacks are recreated.
        if not keep_control_plane:
            sweep_backup_vault("before stack deletion")

        successful: list[str] = []
        failed: list[str] = []

        # Capture implicit log-group names and each stack's ID while the
        # source stacks still exist. Once their stacks are gone, ``finish``
        # below (``sweep_after_exception`` when an exception ends the
        # teardown) deletes the exact derived names, and any explicit log group
        # that Lambda recreated after CloudFormation deleted it. Strict
        # teardowns collect nothing — the live-validation harness owns fenced
        # log-group deletion.
        implicit_log_groups: dict[str, dict[str, Any]] = {}
        stack_identities: dict[str, dict[str, str]] = {}
        if not strict_identity:
            implicit_log_groups = self._collect_implicit_log_groups(stacks)
            stack_identities = self._collect_stack_identities(stacks)

        def sweep_log_groups(deleted_stacks: Collection[str]) -> None:
            """Delete the log groups collected for ``deleted_stacks``.

            The groups of the monitoring functions a keep-control-plane update
            removed are deleted whichever stacks went: those functions are
            already gone.
            """
            if implicit_log_groups:
                record_cleanup(
                    "implicit-log-groups",
                    self._cleanup_implicit_log_groups(implicit_log_groups, deleted_stacks),
                )
            if stack_identities:
                record_cleanup(
                    "regenerated-log-groups",
                    self._cleanup_regenerated_log_groups(stack_identities, deleted_stacks),
                )
            if removed_function_log_groups:
                record_cleanup(
                    "removed-function-log-groups",
                    self._cleanup_implicit_log_groups(
                        removed_function_log_groups, removed_function_log_groups
                    ),
                )

        finishing = False

        def finish(overall: bool) -> tuple[bool, list[str], list[str]]:
            """Funnel every exit through the teardown sweeps.

            Called at each return point so a partially failed teardown
            still cleans up the stacks that DID delete (implicit log
            groups), while the success-only sweeps (runtime traffic-dial
            parameters) run exactly when everything is gone. New exit
            paths must return through here as well; an exception runs
            the log-group part through ``sweep_after_exception`` instead.
            """
            nonlocal finishing
            finishing = True
            sweep_log_groups(successful)
            if overall and not keep_control_plane:
                # Only after a complete teardown: while any stack survives,
                # the accelerator may still be live and a manual override on
                # it is standing operator intent the purge must not erase.
                # Strict teardowns run this too — the runtime dial parameters
                # are untagged, so the harness's tagging-index audit cannot
                # see them and no one else owns their removal.
                record_cleanup(
                    "traffic-dial-parameters",
                    self._cleanup_traffic_dial_parameters(),
                )
            return overall, successful, failed

        def sweep_after_exception() -> None:
            """Sweep the log groups of the collected stacks CloudFormation no longer has.

            Their names and IDs were collected from live stacks only, so a
            later run cannot find them. An exception can cut a parallel phase
            short before it reports what it deleted, so absence is read from
            CloudFormation, not from ``successful``; a stack whose absence is
            not confirmed keeps its log groups.
            """
            deleted: list[str] = []
            for stack_name in sorted(set(implicit_log_groups) | set(stack_identities)):
                try:
                    if not self._stack_exists_in_cloudformation(stack_name):
                        deleted.append(stack_name)
                except Exception as exc:
                    logger.warning("Could not confirm %s is deleted: %s", stack_name, exc)
            sweep_log_groups(deleted)

        try:
            for stack_name in post_regional_stacks:
                if on_stack_start:
                    on_stack_start(stack_name)
                success = self.destroy(
                    stack_name=stack_name,
                    force=force,
                    expected_stack_id=(expected_stack_ids or {}).get(stack_name),
                    **destroy_safety,
                )
                (successful if success else failed).append(stack_name)
                if on_stack_complete:
                    on_stack_complete(stack_name, success)

            phase_remaining = self._destroy_phase_remaining_stacks(
                "post-regional",
                post_regional_stacks,
                expected_stack_ids,
            )
            for stack_name in phase_remaining:
                if stack_name not in failed:
                    failed.append(stack_name)
            if any(stack in failed for stack in post_regional_stacks) or phase_remaining:
                return finish(False)

            if regional_api_stacks:
                if parallel and len(regional_api_stacks) > 1:
                    successful_api, failed_api = self._destroy_stacks_parallel(
                        stacks=regional_api_stacks,
                        force=force,
                        on_stack_start=on_stack_start,
                        on_stack_complete=on_stack_complete,
                        max_workers=max_workers,
                        expected_stack_ids=expected_stack_ids,
                        authorize_stack=authorize_stack,
                        allow_bootstrap=allow_bootstrap,
                        bootstrap_stacks=bootstrap_stacks,
                        prepared_change_sets=prepared_change_sets,
                        strict_deployment_token=strict_deployment_token,
                        on_change_set_prepared=on_change_set_prepared,
                        on_ecr_repository_created=on_ecr_repository_created,
                    )
                    successful.extend(successful_api)
                    failed.extend(failed_api)
                else:
                    for stack_name in regional_api_stacks:
                        if on_stack_start:
                            on_stack_start(stack_name)
                        success = self.destroy(
                            stack_name=stack_name,
                            force=force,
                            expected_stack_id=(expected_stack_ids or {}).get(stack_name),
                            **destroy_safety,
                        )
                        (successful if success else failed).append(stack_name)
                        if on_stack_complete:
                            on_stack_complete(stack_name, success)
                phase_remaining = self._destroy_phase_remaining_stacks(
                    "regional API bridge",
                    regional_api_stacks,
                    expected_stack_ids,
                )
                for stack_name in phase_remaining:
                    if stack_name not in failed:
                        failed.append(stack_name)
                if any(stack in failed for stack in regional_api_stacks) or phase_remaining:
                    return finish(False)

            watchdog_stops: dict[str, Event] = {}
            watchdog_threads: dict[str, Thread] = {}
            watchdog_targets = (
                [
                    name
                    for name in regional_stacks
                    if strict_resources.get(name, {}).get("cluster_security_group_id")
                ]
                if strict_identity
                else list(regional_stacks)
            )
            try:
                for stack_name in watchdog_targets:
                    details = strict_resources.get(stack_name, {})
                    stop_event = Event()
                    watchdog_stops[stack_name] = stop_event
                    watchdog_threads[stack_name] = self._start_eks_sg_watchdog(
                        stack_name,
                        stop_event,
                        region=details.get("region"),
                        security_group_id=details.get("cluster_security_group_id"),
                        vpc_id=details.get("vpc_id"),
                    )

                if regional_stacks:
                    if parallel and len(regional_stacks) > 1:
                        successful_regional, failed_regional = self._destroy_stacks_parallel(
                            stacks=regional_stacks,
                            force=force,
                            on_stack_start=on_stack_start,
                            on_stack_complete=on_stack_complete,
                            max_workers=max_workers,
                            expected_stack_ids=expected_stack_ids,
                            authorize_stack=authorize_stack,
                            allow_bootstrap=allow_bootstrap,
                            bootstrap_stacks=bootstrap_stacks,
                            prepared_change_sets=prepared_change_sets,
                            strict_deployment_token=strict_deployment_token,
                            on_change_set_prepared=on_change_set_prepared,
                            on_ecr_repository_created=on_ecr_repository_created,
                        )
                        successful.extend(successful_regional)
                        failed.extend(failed_regional)
                    else:
                        for stack_name in regional_stacks:
                            if on_stack_start:
                                on_stack_start(stack_name)
                            success = self.destroy(
                                stack_name=stack_name,
                                force=force,
                                expected_stack_id=(expected_stack_ids or {}).get(stack_name),
                                **destroy_safety,
                            )
                            (successful if success else failed).append(stack_name)
                            if on_stack_complete:
                                on_stack_complete(stack_name, success)
            finally:
                for stop_event in watchdog_stops.values():
                    stop_event.set()
                for stack_name, thread in watchdog_threads.items():
                    try:
                        thread.join(timeout=5)
                    except Exception as exc:
                        logger.exception("Could not join teardown watchdog for %s", stack_name)
                        record_cleanup(
                            "eks-security-group",
                            {"stack": stack_name, "errors": [f"{type(exc).__name__}: {exc}"]},
                        )
                        if strict_identity and stack_name not in failed:
                            failed.append(stack_name)
                        continue
                    details = strict_resources.get(stack_name, {})
                    if strict_identity and thread.is_alive():
                        outcome = {
                            "stack": stack_name,
                            "errors": ["watchdog thread did not stop"],
                        }
                    else:
                        outcome = self._cleanup_eks_security_groups(
                            stack_name,
                            region=details.get("region"),
                            security_group_id=details.get("cluster_security_group_id"),
                            vpc_id=details.get("vpc_id"),
                        )
                    record_cleanup("eks-security-group", outcome)
                    if (
                        strict_identity
                        and (outcome.get("errors") or outcome.get("blocked_by_enis"))
                        and stack_name not in failed
                    ):
                        failed.append(stack_name)

            phase_remaining = self._destroy_phase_remaining_stacks(
                "regional",
                regional_stacks,
                expected_stack_ids,
            )
            for stack_name in phase_remaining:
                if stack_name not in failed:
                    failed.append(stack_name)
            if any(stack in failed for stack in regional_stacks) or phase_remaining:
                return finish(False)

            # Every regional stack is verifiably absent here, so each EKS cluster and
            # its CSI driver are gone and the volumes it provisioned can never
            # reattach, and nothing can write a cluster's add-on bookkeeping in SSM
            # again. Running after the barrier (rather than inside the per-stack
            # loop above) means parallel and sequential teardowns publish the same
            # outcomes in the same order, with no concurrent access to the report.
            # Cleanup results deliberately do not feed ``failed``: these stacks are
            # already deleted, and relabeling one as failed would send the CLI's
            # retry loop back to CDK for a stack that no longer exists.
            for stack_name in regional_stacks:
                stack_region = strict_resources.get(stack_name, {}).get("region")
                record_cleanup(
                    "dynamic-pvs",
                    self._cleanup_cluster_volumes(
                        stack_name,
                        region=stack_region,
                        retain=retain_volumes,
                    ),
                )
                record_cleanup(
                    "addon-parameters",
                    self._cleanup_addon_parameters(stack_name, region=stack_region),
                )

            for stack_name in pre_regional_stacks:
                if on_stack_start:
                    on_stack_start(stack_name)
                is_global_stack = stack_name == global_stack_name
                if is_global_stack:
                    # The vault was emptied when the teardown started, but the
                    # backup plan's schedules (daily 03:00 UTC, Sundays 04:00 UTC)
                    # may have written a recovery point since, and CloudFormation
                    # cannot delete a vault that holds one.
                    sweep_backup_vault(f"before deleting {stack_name}")
                success = self.destroy(
                    stack_name=stack_name,
                    force=force,
                    expected_stack_id=(expected_stack_ids or {}).get(stack_name),
                    **destroy_safety,
                )
                if (
                    not success
                    and is_global_stack
                    and sweep_backup_vault(f"before retrying {stack_name}").get("resource_status")
                    == "DELETE_FAILED"
                ):
                    # A job that finished between the sweep and the delete still
                    # writes a recovery point; the vault is empty again now.
                    print(
                        f"  {stack_name}: its backup vault was not empty; retrying the delete once."
                    )
                    success = self.destroy(
                        stack_name=stack_name,
                        force=force,
                        expected_stack_id=(expected_stack_ids or {}).get(stack_name),
                        **destroy_safety,
                    )
                (successful if success else failed).append(stack_name)
                if on_stack_complete:
                    on_stack_complete(stack_name, success)

                phase_remaining = self._destroy_phase_remaining_stacks(
                    "pre-regional global",
                    [stack_name],
                    expected_stack_ids,
                )
                for remaining_stack in phase_remaining:
                    if remaining_stack not in failed:
                        failed.append(remaining_stack)
                if not success or phase_remaining:
                    return finish(False)

            return finish(len(failed) == 0)
        except BaseException:
            if not finishing:
                try:
                    sweep_after_exception()
                except Exception:
                    # Never mask the exception that ended the teardown.
                    logger.exception("Log-group sweep after a failed teardown failed")
            raise

    def _destroy_stacks_parallel(
        self,
        stacks: list[str],
        force: bool,
        on_stack_start: Callable[[str], None] | None,
        on_stack_complete: Callable[[str, bool], None] | None,
        max_workers: int,
        expected_stack_ids: Mapping[str, str | None] | None,
        authorize_stack: StackAuthorizationCallback | None,
        allow_bootstrap: bool,
        bootstrap_stacks: Mapping[str, Mapping[str, str]] | None,
        prepared_change_sets: PreparedChangeSetAuthority | None,
        strict_deployment_token: str | None = None,
        on_change_set_prepared: ChangeSetPreparedCallback | None = None,
        on_ecr_repository_created: EcrRepositoryCreatedCallback | None = None,
    ) -> tuple[list[str], list[str]]:
        """Destroy multiple stacks in parallel using separate CDK output directories."""
        import tempfile

        successful: list[str] = []
        failed: list[str] = []
        lock = Lock()

        def destroy_single(stack_name: str) -> tuple[str, bool]:
            # Use a unique output directory in /tmp for each parallel destruction
            output_dir = tempfile.mkdtemp(prefix=f"cdk-{stack_name}-")
            try:
                if on_stack_start:
                    with lock:
                        on_stack_start(stack_name)

                success = self.destroy(
                    stack_name=stack_name,
                    force=force,
                    output_dir=output_dir,
                    expected_stack_id=(expected_stack_ids or {}).get(stack_name),
                    expected_stack_ids=expected_stack_ids,
                    authorize_stack=authorize_stack,
                    allow_bootstrap=allow_bootstrap,
                    bootstrap_stacks=bootstrap_stacks,
                    prepared_change_sets=prepared_change_sets,
                    strict_deployment_token=strict_deployment_token,
                    on_change_set_prepared=on_change_set_prepared,
                    on_ecr_repository_created=on_ecr_repository_created,
                )
                return stack_name, success
            finally:
                try:
                    import shutil

                    if os.path.exists(output_dir):
                        shutil.rmtree(output_dir)
                except Exception as e:
                    logger.debug("Cleanup of %s failed: %s", output_dir, e)

        # Workers cannot install a signal handler; the main thread holds one for
        # the batch so SIGTERM reaches the cancellation below.
        with _sigterm_raises_terminated():
            self._cdk_cancel_event.clear()
            futures: dict[Any, str] = {}
            executor = ThreadPoolExecutor(max_workers=max_workers)
            try:
                futures = {executor.submit(destroy_single, stack): stack for stack in stacks}

                for future in as_completed(futures):
                    stack_name, success = future.result()

                    with lock:
                        if success:
                            successful.append(stack_name)
                        else:
                            failed.append(stack_name)

                        if on_stack_complete:
                            on_stack_complete(stack_name, success)
            except BaseException:
                self.cancel_active_cdk_processes()
                for future in futures:
                    future.cancel()
                executor.shutdown(wait=True, cancel_futures=True)
                raise
            else:
                executor.shutdown(wait=True)
            finally:
                self._cdk_cancel_event.clear()

        return successful, failed
