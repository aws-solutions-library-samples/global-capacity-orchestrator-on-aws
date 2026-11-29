"""Destroying one stack.

``DestroyMixin.destroy`` runs ``cdk destroy`` for one stack (or all of them)
and reconciles the result with CloudFormation; identity-fenced (strict)
teardowns delete by ARN instead. Before the analytics stack is destroyed, the
API Gateway stack is redeployed without the imports of its exports, and a
cdk.json the destroy had to change is restored byte for byte.
"""

from __future__ import annotations

import os
import stat
import subprocess
from collections.abc import Mapping
from contextlib import nullcontext
from pathlib import Path

from .base import (
    ChangeSetPreparedCallback,
    EcrRepositoryCreatedCallback,
    PreparedChangeSetAuthority,
    StackAuthorizationCallback,
    logger,
)
from .cdk_json import _atomic_write_bytes, _config_mutation_lock, _find_cdk_json
from .deploy import DeployMixin
from .feature_toggles import get_analytics_config, update_analytics_config
from .ordering import _is_analytics_stack


class DestroyMixin(DeployMixin):
    """Destroy one stack."""

    def destroy(
        self,
        stack_name: str | None = None,
        all_stacks: bool = False,
        force: bool = False,
        output_dir: str | None = None,
        expected_stack_id: str | None = None,
        expected_stack_ids: Mapping[str, str | None] | None = None,
        prepared_change_sets: PreparedChangeSetAuthority | None = None,
        authorize_stack: StackAuthorizationCallback | None = None,
        allow_bootstrap: bool = True,
        bootstrap_stacks: Mapping[str, Mapping[str, str]] | None = None,
        strict_deployment_token: str | None = None,
        on_change_set_prepared: ChangeSetPreparedCallback | None = None,
        on_ecr_repository_created: EcrRepositoryCreatedCallback | None = None,
    ) -> bool:
        """Destroy stacks while restoring any temporary config mutation exactly."""
        config_path: Path | None = None
        if (
            stack_name
            and not all_stacks
            and _is_analytics_stack(stack_name, project_name=self.config.project_name)
        ):
            config_path = _find_cdk_json()
            if config_path is None:
                raise RuntimeError("cdk.json not found before analytics destroy")

        # Analytics teardown may temporarily enable a disabled stack in the CDK
        # app. Hold the shared configuration transaction through restore so a
        # concurrent CLI/MCP edit cannot be silently overwritten by the exact-
        # bytes rollback in ``finally``.
        lock_context = (
            _config_mutation_lock(config_path) if config_path is not None else nullcontext()
        )
        # Deleting the global stack must not delete ECR replication rules GCO
        # did not create, and GCO's own (retained) rule goes once the stack is
        # gone; see cli/ecr_replication.py.
        removes_global = all_stacks or stack_name == f"{self.config.project_name}-global"
        if removes_global:
            refusal = self._ecr_replication_destroy_preflight()
            if refusal is not None:
                print(refusal)
                return False
        with lock_context:
            original_bytes: bytes | None = None
            original_mode: int | None = None
            if config_path is not None:
                original_bytes = config_path.read_bytes()
                original_mode = stat.S_IMODE(config_path.stat().st_mode)
            try:
                destroyed = self._destroy(
                    stack_name=stack_name,
                    all_stacks=all_stacks,
                    force=force,
                    output_dir=output_dir,
                    expected_stack_id=expected_stack_id,
                    expected_stack_ids=expected_stack_ids,
                    prepared_change_sets=prepared_change_sets,
                    authorize_stack=authorize_stack,
                    allow_bootstrap=allow_bootstrap,
                    bootstrap_stacks=bootstrap_stacks,
                    strict_deployment_token=strict_deployment_token,
                    on_change_set_prepared=on_change_set_prepared,
                    on_ecr_repository_created=on_ecr_repository_created,
                )
            finally:
                if config_path is not None and original_bytes is not None:
                    _atomic_write_bytes(config_path, original_bytes, mode=original_mode)
        if destroyed and removes_global:
            removed = self._remove_gco_replication_rules()
            if removed:
                print(
                    f"Removed {self.config.project_name}'s ECR replication rule from the "
                    f"registry in {self.config.global_region}; other rules were kept."
                )
        return destroyed

    def _destroy(
        self,
        stack_name: str | None = None,
        all_stacks: bool = False,
        force: bool = False,
        output_dir: str | None = None,
        expected_stack_id: str | None = None,
        expected_stack_ids: Mapping[str, str | None] | None = None,
        prepared_change_sets: PreparedChangeSetAuthority | None = None,
        authorize_stack: StackAuthorizationCallback | None = None,
        allow_bootstrap: bool = True,
        bootstrap_stacks: Mapping[str, Mapping[str, str]] | None = None,
        strict_deployment_token: str | None = None,
        on_change_set_prepared: ChangeSetPreparedCallback | None = None,
        on_ecr_repository_created: EcrRepositoryCreatedCallback | None = None,
    ) -> bool:
        """Destroy CDK stacks.

        If the target stack exists in CloudFormation but isn't in the CDK
        app (e.g. because a toggle was disabled), temporarily enables the
        toggle so CDK can synthesize and destroy the stack properly. This
        ensures custom resource cleanup handlers (like the analytics
        cleanup Lambda) fire during deletion.

        Args:
            stack_name: Name of the stack to destroy
            all_stacks: Destroy all stacks
            force: Skip confirmation prompts
            output_dir: Custom CDK output directory (for parallel deployments)
        """
        strict_identity, expected_stack_id = self._fenced_destroy_identity(
            stack_name,
            all_stacks=all_stacks,
            expected_stack_id=expected_stack_id,
            expected_stack_ids=expected_stack_ids,
            authorize_stack=authorize_stack,
        )

        # Strict callers never enter CDK's name-based destroy or toggle-based
        # recovery paths. Analytics may first require one strict prepared
        # change set on the exact API stack to remove cross-stack imports.
        if strict_identity and stack_name and not all_stacks:
            if self._cdk_cancel_event.is_set():
                raise RuntimeError(f"Strict teardown cancelled before deleting {stack_name}")
            if _is_analytics_stack(stack_name, project_name=self.config.project_name):
                if expected_stack_ids is None:
                    raise RuntimeError(
                        "Identity-fenced analytics teardown requires the complete expected "
                        "stack identity map"
                    )
                safe_to_destroy = self._remove_api_gateway_analytics_dependency(
                    allow_bootstrap=allow_bootstrap,
                    bootstrap_stacks=bootstrap_stacks,
                    expected_stack_ids=expected_stack_ids,
                    prepared_change_sets=prepared_change_sets,
                    authorize_stack=authorize_stack,
                    strict_deployment_token=(
                        f"{strict_deployment_token}-drop-analytics-routes"
                        if strict_deployment_token is not None
                        else None
                    ),
                    on_change_set_prepared=on_change_set_prepared,
                    on_ecr_repository_created=on_ecr_repository_created,
                )
                if not safe_to_destroy:
                    return False
            return self._cloudformation_delete_stack(
                stack_name,
                expected_stack_id=expected_stack_id,
                authorize_stack=authorize_stack,
                require_expected_identity=True,
            )

        # A regional API bridge disappears from the CDK app when its Region is
        # removed from configuration. Only this exact project-scoped shape with
        # an SDK-known CloudFormation Region may bypass CDK; configured bridges,
        # arbitrary suffixes, and every other stack keep the normal CDK path.
        if stack_name and not all_stacks:
            orphan_region = self._get_orphan_regional_api_region(stack_name)
            if orphan_region is not None:
                if not self._stack_exists_in_cloudformation(stack_name):
                    return True
                print(
                    f"  {stack_name} is absent from the configured CDK app; "
                    f"deleting it directly in {orphan_region}..."
                )
                return self._cloudformation_delete_stack(
                    stack_name,
                    expected_stack_id=expected_stack_id,
                    authorize_stack=authorize_stack,
                )

        # If destroying a specific stack that exists in CloudFormation but
        # might not be in the CDK app, temporarily enable its toggle.
        toggle_restored = False
        if (
            stack_name
            and not all_stacks
            and _is_analytics_stack(stack_name, project_name=self.config.project_name)
            and self._stack_exists_in_cloudformation(stack_name)
        ):
            toggle_restored = self._ensure_analytics_enabled_for_destroy()

        # The analytics stack exports values (e.g. Cognito pool ARN) that
        # gco-api-gateway imports. CloudFormation blocks deletion of stacks
        # with consumed exports. To break the dependency, redeploy the API
        # gateway with analytics disabled first, then destroy analytics.
        if (
            stack_name
            and not all_stacks
            and _is_analytics_stack(stack_name, project_name=self.config.project_name)
        ):
            safe_to_destroy = self._remove_api_gateway_analytics_dependency(
                allow_bootstrap=allow_bootstrap,
                bootstrap_stacks=bootstrap_stacks,
                expected_stack_ids=expected_stack_ids,
                prepared_change_sets=prepared_change_sets,
                authorize_stack=authorize_stack,
                strict_deployment_token=strict_deployment_token,
                on_change_set_prepared=on_change_set_prepared,
                on_ecr_repository_created=on_ecr_repository_created,
            )
            if not safe_to_destroy:
                # Restore analytics toggle before bailing out.
                if toggle_restored:
                    self._restore_analytics_disabled()
                project = self.config.project_name
                print(
                    f"  Aborting {project}-analytics destroy: {project}-api-gateway "
                    "still imports analytics exports. Fix the API gateway and retry."
                )
                return False

        # Non-strict callers may still use CDK's name-based path. Strict calls
        # returned above after exact-ARN deletion.
        cmd = ["destroy"]

        if all_stacks:
            cmd.append("--all")
        elif stack_name:
            cmd.append(stack_name)
            # --exclusively prevents CDK from cascading the destroy to
            # dependent stacks (e.g. destroying gco-analytics should not
            # also destroy gco-api-gateway just because it references the
            # presigned-URL Lambda ARN).
            cmd.append("--exclusively")

        if force:
            cmd.append("--force")

        if output_dir:
            cmd.extend(["--output", output_dir])

        # Per-stack wall-clock cap so a wedged ``cdk destroy`` (its
        # post-delete polling loop hanging after CloudFormation has
        # already finished) can't block the orchestrator forever. Default
        # 90 minutes: a healthy EKS regional teardown has been observed
        # needing ~60 (the VPC Lambda ENI detach alone can serialise for
        # 20+ while CloudFormation keeps making progress), and the prior
        # 45-minute cap killed the poller mid-delete — the AWS-side
        # reconciliation below recovered, but the timeout should mark a
        # wedged CDK, not a normal teardown. Override via
        # GCO_CDK_DESTROY_TIMEOUT_SECONDS.
        timeout_s = float(os.environ.get("GCO_CDK_DESTROY_TIMEOUT_SECONDS", "5400"))

        try:
            result = self._run_cdk(cmd, timeout=timeout_s)
            cdk_succeeded = result.returncode == 0
        except subprocess.TimeoutExpired:
            # CDK hung. Verify the AWS-side state below — if the stack
            # is gone in CloudFormation, the destroy actually succeeded
            # and the timeout was just CDK's polling loop wedged.
            print(
                f"  cdk destroy timed out after {timeout_s}s; verifying "
                f"CloudFormation state for {stack_name}..."
            )
            cdk_succeeded = False

        if self._cdk_cancel_event.is_set():
            raise RuntimeError("CDK teardown cancelled before AWS-side reconciliation")

        # Restore the toggle if we changed it
        if toggle_restored:
            self._restore_analytics_disabled()

        # Reconcile against CloudFormation. A local CDK timeout/failure is not
        # an AWS failure when the delete operation is still healthy. Once AWS
        # reports DELETE_IN_PROGRESS, wait for bounded server-side convergence
        # instead of letting the orchestrator advance into dependent stacks.
        if stack_name and not all_stacks:
            return self._reconcile_destroy(
                stack_name,
                expected_stack_id=expected_stack_id,
                cdk_succeeded=cdk_succeeded,
            )

        return cdk_succeeded

    @staticmethod
    def _fenced_destroy_identity(
        stack_name: str | None,
        *,
        all_stacks: bool,
        expected_stack_id: str | None,
        expected_stack_ids: Mapping[str, str | None] | None,
        authorize_stack: StackAuthorizationCallback | None,
    ) -> tuple[bool, str | None]:
        """Check the identity fence of a :meth:`_destroy` call.

        A destroy is identity-fenced (strict) when it is given an expected
        stack ID or the expected-ID map. It must then name exactly one stack,
        have an exact stack authorizer, and, with the map, find the stack in it
        with an ID that agrees with ``expected_stack_id``.

        Returns:
            Whether the destroy is fenced, and the stack's expected ID.
        """
        if all_stacks and (expected_stack_id is not None or expected_stack_ids is not None):
            raise RuntimeError("Identity-fenced teardown cannot use all_stacks=True")
        if stack_name is None and (expected_stack_id is not None or expected_stack_ids is not None):
            raise RuntimeError("Identity-fenced teardown requires exactly one named stack")

        strict_identity = expected_stack_id is not None or expected_stack_ids is not None
        if stack_name is not None and expected_stack_ids is not None:
            if stack_name not in expected_stack_ids:
                raise RuntimeError(
                    f"Strict teardown lacks authoritative target state for {stack_name}"
                )
            mapped_stack_id = expected_stack_ids[stack_name]
            if expected_stack_id is not None and expected_stack_id != mapped_stack_id:
                raise RuntimeError(f"Conflicting expected stack identities for {stack_name}")
            expected_stack_id = mapped_stack_id
        if strict_identity and authorize_stack is None:
            raise RuntimeError("Identity-fenced teardown requires an exact stack authorizer")
        return strict_identity, expected_stack_id

    def _reconcile_destroy(
        self,
        stack_name: str,
        *,
        expected_stack_id: str | None,
        cdk_succeeded: bool,
    ) -> bool:
        """Decide a one-stack destroy from CloudFormation's state after ``cdk destroy``.

        An absent stack is a success whatever CDK reported; a stack still
        deleting is waited for; DELETE_FAILED fails. A stack CDK reported
        destroyed but CloudFormation still has (not deleting) is deleted
        directly; after a CDK failure it fails the destroy.
        """
        still_present = self._stack_exists_in_cloudformation(stack_name)
        if not still_present:
            if not cdk_succeeded:
                print(
                    f"  cdk reported a non-zero exit but {stack_name} is "
                    "already deleted in CloudFormation — treating as success."
                )
            return True

        status = self._get_stack_status(stack_name, expected_stack_id)
        if status == "DELETE_IN_PROGRESS":
            return self._wait_for_stack_delete_convergence(
                stack_name,
                initial_status=status,
            )
        if status == "DELETE_FAILED":
            self._print_stack_delete_heartbeat(
                stack_name,
                status,
                expected_stack_id,
            )
            print(f"  {stack_name} reached DELETE_FAILED; refusing to continue teardown.")
            return False

        # A zero CDK exit with a still-present, non-deleting stack is a rare
        # client-side false success. Start deletion directly and then use
        # the same bounded convergence loop. A non-zero exit in any other
        # state means CDK failed before it started a delete operation.
        if cdk_succeeded:
            return self._cloudformation_delete_stack(stack_name)
        print(
            f"  cdk failed and {stack_name} is still {status or 'in an unknown state'}; "
            "no active CloudFormation delete operation was confirmed."
        )
        return False

    def _ensure_analytics_enabled_for_destroy(self) -> bool:
        """Temporarily enable analytics so CDK includes the stack for destroy."""
        try:
            current = get_analytics_config()
            if not current.get("enabled"):
                update_analytics_config({"enabled": True})
                return True
        except Exception as exc:
            logger.debug(
                "Failed to enable analytics toggle for destroy: %s",
                exc,
                exc_info=True,
            )
        return False

    def _restore_analytics_disabled(self) -> None:
        """Restore analytics toggle to disabled after destroy."""
        try:
            update_analytics_config({"enabled": False})
        except Exception as exc:
            logger.warning(
                "Failed to restore analytics toggle to disabled after destroy: %s",
                exc,
                exc_info=True,
            )

    def _remove_api_gateway_analytics_dependency(
        self,
        *,
        allow_bootstrap: bool = True,
        bootstrap_stacks: Mapping[str, Mapping[str, str]] | None = None,
        expected_stack_ids: Mapping[str, str | None] | None = None,
        prepared_change_sets: PreparedChangeSetAuthority | None = None,
        authorize_stack: StackAuthorizationCallback | None = None,
        strict_deployment_token: str | None = None,
        on_change_set_prepared: ChangeSetPreparedCallback | None = None,
        on_ecr_repository_created: EcrRepositoryCreatedCallback | None = None,
    ) -> bool:
        """Redeploy gco-api-gateway with analytics disabled to drop cross-stack imports.

        The analytics stack exports values (Cognito pool ARN, presigned-URL
        Lambda ARN) that gco-api-gateway imports for the /studio/* routes.
        CloudFormation blocks deletion of stacks with consumed exports. By
        disabling analytics and redeploying the API gateway, the /studio/*
        routes are removed and the imports are dropped, unblocking the
        analytics stack deletion.

        Returns:
            True if the analytics stack is safe to destroy (either because
            no consumer remains or because the redeploy successfully
            dropped the imports). False if a consumer of the analytics
            exports still exists and the analytics destroy will fail.
        """
        api_gateway_stack = f"{self.config.project_name}-api-gateway"
        analytics_stack = f"{self.config.project_name}-analytics"

        strict_identity = expected_stack_ids is not None
        if strict_identity:
            assert expected_stack_ids is not None
            if api_gateway_stack not in expected_stack_ids:
                raise RuntimeError(
                    f"Strict teardown lacks authoritative target state for {api_gateway_stack}"
                )
            api_gateway_expected_id = expected_stack_ids[api_gateway_stack]
        else:
            api_gateway_expected_id = None

        # Fast path: if the api-gateway stack doesn't exist (or has already
        # been deleted/rolled-back into a non-consuming state), there's
        # nothing importing the analytics exports. Skip the redeploy entirely.
        if not self._stack_exists_in_cloudformation(
            api_gateway_stack,
            expected_stack_id=api_gateway_expected_id,
            require_expected_identity=strict_identity,
        ):
            logger.info(
                "%s does not exist in CloudFormation; skipping redeploy before analytics destroy.",
                api_gateway_stack,
            )
            return True

        # Second fast path: if the deployed api-gateway isn't actually
        # importing anything from the analytics stack, we don't need to
        # touch it. This happens when analytics was never fully wired up.
        if not self._api_gateway_imports_from_analytics():
            logger.info(
                "%s does not import any %s exports; skipping redeploy before analytics destroy.",
                api_gateway_stack,
                analytics_stack,
            )
            return True

        if strict_identity and (
            not strict_deployment_token or on_change_set_prepared is None or authorize_stack is None
        ):
            raise RuntimeError(
                "Strict analytics teardown cannot remove API imports without "
                "prepared-change-set authority"
            )

        try:
            # Temporarily disable analytics so CDK drops the /studio/* routes.
            current = get_analytics_config()
            was_enabled = current.get("enabled", False)
            if was_enabled:
                update_analytics_config({"enabled": False})

            print(f"  Updating {api_gateway_stack} to remove analytics routes...")
            import tempfile

            with tempfile.TemporaryDirectory() as tmp_out:
                success = self.deploy(
                    stack_name=api_gateway_stack,
                    require_approval=False,
                    exclusively=True,
                    output_dir=tmp_out,
                    allow_bootstrap=allow_bootstrap,
                    bootstrap_stacks=bootstrap_stacks,
                    expected_stack_ids=expected_stack_ids,
                    prepared_change_sets=prepared_change_sets,
                    authorize_stack=authorize_stack,
                    strict_deployment_token=strict_deployment_token,
                    on_change_set_prepared=on_change_set_prepared,
                    on_ecr_repository_created=on_ecr_repository_created,
                )

            # Re-enable analytics so CDK can synthesize the analytics stack
            # for the destroy operation (custom resources need to fire).
            if was_enabled:
                update_analytics_config({"enabled": True})

            if not success:
                # The redeploy failed. That's only a real problem if the
                # api-gateway still imports analytics exports. Recheck:
                # the auto-cleanup of ROLLBACK_COMPLETE stacks may have
                # deleted the consumer entirely, in which case the destroy
                # can still proceed.
                if not self._api_gateway_imports_from_analytics():
                    logger.info(
                        "%s redeploy failed, but the stack no longer imports "
                        "analytics exports (likely deleted during cleanup). "
                        "Analytics destroy can proceed.",
                        api_gateway_stack,
                    )
                    return True
                logger.error(
                    "Failed to redeploy %s to drop analytics imports, and the "
                    "stack still consumes analytics exports. Destroying %s will "
                    "fail with 'Export ... cannot be deleted as it is in use'. "
                    "Fix %s first (see events above) and retry.",
                    api_gateway_stack,
                    analytics_stack,
                    api_gateway_stack,
                )
                return False

            return True
        except Exception as exc:
            logger.warning(
                "Failed to remove API gateway analytics dependency: %s",
                exc,
                exc_info=True,
            )
            # On unexpected exceptions, recheck whether imports remain.
            # Be permissive only if we can confirm the destroy is safe.
            try:
                return not self._api_gateway_imports_from_analytics()
            except Exception:
                return False

    def _api_gateway_imports_from_analytics(self) -> bool:
        """Return True if gco-api-gateway imports any exports from gco-analytics.

        Uses CloudFormation's ``list_exports`` + ``list_imports`` to detect
        cross-stack references at runtime. This is more reliable than
        inspecting the CDK app because it reflects what's actually
        deployed.
        """
        import boto3

        analytics_stack = f"{self.config.project_name}-analytics"
        api_gateway_stack = f"{self.config.project_name}-api-gateway"

        region = self._get_deploy_region(analytics_stack)
        if not region:
            return False

        try:
            cfn = boto3.client("cloudformation", region_name=region)
            # Collect every export whose owning stack is the analytics stack.
            analytics_exports: list[str] = []
            paginator = cfn.get_paginator("list_exports")
            for page in paginator.paginate():
                for export in page.get("Exports", []):
                    owner = export.get("ExportingStackId", "")
                    # ExportingStackId is a full ARN; match by stack name.
                    if f":stack/{analytics_stack}/" in owner:
                        analytics_exports.append(export["Name"])

            if not analytics_exports:
                return False

            # For each export, check whether the api-gateway stack is
            # listed as an importer. ``list_imports`` returns the stack
            # names that currently import the given export.
            import_paginator = cfn.get_paginator("list_imports")
            for export_name in analytics_exports:
                try:
                    for page in import_paginator.paginate(ExportName=export_name):
                        for importer in page.get("Imports", []):
                            if importer == api_gateway_stack:
                                return True
                except Exception as exc:
                    # ``list_imports`` raises when an export has zero
                    # consumers — treat that as "not imported" and move on.
                    logger.debug(
                        "list_imports(%s) failed (likely no consumers): %s",
                        export_name,
                        exc,
                    )
            return False
        except Exception as exc:
            logger.debug(
                "Failed to check analytics imports for %s: %s",
                api_gateway_stack,
                exc,
                exc_info=True,
            )
            # On failure to check, err on the side of attempting the
            # redeploy so we don't skip necessary cleanup.
            return True
