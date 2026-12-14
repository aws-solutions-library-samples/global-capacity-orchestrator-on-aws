"""``gco stacks deploy-all``: every stack, in dependency order.

The global stacks first, then the base regional stacks (in parallel when asked
to), the regional API bridges, and the monitoring stack last. A failed stack
stops the run.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from threading import Lock
from typing import Any

from .base import (
    ChangeSetPreparedCallback,
    EcrRepositoryCreatedCallback,
    PreparedChangeSetAuthority,
    StackAuthorizationCallback,
    _StackOperationSafetyKwargs,
    logger,
)
from .cdk_cli import _sigterm_raises_terminated
from .deploy import DeployMixin
from .ordering import (
    _is_pre_regional_stack,
    _is_regional_api_bridge_stack,
    get_stack_deployment_order,
)

# <pyflowchart-code-diagram> BEGIN - auto-inserted, do not edit
# Flowchart(s) generated from this file:
#   * ``OrchestratedDeployMixin.deploy_orchestrated`` -> ``diagrams/code_diagrams/cli/stacks/orchestrated_deploy.OrchestratedDeployMixin_deploy_orchestrated.html``
#     (PNG: ``diagrams/code_diagrams/cli/stacks/orchestrated_deploy.OrchestratedDeployMixin_deploy_orchestrated.png``)
# After changing one of these functions, run ``python diagrams/generate.py --code-only``.
# <pyflowchart-code-diagram> END


class OrchestratedDeployMixin(DeployMixin):
    """Deploy every stack in dependency order."""

    def deploy_orchestrated(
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
            self._validate_strict_orchestrated_deployment(
                stacks,
                ordered_stacks,
                allow_bootstrap=allow_bootstrap,
                bootstrap_stacks=bootstrap_stacks,
                expected_stack_ids=expected_stack_ids,
                prepared_change_sets=prepared_change_sets,
                authorize_stack=authorize_stack,
                strict_deployment_token=strict_deployment_token,
                on_change_set_prepared=on_change_set_prepared,
            )

        # Ask API Gateway about every API this run deploys before the first
        # stack changes; the per-stack deploys below reuse its answers.
        self.check_api_tls_policies(
            [target for target in self.api_tls_targets() if target.stack_name in stack_names]
        )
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

        # Deploy the four levels in order; a failed stack stops the run.
        # Phase 1 deploys the pre-regional global stacks one at a time.
        # The later phases pass --exclusively: globals are already deployed
        # in Phase 1, so CDK doesn't need to re-evaluate them. Skipping that
        # re-evaluation avoids re-running custom resources (notably
        # KubectlApplyManifests) on the global stacks every time a regional
        # stack is deployed — that would otherwise re-apply manifests and
        # rollout-restart controllers for no actual change. Phase 2 deploys
        # the base regional stacks (in parallel when asked to); Phase 3 the
        # regional API bridges, only after every base regional stack is
        # complete (bridges within this level remain parallel-safe); Phase 4
        # the post-regional stacks (monitoring), one at a time.
        phases = (
            (pre_regional_stacks, False, False),
            (regional_stacks, parallel, True),
            (regional_api_stacks, parallel, True),
            (post_regional_stacks, False, True),
        )
        for phase_stacks, phase_parallel, exclusively in phases:
            if not self._deploy_phase(
                phase_stacks,
                parallel=phase_parallel,
                exclusively=exclusively,
                successful=successful,
                failed=failed,
                require_approval=require_approval,
                outputs_file=outputs_file,
                parameters=parameters,
                tags=tags,
                progress=progress,
                on_stack_start=on_stack_start,
                on_stack_complete=on_stack_complete,
                max_workers=max_workers,
                deployment_safety=deployment_safety,
            ):
                return False, successful, failed

        return len(failed) == 0, successful, failed

    def _validate_strict_orchestrated_deployment(
        self,
        stacks: list[str],
        ordered_stacks: list[str],
        *,
        allow_bootstrap: bool,
        bootstrap_stacks: Mapping[str, Mapping[str, str]] | None,
        expected_stack_ids: Mapping[str, str | None] | None,
        prepared_change_sets: PreparedChangeSetAuthority | None,
        authorize_stack: StackAuthorizationCallback | None,
        strict_deployment_token: str | None,
        on_change_set_prepared: ChangeSetPreparedCallback | None,
    ) -> None:
        """Refuse a strict ``deploy_orchestrated`` whose authority does not cover the CDK graph.

        The run token, the change-set callback, the exact authorizer, the
        target map and the change-set history must all be present, and the
        target map and history must name exactly the stacks ``cdk list``
        returned. Then each Region's checkpointed CDKToolkit and each expected
        stack are revalidated, and every live stack is authorized.
        """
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

    def _deploy_phase(
        self,
        stacks: list[str],
        *,
        parallel: bool,
        exclusively: bool,
        successful: list[str],
        failed: list[str],
        require_approval: bool,
        outputs_file: str | None,
        parameters: dict[str, str] | None,
        tags: dict[str, str] | None,
        progress: str,
        on_stack_start: Callable[[str], None] | None,
        on_stack_complete: Callable[[str, bool], None] | None,
        max_workers: int,
        deployment_safety: _StackOperationSafetyKwargs,
    ) -> bool:
        """Deploy one dependency level of :meth:`deploy_orchestrated`.

        With ``parallel`` and more than one stack, the level deploys through
        :meth:`_deploy_stacks_parallel`; otherwise one stack at a time,
        stopping at the first failure. ``exclusively`` passes
        ``exclusively=True`` to :meth:`deploy`. Each result is appended to
        ``successful`` or ``failed``.

        Returns:
            False when a stack of the level failed, which stops the run.
        """
        if parallel and len(stacks) > 1:
            level_successful, level_failed = self._deploy_stacks_parallel(
                stacks=stacks,
                require_approval=require_approval,
                outputs_file=outputs_file,
                parameters=parameters,
                tags=tags,
                progress=progress,
                on_stack_start=on_stack_start,
                on_stack_complete=on_stack_complete,
                max_workers=max_workers,
                **deployment_safety,
            )
            successful.extend(level_successful)
            failed.extend(level_failed)
            return not level_failed

        phase_options: dict[str, Any] = {"exclusively": True} if exclusively else {}
        for stack_name in stacks:
            if on_stack_start:
                on_stack_start(stack_name)

            success = self.deploy(
                stack_name=stack_name,
                require_approval=require_approval,
                outputs_file=outputs_file,
                parameters=parameters,
                tags=tags,
                progress=progress,
                **phase_options,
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
                return False
        return True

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
