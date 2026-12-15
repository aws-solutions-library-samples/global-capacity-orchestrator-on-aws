"""Deploying one stack.

``DeployMixin.deploy`` runs ``cdk deploy`` for one stack (or all of them) and
reconciles CDK's exit status with CloudFormation's: a CDK failure that left a
fresh ``*_COMPLETE`` stack is a success, and a CDK success that left a
rolled-back stack is a failure. Strict deployments go through prepared change
sets (:mod:`cli.stacks.change_sets`).
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping
from datetime import UTC, datetime

from cli._container_runtime import _detect_container_runtime_uncached

from .api_tls import ApiTlsPolicyMixin
from .base import (
    ChangeSetPreparedCallback,
    EcrRepositoryCreatedCallback,
    PreparedChangeSetAuthority,
    StackAuthorizationCallback,
)
from .bootstrap import BootstrapMixin
from .change_sets import ChangeSetMixin
from .deploy_diagnostics import DeployDiagnosticsMixin
from .ecr import EcrMixin
from .ordering import _is_analytics_stack

_LIVE_VALIDATION_PROVIDER_LOG_CONTEXT = "gco_live_validation_retain_provider_log_groups"


# Container runtime detection lives in cli/_container_runtime.py so it can
# be shared between StackManager (CDK asset bundling) and ImageManager
# (gco images build/push). The uncached probe is imported from there;
# this module keeps its own small cache, which tests reset here without
# touching the shared module's cache.

# The cached probe result: None until the first probe, then a one-element
# tuple holding the runtime (None inside it when there is none).
_container_runtime_probe: tuple[str | None] | None = None


def _detect_container_runtime() -> str | None:
    """
    Detect available container runtime for CDK asset bundling.

    Thin caching wrapper around the shared
    ``cli._container_runtime._detect_container_runtime_uncached`` probe.
    The cache state is held on this module, so a test can reset
    ``_container_runtime_probe`` here without touching the shared one.
    """
    global _container_runtime_probe
    if _container_runtime_probe is None:
        _container_runtime_probe = (_detect_container_runtime_uncached(),)
    return _container_runtime_probe[0]


class DeployMixin(
    BootstrapMixin, ChangeSetMixin, DeployDiagnosticsMixin, EcrMixin, ApiTlsPolicyMixin
):
    """Deploy one stack."""

    def deploy(
        self,
        stack_name: str | None = None,
        require_approval: bool = True,
        all_stacks: bool = False,
        outputs_file: str | None = None,
        parameters: dict[str, str] | None = None,
        tags: dict[str, str] | None = None,
        progress: str = "events",
        output_dir: str | None = None,
        exclusively: bool = False,
        allow_bootstrap: bool = True,
        bootstrap_stacks: Mapping[str, Mapping[str, str]] | None = None,
        expected_stack_ids: Mapping[str, str | None] | None = None,
        prepared_change_sets: PreparedChangeSetAuthority | None = None,
        authorize_stack: StackAuthorizationCallback | None = None,
        strict_deployment_token: str | None = None,
        on_change_set_prepared: ChangeSetPreparedCallback | None = None,
        on_ecr_repository_created: EcrRepositoryCreatedCallback | None = None,
    ) -> bool:
        """Deploy CDK stacks.

        Args:
            stack_name: Name of the stack to deploy
            require_approval: Whether to require approval for changes
            all_stacks: Deploy all stacks
            outputs_file: File to write outputs to
            parameters: CDK parameters
            tags: Tags to apply to stacks
            progress: Progress display type
            output_dir: Custom CDK output directory (for parallel deployments)
            exclusively: Pass ``--exclusively`` to CDK so only the named
                stack is evaluated, not its transitive dependencies. Used by
                ``deploy_orchestrated`` once earlier phases have already
                deployed the globals — re-synthesizing them every phase
                forces custom resources (notably KubectlApplyManifests)
                to re-run each time, adding minutes per phase for no
                actual change.

        Once a regional stack's deploy has succeeded (after the reconciliation
        with CloudFormation, on the ``cdk deploy`` and the strict change-set
        path alike), the project's ECR repositories in its Region that have
        no lifecycle policy get the default one
        (:meth:`_put_missing_lifecycle_policies`). The stack's repository
        creation template, which gives the replicas ECR creates from then on
        the policy, exists by that time, so no replica falls between the two.
        A deploy that fails, raises or is cancelled skips the step; the next
        successful deploy does it. The step only prints warnings: it never
        changes what this returns or raises.

        Raises:
            AssetPermissionError: before anything is copied, packaged or
                uploaded, when a deployable source is owner-only.
        """
        # A destroy never runs this check itself: a teardown must not depend on
        # the checkout's modes. The monitoring detach a keep-control-plane
        # teardown starts with is a deploy, though, and uploads assets, so it
        # does.
        self.ensure_asset_sources_readable()
        # A deploy that can reach the global stack (CDK adds a stack's
        # dependencies unless --exclusively) must not delete or overwrite ECR
        # replication rules GCO did not create; see cli/ecr_replication.py.
        if (
            all_stacks
            or not exclusively
            or stack_name in (None, f"{self.config.project_name}-global")
        ):
            refusal = self._ecr_replication_deploy_preflight()
            if refusal is not None:
                from cli.ecr_replication import ReplicationConflictError

                raise ReplicationConflictError(refusal)
        # A Region whose API Gateway refuses the APIs' TLS security policy stops
        # the deploy here, before any stack changes (cli/stacks/api_tls.py).
        self.check_api_tls_policies(
            self.api_tls_targets(stack_name, all_stacks=all_stacks, exclusively=exclusively)
        )
        # Synchronize canonical checked-in copies first, then source-check and
        # atomically publish only stale generated assets. A deploy must never
        # destructively rebuild a fresh tree while another CDK process may be
        # fingerprinting it.
        self._sync_lambda_sources()
        self._ensure_lambda_build()

        strict_deployment = (
            strict_deployment_token is not None or on_change_set_prepared is not None
        )
        expected_stack_id: str | None = None
        prepared_change_set_records: Mapping[str, Mapping[str, str]] = {}
        change_set_name: str | None = None
        if strict_deployment:
            expected_stack_id, prepared_change_set_records, change_set_name = (
                self._strict_deployment_authority(
                    stack_name,
                    all_stacks=all_stacks,
                    allow_bootstrap=allow_bootstrap,
                    expected_stack_ids=expected_stack_ids,
                    prepared_change_sets=prepared_change_sets,
                    authorize_stack=authorize_stack,
                    strict_deployment_token=strict_deployment_token,
                    on_change_set_prepared=on_change_set_prepared,
                )
            )

        # Validate bootstrap identity before any AWS mutation. In strict mode
        # this also revalidates the expected stack ARN (or authoritative
        # absence) before image mirroring or change-set preparation.
        if stack_name:
            region = self._get_deploy_region(stack_name)
            if not region:
                raise RuntimeError(f"Could not resolve deploy Region for {stack_name}")
            if allow_bootstrap:
                if not self.ensure_bootstrapped(region):
                    raise RuntimeError(
                        f"Region {region} could not be bootstrapped. "
                        "Run 'gco stacks bootstrap --region "
                        f"{region}' manually to diagnose."
                    )
            else:
                expected_bootstrap = (bootstrap_stacks or {}).get(region)
                if expected_bootstrap is None:
                    raise RuntimeError(
                        f"Strict deployment lacks a checkpointed CDKToolkit identity for {region}"
                    )
                self._validate_bootstrap_stack(region, expected_bootstrap)
            if strict_deployment:
                target = self._describe_stack_target(
                    stack_name,
                    expected_stack_id=expected_stack_id,
                    require_expected_identity=True,
                )
                if expected_stack_id is not None and target is None:
                    raise RuntimeError(
                        f"Checkpointed stack {expected_stack_id} is absent; refusing recreation"
                    )
                assert change_set_name is not None
                self._preflight_strict_change_set(
                    stack_name=stack_name,
                    change_set_name=change_set_name,
                    expected_stack_id=expected_stack_id,
                    prepared_change_sets=prepared_change_set_records,
                )

        # Name-based stuck-stack recovery is intentionally disabled for strict
        # deployments. A prepared change set must establish CREATE-vs-UPDATE
        # authority without deleting or adopting anything by name.
        if stack_name and not strict_deployment:
            self._check_and_fix_stuck_stack(
                stack_name,
                expected_stack_id=(expected_stack_ids or {}).get(stack_name),
                authorize_stack=authorize_stack,
                strict_ownership=not allow_bootstrap,
            )

        # Ensure container runtime is available for building images
        runtime = _detect_container_runtime()
        if not runtime:
            from cli._container_runtime import container_runtime_error_message

            raise RuntimeError(container_runtime_error_message())

        # Mirror third-party images into ECR only after strict bootstrap and
        # target checks. Repository creation acknowledgements are persisted
        # synchronously by the live-validation callback before any image copy.
        self._mirror_images_if_enabled(
            stack_name=stack_name,
            all_stacks=all_stacks,
            repository_tags=tags,
            on_repository_created=on_ecr_repository_created,
        )

        cmd = self._deploy_command(
            stack_name,
            all_stacks=all_stacks,
            exclusively=exclusively,
            strict_deployment=strict_deployment,
            change_set_name=change_set_name,
            require_approval=require_approval,
            outputs_file=outputs_file,
            parameters=parameters,
            tags=tags,
            progress=progress,
            output_dir=output_dir,
        )

        # Set CDK_DOCKER env var if not already set
        env = {"CDK_DOCKER": runtime} if not os.environ.get("CDK_DOCKER") else None

        # Per-stack wall-clock cap so a wedged ``cdk deploy`` (e.g. an
        # IAM eventual-consistency wait that never completes) can't block
        # the orchestrator forever. Default 60 minutes — long enough for
        # a fresh EKS cluster cold start. Override via
        # GCO_CDK_DEPLOY_TIMEOUT_SECONDS.
        timeout_s = float(os.environ.get("GCO_CDK_DEPLOY_TIMEOUT_SECONDS", "3600"))

        # Timestamp (UTC) marking the start of this deploy attempt. The failure
        # reconciliation below uses it to tell a *fresh* CloudFormation
        # completion (cdk's client-side polling gave up just after CFN finished
        # — a real success) apart from a *stale* terminal state left by a
        # previous deploy (cdk failed before touching CloudFormation — a real
        # failure that must not be masked).
        deploy_start = datetime.now(UTC)

        try:
            result = self._run_cdk(cmd, env=env, timeout=timeout_s, prepare_assets=False)
            success = result.returncode == 0
        except subprocess.TimeoutExpired:
            print(
                f"  cdk deploy timed out after {timeout_s}s for "
                f"{stack_name or 'all stacks'}; verifying CloudFormation state..."
            )
            success = False

        if self._cdk_cancel_event.is_set():
            raise RuntimeError("CDK deployment cancelled before AWS-side reconciliation")

        if strict_deployment:
            assert stack_name is not None
            assert change_set_name is not None
            assert on_change_set_prepared is not None
            try:
                success = self._execute_prepared_change_set(
                    stack_name=stack_name,
                    change_set_name=change_set_name,
                    expected_stack_id=expected_stack_id,
                    expected_tags=tags,
                    prepared_change_sets=prepared_change_set_records,
                    preparation_succeeded=success,
                    authorize_stack=authorize_stack,
                    on_change_set_prepared=on_change_set_prepared,
                    allow_noop=success,
                    timeout=timeout_s,
                )
            except Exception:
                self._diagnose_deploy_failure(stack_name)
                raise
            if success:
                # The change set has run, so a regional stack's repository
                # creation template exists (see the docstring).
                self._put_missing_lifecycle_policies(stack_name, all_stacks)
            else:
                self._diagnose_deploy_failure(stack_name)

            if success and _is_analytics_stack(stack_name, project_name=self.config.project_name):
                api_gateway_stack = f"{self.config.project_name}-api-gateway"
                print(f"  Updating {api_gateway_stack} with analytics routes...")
                success = self.deploy(
                    stack_name=api_gateway_stack,
                    require_approval=require_approval,
                    outputs_file=outputs_file,
                    parameters=parameters,
                    tags=tags,
                    progress=progress,
                    exclusively=True,
                    allow_bootstrap=allow_bootstrap,
                    bootstrap_stacks=bootstrap_stacks,
                    expected_stack_ids=expected_stack_ids,
                    prepared_change_sets=prepared_change_sets,
                    authorize_stack=authorize_stack,
                    strict_deployment_token=(f"{strict_deployment_token}-analytics-routes"),
                    on_change_set_prepared=on_change_set_prepared,
                    on_ecr_repository_created=on_ecr_repository_created,
                )
            return success

        # Reconcile a cdk failure/timeout against CloudFormation: a non-zero
        # exit does not always mean the deploy failed.
        if stack_name and not all_stacks and not success:
            success = self._reconcile_failed_deploy(stack_name, deploy_start)

        # Conversely, when cdk reports success, confirm CloudFormation actually
        # landed in a terminal success state. A zero cdk exit can still mask a
        # stack that silently rolled back (e.g. UPDATE_ROLLBACK_COMPLETE) or is
        # otherwise not in a healthy COMPLETE state — verifying the AWS-side
        # truth keeps deploy() from reporting a rolled-back stack as deployed.
        # A None status (lookup failed / transient) leaves cdk's verdict intact;
        # we only override on a *known* non-success state. No-op deploys stay in
        # CREATE_COMPLETE/UPDATE_COMPLETE, so this never false-fails them — we
        # deliberately don't require LastUpdatedTime to advance.
        if success and stack_name and not all_stacks:
            cfn_status = self._get_stack_status(stack_name)
            if cfn_status is not None and cfn_status not in (
                "CREATE_COMPLETE",
                "UPDATE_COMPLETE",
            ):
                print(
                    f"  cdk reported success but {stack_name} is in {cfn_status} "
                    f"in CloudFormation — treating as a failed deploy."
                )
                success = False

        if not success and stack_name:
            self._diagnose_deploy_failure(stack_name)

        if success:
            # The stack is deployed, so a regional stack's repository creation
            # template exists (see the docstring).
            self._put_missing_lifecycle_policies(stack_name, all_stacks)

        # After deploying gco-analytics, automatically redeploy
        # gco-api-gateway to wire in the /studio/* routes (the API gateway
        # imports the Cognito pool ARN and presigned-URL Lambda ARN from
        # the analytics stack).
        if (
            success
            and stack_name
            and not all_stacks
            and _is_analytics_stack(stack_name, project_name=self.config.project_name)
        ):
            api_gateway_stack = f"{self.config.project_name}-api-gateway"
            print(f"  Updating {api_gateway_stack} with analytics routes...")
            success = self.deploy(
                stack_name=api_gateway_stack,
                require_approval=require_approval,
                outputs_file=outputs_file,
                parameters=parameters,
                tags=tags,
                progress=progress,
                exclusively=True,
                allow_bootstrap=allow_bootstrap,
                bootstrap_stacks=bootstrap_stacks,
                expected_stack_ids=expected_stack_ids,
                authorize_stack=authorize_stack,
                on_ecr_repository_created=on_ecr_repository_created,
            )

        return success

    def _strict_deployment_authority(
        self,
        stack_name: str | None,
        *,
        all_stacks: bool,
        allow_bootstrap: bool,
        expected_stack_ids: Mapping[str, str | None] | None,
        prepared_change_sets: PreparedChangeSetAuthority | None,
        authorize_stack: StackAuthorizationCallback | None,
        strict_deployment_token: str | None,
        on_change_set_prepared: ChangeSetPreparedCallback | None,
    ) -> tuple[str | None, Mapping[str, Mapping[str, str]], str]:
        """Check a strict :meth:`deploy`'s arguments and return its change-set authority.

        A strict deployment names exactly one stack, never auto-bootstraps,
        and has a run token, a change-set callback, an exact authorizer, and
        the stack's entries in the target map and the change-set history.

        Returns:
            The stack's expected ID (None for a stack to create), its prepared
            change-set records, and the deterministic change-set name.
        """
        if not stack_name or all_stacks:
            raise RuntimeError("Strict deployment requires exactly one named stack")
        if not strict_deployment_token or on_change_set_prepared is None:
            raise RuntimeError(
                "Strict deployment requires both a run token and a prepared-change-set callback"
            )
        if allow_bootstrap:
            raise RuntimeError("Strict deployment cannot auto-bootstrap a Region")
        if authorize_stack is None:
            raise RuntimeError("Strict deployment requires an exact stack authorizer")
        if expected_stack_ids is None or stack_name not in expected_stack_ids:
            raise RuntimeError(
                f"Strict deployment lacks authoritative target state for {stack_name}"
            )
        expected_stack_id = expected_stack_ids[stack_name]
        if prepared_change_sets is None or stack_name not in prepared_change_sets:
            raise RuntimeError(
                f"Strict deployment lacks prepared change-set history for {stack_name}"
            )
        prepared_change_set_records = prepared_change_sets[stack_name]
        change_set_name = self._strict_change_set_name(
            stack_name,
            strict_deployment_token,
        )
        return expected_stack_id, prepared_change_set_records, change_set_name

    @staticmethod
    def _deploy_command(
        stack_name: str | None,
        *,
        all_stacks: bool,
        exclusively: bool,
        strict_deployment: bool,
        change_set_name: str | None,
        require_approval: bool,
        outputs_file: str | None,
        parameters: dict[str, str] | None,
        tags: dict[str, str] | None,
        progress: str,
        output_dir: str | None,
    ) -> list[str]:
        """Return the ``cdk deploy`` arguments of one :meth:`deploy` call."""
        cmd = ["deploy"]

        if all_stacks:
            cmd.append("--all")
        elif stack_name:
            cmd.append(stack_name)

        # --exclusively tells CDK to deploy *only* the named stack, not its
        # transitive dependencies. deploy_orchestrated sets this once the
        # earlier phases (global, api-gateway) are already in place so that
        # the regional and monitoring phases don't re-synthesize and
        # re-evaluate globals on every pass.
        if exclusively and stack_name and not all_stacks:
            cmd.append("--exclusively")

        if strict_deployment:
            assert change_set_name is not None
            cmd.extend(
                [
                    "--method",
                    "prepare-change-set",
                    "--change-set-name",
                    change_set_name,
                    "--context",
                    f"{_LIVE_VALIDATION_PROVIDER_LOG_CONTEXT}=true",
                ]
            )

        if not require_approval:
            cmd.extend(["--require-approval", "never"])

        if outputs_file:
            cmd.extend(["--outputs-file", outputs_file])

        if parameters:
            for key, value in parameters.items():
                cmd.extend(["--parameters", f"{key}={value}"])

        if tags:
            for key, value in tags.items():
                cmd.extend(["--tags", f"{key}={value}"])

        cmd.extend(["--progress", progress])

        # Use custom output directory for parallel deployments
        if output_dir:
            cmd.extend(["--output", output_dir])

        return cmd

    def _reconcile_failed_deploy(self, stack_name: str, deploy_start: datetime) -> bool:
        """Return whether CloudFormation shows a deploy CDK reported failed as a success.

        cdk's client-side polling can give up (a transient ``read EADDRNOTAVAIL``
        socket error, or our wall-clock timeout) while CloudFormation keeps
        working server-side, so a non-zero exit does not always mean the
        deploy failed. The trick is to reconcile without masking a *real*
        failure by mistaking a stale terminal state for a fresh success:
        ``deploy_start`` is when this attempt began.
        """
        cfn_status = self._get_stack_status(stack_name)
        if cfn_status == "REVIEW_IN_PROGRESS":
            # A change set was created for a new stack and never executed,
            # so CloudFormation is running nothing and the stack stays in
            # this state until it is deleted. Waiting for it to settle
            # would only burn the settle timeout. The next deploy's
            # stuck-stack pre-check deletes the review stack.
            print(
                f"  cdk exited non-zero and {stack_name} is REVIEW_IN_PROGRESS in "
                "CloudFormation: its change set was never executed. Treating as a "
                "failed deploy."
            )
        elif cfn_status is not None and cfn_status.endswith("_IN_PROGRESS"):
            # CloudFormation is still mid-operation — observing that is
            # itself proof it ran an operation for this attempt. Wait for it
            # to settle and accept a terminal COMPLETE as a genuine success.
            print(
                f"  cdk exited non-zero but {stack_name} is {cfn_status} in "
                "CloudFormation; waiting for the operation to settle..."
            )
            settled_status = self._wait_for_stack_settle(stack_name)
            if settled_status in ("CREATE_COMPLETE", "UPDATE_COMPLETE"):
                print(
                    f"  cdk reported a non-zero exit but {stack_name} settled "
                    f"to {settled_status} in CloudFormation — treating as "
                    "success."
                )
                return True
        elif cfn_status in ("CREATE_COMPLETE", "UPDATE_COMPLETE"):
            # The stack is already terminal and CloudFormation is not
            # mid-flight. Two very different situations look identical on
            # status alone; only the stack's last-operation time tells them
            # apart:
            #   * cdk's polling gave up just *after* CloudFormation finished
            #     this attempt's operation — a genuine success whose
            #     last-update time is newer than when we started.
            #   * cdk failed *before* it ever touched CloudFormation (a
            #     synth error, a cloud-assembly schema mismatch, an
            #     asset/image build failure); the stack is merely sitting in
            #     a *previous* deploy's COMPLETE state, whose last-update
            #     time predates this attempt. Masking this is the
            #     false-success bug this guards against.
            last_op = self._get_stack_last_update_time(stack_name)
            if last_op is not None and last_op >= deploy_start:
                print(
                    f"  cdk reported a non-zero exit but {stack_name} shows a "
                    f"fresh {cfn_status} in CloudFormation — treating as "
                    "success."
                )
                return True
            else:
                print(
                    f"  cdk failed and {stack_name} is {cfn_status}, but no "
                    "new CloudFormation operation ran for this attempt — cdk "
                    "failed before touching CloudFormation. Treating as a "
                    "failed deploy."
                )
        return False
