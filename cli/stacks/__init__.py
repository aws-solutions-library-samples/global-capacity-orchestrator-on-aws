"""
Stack management for GCO CLI.

Provides commands for deploying, updating, and managing CDK stacks.
It orchestrates the full deployment lifecycle, including container runtime
detection, CDK bootstrapping, Lambda source synchronization, and parallel
regional deploys.

This module handles:
    - Container runtime detection (Docker, Finch, Podman) with automatic fallback
    - CDK bootstrap across all target regions (idempotent)
    - Lambda source synchronization (copies handler code + dependencies before synth)
    - CDK stack deployment with proper dependency ordering:
        1. Global stack (partition-wide state, plus Global Accelerator in `aws`)
        2. Optional analytics stack (SageMaker Studio, Cognito); the API
           Gateway stack imports its Studio wiring
        3. API Gateway stack (auth secret, Lambda proxy)
        4. Regional stacks in parallel (EKS, VPC, ALB per region)
        5. Monitoring stack (CloudWatch dashboards, alarms)
    - Parallel deployment of regional stacks via ThreadPoolExecutor
    - Stack destruction in reverse dependency order
    - FSx for Lustre enable/disable toggle
    - kubectl access configuration (EKS access entries + kubeconfig)

Key Design Decisions:
    - Regional stacks deploy in parallel for speed; global/API/monitoring are sequential
    - Lambda build directories are synced before every deploy to avoid stale code
    - Container runtime is auto-detected; CDK_DOCKER env var overrides
    - All destructive operations require -y/--yes confirmation
    - Stack status is read from CloudFormation, not cached locally

Environment Variables:
    CDK_DOCKER: Override container runtime (default: auto-detect Docker/Finch/Podman)
    AWS_REGION: Default region for single-region operations
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Collection, Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from threading import Event, Lock, Thread
from typing import TYPE_CHECKING, Any

from botocore.exceptions import ClientError

from gco.stacks.constants import CONTROL_PLANE_ONLY_CONTEXT_KEY

from .addons import (
    ADDON_FAILED_STATUS,
    ADDON_HEALTHY_STATUSES,
    ADDON_TEARDOWN_STATUS,
    AddonRecord,
    read_addon_status,
)
from .asset_builds import (
    _CDK_ASSET_CONSUMER_MAX_ATTEMPTS,
    _LAMBDA_SOURCE_COPY_IGNORE_PATTERNS,
    _LAMBDA_ZIP_UNZIPPED_LIMIT_BYTES,
    DEV_CONTAINER_ENV_VAR,
    DEV_CONTAINER_NPM_PREFIX,
    _asset_build_timeout_seconds,
    _lambda_zip_unzipped_size,
    _running_in_dev_container,
    _thread_asset_consumers,
    cdk_asset_consumer,
    prepare_cdk_assets,
)
from .assets import (
    _ASSET_SOURCE_EXCLUDED,
    _ASSET_SOURCE_REPORT_LIMIT,
    _ASSET_SOURCE_ROOTS,
    _CDK_ASSET_SPECS,
    _CLI_BUILT_LAMBDA_SOURCES,
    _HELM_CDK_ASSET,
    _INFERENCE_STREAMING_CDK_ASSET,
    _KUBECTL_CDK_ASSET,
    _LAMBDA_BUILD_MANIFEST,
    _LAMBDA_SOURCE_IGNORED_DIRECTORIES,
    _LAMBDA_SOURCE_IGNORED_FILES,
    AssetPermissionError,
    _asset_build_is_fresh_unlocked,
    _asset_input_digests,
    _asset_tree_digest,
    _asset_tree_is_world_readable,
    _asset_tree_paths,
    _hidden_from_other_users,
    _lambda_asset_lock,
    _modes_gate_reads,
    _normalize_asset_modes,
    _prepare_lambda_asset,
    _publish_staged_asset,
    _published_while_waiting,
    _read_build_manifest,
    _recover_interrupted_asset_publish,
    _safe_rmtree,
    _skip_asset_source_directory,
    _skip_asset_source_file,
    _thread_asset_locks,
    _write_build_manifest,
    check_asset_sources_readable,
    normalize_staged_asset_modes,
    unreadable_asset_sources,
)
from .base import (
    ChangeSetPreparedCallback,
    CleanupOutcomeCallback,
    EcrRepositoryCreatedCallback,
    PreparedChangeSetAuthority,
    StackAuthorizationCallback,
    _StackOperationSafetyKwargs,
    logger,
)
from .cdk_cli import (
    CDK_TERMINATE_GRACE_SECONDS,
    CdkToolchainError,
    StackOperationTerminated,
    _cdk_library_minimum_cli_version,
    _cdk_version_key,
    _sigterm_raises_terminated,
)
from .cdk_json import (
    _CONFIG_LOCK_FILENAME,
    ConfigMutationLockError,
    _atomic_write_bytes,
    _config_mutation_lock,
    _config_process_lock,
    _find_cdk_json,
    serialize_cdk_json,
)
from .cleanup_backup import BackupCleanupMixin
from .cleanup_iam import IamCleanupMixin
from .cleanup_logs import LogGroupCleanupMixin
from .cleanup_network import NetworkCleanupMixin
from .cleanup_parameters import ParameterCleanupMixin
from .cleanup_volumes import VolumeCleanupMixin, _describe_volume_record, _volume_pvc_name
from .cloudformation import StackInfo
from .deploy import _detect_container_runtime
from .destroy import DestroyMixin
from .feature_toggles import (
    _CLUSTER_OBSERVABILITY_DEFAULTS,
    _get_feature_config,
    _update_feature_config,
    get_analytics_config,
    get_aurora_config,
    get_cluster_observability_config,
    get_eks_cluster_config,
    get_fsx_config,
    get_hyperpod_config,
    get_pcs_config,
    get_valkey_config,
    update_analytics_config,
    update_aurora_config,
    update_cluster_observability_config,
    update_eks_cluster_config,
    update_fsx_config,
    update_hyperpod_config,
    update_pcs_config,
    update_valkey_config,
)
from .file_locks import (
    _ASSET_LOCK_TIMEOUT_SECONDS_DEFAULT,
    _FILE_LOCK_RETRY_SECONDS,
    _acquire_file_lock,
    _acquire_posix_flock,
    _ensure_windows_lock_byte,
    _file_lock_timeout_seconds,
    _release_file_lock,
    _try_shared_file_lock,
)
from .ordering import (
    _get_stack_destroy_phases,
    _is_pre_regional_stack,
    _is_regional_api_bridge_stack,
    _persistent_stack_region,
    get_stack_deployment_order,
    get_stack_destroy_order,
)
from .regions import _known_cloudformation_regions

# <pyflowchart-code-diagram> BEGIN - auto-inserted, do not edit
# Flowchart(s) generated from this file:
#   * ``StackManager.deploy_orchestrated`` -> ``diagrams/code_diagrams/cli/stacks/__init__.StackManager_deploy_orchestrated.html``
#     (PNG: ``diagrams/code_diagrams/cli/stacks/__init__.StackManager_deploy_orchestrated.png``)
#   * ``StackManager.destroy_orchestrated`` -> ``diagrams/code_diagrams/cli/stacks/__init__.StackManager_destroy_orchestrated.html``
#     (PNG: ``diagrams/code_diagrams/cli/stacks/__init__.StackManager_destroy_orchestrated.png``)
# After changing one of these functions, run ``python diagrams/generate.py --code-only``.
# <pyflowchart-code-diagram> END


if TYPE_CHECKING:
    from ..config import GCOConfig


class StackManager(
    VolumeCleanupMixin,
    ParameterCleanupMixin,
    NetworkCleanupMixin,
    LogGroupCleanupMixin,
    IamCleanupMixin,
    BackupCleanupMixin,
    DestroyMixin,
):
    """Manages CDK stack operations."""

    def deploy_orchestrated(  # noqa: C901 - predates the complexity limit
        self,
        require_approval: bool = True,
        outputs_file: str | None = None,
        parameters: dict[str, str] | None = None,
        tags: dict[str, str] | None = None,
        progress: str = "events",
        on_stack_start: Callable[[str], None] | None = None,
        on_stack_complete: Callable[[str, bool], None] | None = None,
        parallel: bool = False,
        max_workers: int = 4,
        allow_bootstrap: bool = True,
        bootstrap_stacks: Mapping[str, Mapping[str, str]] | None = None,
        expected_stack_ids: Mapping[str, str | None] | None = None,
        prepared_change_sets: PreparedChangeSetAuthority | None = None,
        authorize_stack: StackAuthorizationCallback | None = None,
        strict_deployment_token: str | None = None,
        on_change_set_prepared: ChangeSetPreparedCallback | None = None,
        on_ecr_repository_created: EcrRepositoryCreatedCallback | None = None,
    ) -> tuple[bool, list[str], list[str]]:
        """
        Deploy all stacks in the correct order.

        Deploys global stacks first (the optional analytics stack between the
        global and API Gateway stacks), then base regional stacks, regional API
        bridges, and finally monitoring. Parallelism never crosses a dependency
        level.

        Args:
            require_approval: Whether to require approval for changes
            outputs_file: File to write outputs to
            parameters: CDK parameters
            tags: Tags to apply to stacks
            progress: Progress display type
            on_stack_start: Callback(stack_name) called when starting a stack
            on_stack_complete: Callback(stack_name, success) called when stack completes
            parallel: Deploy regional stacks in parallel
            max_workers: Maximum number of parallel deployments (default: 4)

        Returns:
            Tuple of (overall_success, successful_stacks, failed_stacks)

        Raises:
            AssetPermissionError: before the stack listing synthesizes
                anything, when a deployable source is owner-only.
        """
        self.ensure_asset_sources_readable()
        stacks = self.list_stacks()
        stack_names = set(stacks)
        project_name = self.config.project_name
        ordered_stacks = get_stack_deployment_order(stacks, project_name=project_name)

        strict_deployment = (
            strict_deployment_token is not None or on_change_set_prepared is not None
        )
        if strict_deployment:
            if not strict_deployment_token or on_change_set_prepared is None:
                raise RuntimeError(
                    "Strict deployment requires both a run token and a prepared-change-set callback"
                )
            if allow_bootstrap:
                raise RuntimeError("Strict orchestrated deployment cannot auto-bootstrap")
            if authorize_stack is None:
                raise RuntimeError("Strict orchestrated deployment requires an exact authorizer")
            if expected_stack_ids is None:
                raise RuntimeError("Strict orchestrated deployment lacks target identities")
            if prepared_change_sets is None:
                raise RuntimeError("Strict orchestrated deployment lacks change-set history")
            missing = sorted(set(stacks) - set(expected_stack_ids))
            unexpected = sorted(set(expected_stack_ids) - set(stacks))
            if missing or unexpected:
                raise RuntimeError(
                    "Strict deployment target map does not match the CDK graph; "
                    f"missing={missing}, unexpected={unexpected}"
                )
            missing_history = sorted(set(stacks) - set(prepared_change_sets))
            unexpected_history = sorted(set(prepared_change_sets) - set(stacks))
            if missing_history or unexpected_history:
                raise RuntimeError(
                    "Strict change-set history does not match the CDK graph; "
                    f"missing={missing_history}, unexpected={unexpected_history}"
                )

            # Validate every toolkit and every expected stack before the first
            # repository copy, stuck-stack recovery, or CloudFormation mutation.
            validated_regions: set[str] = set()
            for target_name in ordered_stacks:
                region = self._get_deploy_region(target_name)
                if not region:
                    raise RuntimeError(f"Could not resolve deploy Region for {target_name}")
                if region not in validated_regions:
                    expected_bootstrap = (bootstrap_stacks or {}).get(region)
                    if expected_bootstrap is None:
                        raise RuntimeError(
                            f"Strict deployment lacks a checkpointed CDKToolkit identity for {region}"
                        )
                    self._validate_bootstrap_stack(region, expected_bootstrap)
                    validated_regions.add(region)

                expected_id = expected_stack_ids[target_name]
                target = self._describe_stack_target(
                    target_name,
                    expected_stack_id=expected_id,
                    require_expected_identity=True,
                )
                if expected_id is not None and target is None:
                    raise RuntimeError(
                        f"Checkpointed stack {expected_id} is absent; refusing recreation"
                    )
                if target is not None:
                    authorize_stack(target_name, region, str(target[2]["StackId"]))

        # Separate stacks into four dependency levels by suffix/marker so
        # ordering is independent of project_name (#139):
        # 1. Pre-regional global stacks (<project>-global, then the optional
        #    <project>-analytics, whose Studio wiring the API Gateway imports,
        #    then <project>-api-gateway, then each Region's optional
        #    <project>-<region>-persistent, whose bucket that Region's
        #    regional stack reads from SSM)
        # 2. Base regional stacks (<project>-<region>, parallel-safe)
        # 3. Regional API bridges (<project>-regional-api-<region>, depend on base)
        # 4. Monitoring (depends on regional stacks)
        pre_regional_stacks = [
            s for s in ordered_stacks if _is_pre_regional_stack(s, project_name=project_name)
        ]
        regional_api_stacks = [
            s
            for s in ordered_stacks
            if _is_regional_api_bridge_stack(
                s,
                project_name=project_name,
                stack_names=stack_names,
            )
        ]
        regional_stacks = [
            s
            for s in ordered_stacks
            if not s.endswith("-monitoring")
            and not _is_pre_regional_stack(s, project_name=project_name)
            and not _is_regional_api_bridge_stack(
                s,
                project_name=project_name,
                stack_names=stack_names,
            )
        ]
        post_regional_stacks = [s for s in ordered_stacks if s.endswith("-monitoring")]

        successful: list[str] = []
        failed: list[str] = []
        deployment_safety: _StackOperationSafetyKwargs = {
            "allow_bootstrap": allow_bootstrap,
            "bootstrap_stacks": bootstrap_stacks,
            "expected_stack_ids": expected_stack_ids,
            "prepared_change_sets": prepared_change_sets,
            "authorize_stack": authorize_stack,
            "strict_deployment_token": strict_deployment_token,
            "on_change_set_prepared": on_change_set_prepared,
            "on_ecr_repository_created": on_ecr_repository_created,
        }

        # Phase 1: Deploy pre-regional global stacks sequentially
        for stack_name in pre_regional_stacks:
            if on_stack_start:
                on_stack_start(stack_name)

            success = self.deploy(
                stack_name=stack_name,
                require_approval=require_approval,
                outputs_file=outputs_file,
                parameters=parameters,
                tags=tags,
                progress=progress,
                **deployment_safety,
            )

            if success:
                successful.append(stack_name)
            else:
                failed.append(stack_name)

            if on_stack_complete:
                on_stack_complete(stack_name, success)

            # Stop on failure to prevent cascading issues
            if not success:
                return False, successful, failed

        # Phase 2: Deploy regional stacks (parallel or sequential)
        # All regional stacks pass --exclusively: globals are already deployed
        # in Phase 1, so CDK doesn't need to re-evaluate them. Skipping that
        # re-evaluation avoids re-running custom resources (notably
        # KubectlApplyManifests) on the global stacks every time a regional
        # stack is deployed — that would otherwise re-apply manifests and
        # rollout-restart controllers for no actual change.
        if regional_stacks:
            if parallel and len(regional_stacks) > 1:
                # Parallel deployment of regional stacks
                successful_regional, failed_regional = self._deploy_stacks_parallel(
                    stacks=regional_stacks,
                    require_approval=require_approval,
                    outputs_file=outputs_file,
                    parameters=parameters,
                    tags=tags,
                    progress=progress,
                    on_stack_start=on_stack_start,
                    on_stack_complete=on_stack_complete,
                    max_workers=max_workers,
                    allow_bootstrap=allow_bootstrap,
                    bootstrap_stacks=bootstrap_stacks,
                    expected_stack_ids=expected_stack_ids,
                    prepared_change_sets=prepared_change_sets,
                    authorize_stack=authorize_stack,
                    strict_deployment_token=strict_deployment_token,
                    on_change_set_prepared=on_change_set_prepared,
                    on_ecr_repository_created=on_ecr_repository_created,
                )
                successful.extend(successful_regional)
                failed.extend(failed_regional)

                # Stop if any regional stack failed
                if failed_regional:
                    return False, successful, failed
            else:
                # Sequential deployment
                for stack_name in regional_stacks:
                    if on_stack_start:
                        on_stack_start(stack_name)

                    success = self.deploy(
                        stack_name=stack_name,
                        require_approval=require_approval,
                        outputs_file=outputs_file,
                        parameters=parameters,
                        tags=tags,
                        progress=progress,
                        exclusively=True,
                        **deployment_safety,
                    )

                    if success:
                        successful.append(stack_name)
                    else:
                        failed.append(stack_name)

                    if on_stack_complete:
                        on_stack_complete(stack_name, success)

                    # Stop on failure
                    if not success:
                        return False, successful, failed

        # Phase 3: Deploy regional API bridges only after every base regional
        # stack is complete. Bridges within this level remain parallel-safe.
        if regional_api_stacks:
            if parallel and len(regional_api_stacks) > 1:
                successful_api, failed_api = self._deploy_stacks_parallel(
                    stacks=regional_api_stacks,
                    require_approval=require_approval,
                    outputs_file=outputs_file,
                    parameters=parameters,
                    tags=tags,
                    progress=progress,
                    on_stack_start=on_stack_start,
                    on_stack_complete=on_stack_complete,
                    max_workers=max_workers,
                    allow_bootstrap=allow_bootstrap,
                    bootstrap_stacks=bootstrap_stacks,
                    expected_stack_ids=expected_stack_ids,
                    prepared_change_sets=prepared_change_sets,
                    authorize_stack=authorize_stack,
                    strict_deployment_token=strict_deployment_token,
                    on_change_set_prepared=on_change_set_prepared,
                    on_ecr_repository_created=on_ecr_repository_created,
                )
                successful.extend(successful_api)
                failed.extend(failed_api)
                if failed_api:
                    return False, successful, failed
            else:
                for stack_name in regional_api_stacks:
                    if on_stack_start:
                        on_stack_start(stack_name)

                    success = self.deploy(
                        stack_name=stack_name,
                        require_approval=require_approval,
                        outputs_file=outputs_file,
                        parameters=parameters,
                        tags=tags,
                        progress=progress,
                        exclusively=True,
                        **deployment_safety,
                    )
                    if success:
                        successful.append(stack_name)
                    else:
                        failed.append(stack_name)
                    if on_stack_complete:
                        on_stack_complete(stack_name, success)
                    if not success:
                        return False, successful, failed

        # Phase 4: Deploy post-regional stacks (monitoring) sequentially.
        # Same rationale as Phase 2: every upstream stack is already
        # deployed, so --exclusively prevents a redundant pass over
        # global/api-gateway/regional.
        for stack_name in post_regional_stacks:
            if on_stack_start:
                on_stack_start(stack_name)

            success = self.deploy(
                stack_name=stack_name,
                require_approval=require_approval,
                outputs_file=outputs_file,
                parameters=parameters,
                tags=tags,
                progress=progress,
                exclusively=True,
                **deployment_safety,
            )

            if success:
                successful.append(stack_name)
            else:
                failed.append(stack_name)

            if on_stack_complete:
                on_stack_complete(stack_name, success)

            if not success:
                return False, successful, failed

        return len(failed) == 0, successful, failed

    def _deploy_stacks_parallel(
        self,
        stacks: list[str],
        require_approval: bool,
        outputs_file: str | None,
        parameters: dict[str, str] | None,
        tags: dict[str, str] | None,
        progress: str,
        on_stack_start: Callable[[str], None] | None,
        on_stack_complete: Callable[[str, bool], None] | None,
        max_workers: int,
        allow_bootstrap: bool,
        bootstrap_stacks: Mapping[str, Mapping[str, str]] | None,
        expected_stack_ids: Mapping[str, str | None] | None,
        prepared_change_sets: PreparedChangeSetAuthority | None,
        authorize_stack: StackAuthorizationCallback | None,
        strict_deployment_token: str | None = None,
        on_change_set_prepared: ChangeSetPreparedCallback | None = None,
        on_ecr_repository_created: EcrRepositoryCreatedCallback | None = None,
    ) -> tuple[list[str], list[str]]:
        """Deploy multiple stacks in parallel using separate CDK output directories."""
        import tempfile

        successful: list[str] = []
        failed: list[str] = []
        lock = Lock()

        def deploy_single(stack_name: str) -> tuple[str, bool]:
            # Use a unique output directory in /tmp for each parallel deployment
            # This avoids CDK copying cdk.out.* directories into assets
            output_dir = tempfile.mkdtemp(prefix=f"cdk-{stack_name}-")
            try:
                if on_stack_start:
                    with lock:
                        on_stack_start(stack_name)

                success = self.deploy(
                    stack_name=stack_name,
                    require_approval=require_approval,
                    outputs_file=outputs_file,
                    parameters=parameters,
                    tags=tags,
                    progress=progress,
                    output_dir=output_dir,
                    exclusively=True,
                    allow_bootstrap=allow_bootstrap,
                    bootstrap_stacks=bootstrap_stacks,
                    expected_stack_ids=expected_stack_ids,
                    prepared_change_sets=prepared_change_sets,
                    authorize_stack=authorize_stack,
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
                futures = {executor.submit(deploy_single, stack): stack for stack in stacks}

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
                # Terminate registered process groups before waiting for executor
                # shutdown; the context-manager form waits first and can deadlock an
                # interrupted orchestration behind a still-running CDK worker.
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


def get_stack_manager(config: GCOConfig) -> StackManager:
    """Factory function to get a StackManager instance."""
    return StackManager(config)


#: Every name the package re-exports: its public API, and the private helpers
#: other modules and the tests import from it. Patch a name in the module
#: that looks it up, not here.
__all__ = [
    "ADDON_FAILED_STATUS",
    "ADDON_HEALTHY_STATUSES",
    "ADDON_TEARDOWN_STATUS",
    "CDK_TERMINATE_GRACE_SECONDS",
    "DEV_CONTAINER_ENV_VAR",
    "DEV_CONTAINER_NPM_PREFIX",
    "_ASSET_LOCK_TIMEOUT_SECONDS_DEFAULT",
    "_ASSET_SOURCE_EXCLUDED",
    "_ASSET_SOURCE_REPORT_LIMIT",
    "_ASSET_SOURCE_ROOTS",
    "_CDK_ASSET_CONSUMER_MAX_ATTEMPTS",
    "_CDK_ASSET_SPECS",
    "_CLI_BUILT_LAMBDA_SOURCES",
    "_CLUSTER_OBSERVABILITY_DEFAULTS",
    "_CONFIG_LOCK_FILENAME",
    "_FILE_LOCK_RETRY_SECONDS",
    "_HELM_CDK_ASSET",
    "_INFERENCE_STREAMING_CDK_ASSET",
    "_KUBECTL_CDK_ASSET",
    "_LAMBDA_BUILD_MANIFEST",
    "_LAMBDA_SOURCE_COPY_IGNORE_PATTERNS",
    "_LAMBDA_SOURCE_IGNORED_DIRECTORIES",
    "_LAMBDA_SOURCE_IGNORED_FILES",
    "_LAMBDA_ZIP_UNZIPPED_LIMIT_BYTES",
    "AddonRecord",
    "AssetPermissionError",
    "CdkToolchainError",
    "ChangeSetPreparedCallback",
    "CleanupOutcomeCallback",
    "ConfigMutationLockError",
    "EcrRepositoryCreatedCallback",
    "PreparedChangeSetAuthority",
    "StackAuthorizationCallback",
    "StackInfo",
    "StackManager",
    "StackOperationTerminated",
    "_acquire_file_lock",
    "_acquire_posix_flock",
    "_asset_build_is_fresh_unlocked",
    "_asset_build_timeout_seconds",
    "_asset_input_digests",
    "_asset_tree_digest",
    "_asset_tree_is_world_readable",
    "_asset_tree_paths",
    "_atomic_write_bytes",
    "_cdk_library_minimum_cli_version",
    "_cdk_version_key",
    "_config_mutation_lock",
    "_config_process_lock",
    "_describe_volume_record",
    "_detect_container_runtime",
    "_ensure_windows_lock_byte",
    "_file_lock_timeout_seconds",
    "_find_cdk_json",
    "_get_feature_config",
    "_hidden_from_other_users",
    "_is_pre_regional_stack",
    "_known_cloudformation_regions",
    "_lambda_asset_lock",
    "_lambda_zip_unzipped_size",
    "_modes_gate_reads",
    "_normalize_asset_modes",
    "_persistent_stack_region",
    "_prepare_lambda_asset",
    "_publish_staged_asset",
    "_published_while_waiting",
    "_read_build_manifest",
    "_recover_interrupted_asset_publish",
    "_release_file_lock",
    "_running_in_dev_container",
    "_safe_rmtree",
    "_sigterm_raises_terminated",
    "_skip_asset_source_directory",
    "_skip_asset_source_file",
    "_thread_asset_consumers",
    "_thread_asset_locks",
    "_try_shared_file_lock",
    "_update_feature_config",
    "_volume_pvc_name",
    "_write_build_manifest",
    "cdk_asset_consumer",
    "check_asset_sources_readable",
    "get_analytics_config",
    "get_aurora_config",
    "get_cluster_observability_config",
    "get_eks_cluster_config",
    "get_fsx_config",
    "get_hyperpod_config",
    "get_pcs_config",
    "get_stack_deployment_order",
    "get_stack_destroy_order",
    "get_stack_manager",
    "get_valkey_config",
    "normalize_staged_asset_modes",
    "prepare_cdk_assets",
    "read_addon_status",
    "serialize_cdk_json",
    "unreadable_asset_sources",
    "update_analytics_config",
    "update_aurora_config",
    "update_cluster_observability_config",
    "update_eks_cluster_config",
    "update_fsx_config",
    "update_hyperpod_config",
    "update_pcs_config",
    "update_valkey_config",
]
