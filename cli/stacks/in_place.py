"""Updating one stack in place through a change set that is read before it runs.

``gco upgrade --in-place`` updates every stack in deploy-all order and tears
nothing down. For each stack, :meth:`InPlaceUpdateMixin.prepare_in_place_change_set`
has CDK prepare a change set without executing it (``cdk deploy <stack>
--exclusively --method prepare-change-set``, with a deterministic change-set
name) and describes it: every page of its changes, and the change sets of its
nested stacks. The caller judges the changes (:mod:`cli.stacks.change_safety`)
and then executes the change set (:meth:`InPlaceUpdateMixin.execute_in_place_change_set`)
or deletes it (:meth:`InPlaceUpdateMixin.discard_in_place_change_set`).

Before CDK runs, a stack gets the checks :meth:`cli.stacks.StackManager.deploy`
makes (readable sources, the ECR replication fence, the API Gateway TLS policy,
the generated Lambda assets, the Region's bootstrap, the container runtime and
the image mirror), except one: nothing here deletes a stack, so a stack
CloudFormation cannot update from its status is the caller's to stop on
(:data:`IN_PLACE_UPDATABLE_STATUSES`), not one to delete and recreate. The
strict change-set path of :mod:`cli.stacks.change_sets` is not used: it needs
the live validation harness's checkpointed identities and changes the
templates it synthesizes.
"""

from __future__ import annotations

import os
import subprocess
import time
from dataclasses import dataclass, field
from typing import Any

from botocore.exceptions import ClientError

from . import deploy as _deploy
from .base import logger
from .change_safety import NESTED_STACK_TYPE
from .deploy import DeployMixin

#: Stack statuses CloudFormation starts an update from. A stack in any other
#: status (a failed rollback, an operation in progress, a failed delete) is
#: not updated in place: the caller stops and says why.
IN_PLACE_UPDATABLE_STATUSES = frozenset(
    {
        "CREATE_COMPLETE",
        "UPDATE_COMPLETE",
        "UPDATE_ROLLBACK_COMPLETE",
        "IMPORT_COMPLETE",
        "IMPORT_ROLLBACK_COMPLETE",
    }
)

#: A stack that does not exist yet, or holds only a change set nobody executed
#: (it has no resources): the upgrade creates it.
IN_PLACE_CREATABLE_STATUSES = frozenset({"REVIEW_IN_PROGRESS"})

#: Statuses an executed change set leaves a stack in when it succeeded.
_EXECUTED_STATUSES = frozenset({"CREATE_COMPLETE", "UPDATE_COMPLETE"})

#: Change-set execution statuses that mean the execution has not finished.
_EXECUTION_PENDING = frozenset({"AVAILABLE", "EXECUTE_IN_PROGRESS"})

#: Seconds between reads while a stack reads settled before its change set does.
_EXECUTION_POLL_SECONDS = 10.0

#: A new stack's change set can stay invisible for a moment after CDK returns
#: (as in :mod:`cli.stacks.change_sets`): read it again this many times, this
#: many seconds apart.
_CREATE_VISIBILITY_ATTEMPTS = 15
_CREATE_VISIBILITY_RETRY_SECONDS = 2.0

#: Statuses of a change set that is being, or has been, deleted: as good as absent.
_DELETED_STATUSES = frozenset({"DELETE_PENDING", "DELETE_IN_PROGRESS", "DELETE_COMPLETE"})

#: CloudFormation's ``StatusReason`` for a change set with nothing to change.
_EMPTY_CHANGE_SET_REASONS = (
    "submitted information didn't contain changes",
    "no updates are to be performed",
)


@dataclass
class PreparedChangeSet:
    """A change set CDK prepared for one stack, described with all its changes."""

    stack_name: str
    region: str
    change_set_name: str
    #: The change set's ARN; empty when CDK created none, because nothing changed.
    change_set_id: str = ""
    stack_id: str = ""
    status: str = ""
    status_reason: str = ""
    execution_status: str = ""
    #: Every page of ``Changes``.
    changes: list[Any] = field(default_factory=list)
    #: The changes of each nested stack's change set, by its ID.
    nested: dict[str, list[Any]] = field(default_factory=dict)
    #: Whether CDK finished preparing it (exited 0, within its timeout).
    prepared_by_cdk: bool = True

    @property
    def empty(self) -> bool:
        """Whether there is nothing to change: no change set, or an empty one."""
        if not self.change_set_id or self.status in _DELETED_STATUSES:
            return True
        reason = " ".join(self.status_reason.split()).lower()
        return self.status == "FAILED" and any(text in reason for text in _EMPTY_CHANGE_SET_REASONS)

    @property
    def failure(self) -> str | None:
        """Why the change set must not be executed, or ``None`` when it can be (or is empty).

        A change set CDK did not finish preparing is never executed, even one
        CloudFormation reports ready.
        """
        if self.empty:
            return None
        state = f"{self.status or 'unknown'}/{self.execution_status or 'unknown'}"
        ready = self.status == "CREATE_COMPLETE" and self.execution_status == "AVAILABLE"
        if ready and self.prepared_by_cdk:
            return None
        if ready:
            return f"CDK stopped before it finished preparing the change set (it is {state})"
        reason = " ".join(self.status_reason.split())
        return f"CloudFormation could not prepare the change set: it is {state}" + (
            f" ({reason})" if reason else ""
        )


class InPlaceUpdateMixin(DeployMixin):
    """Prepare, read, execute and delete the change set of one stack."""

    def in_place_stack_status(self, stack_name: str) -> str | None:
        """The stack's CloudFormation status, or ``None`` when it does not exist.

        A read that fails for any other reason raises, so an unreadable stack
        is never taken for an absent one.
        """
        region = self._get_deploy_region(stack_name)
        if not region:
            raise RuntimeError(f"Could not resolve deploy Region for {stack_name}")
        info = self.get_stack_status(stack_name, region)
        return None if info is None else info.status

    def in_place_change_set_name(self, stack_name: str, token: str) -> str:
        """The deterministic change-set name for ``stack_name`` in the run ``token`` names.

        CDK deletes a change set of the same name before it prepares a new one,
        so a rerun replaces what an interrupted run left behind.
        """
        return self._strict_change_set_name(stack_name, token)

    def prepare_in_place_change_set(
        self,
        stack_name: str,
        *,
        change_set_name: str,
        preview: bool = False,
        creates_stack: bool = False,
    ) -> PreparedChangeSet:
        """Have CDK prepare ``stack_name``'s change set without executing it, then describe it.

        ``preview`` prepares one that only gets judged and deleted: it skips
        the steps that change something outside the change set, which are
        the Region's bootstrap, the image mirror, the API Gateway TLS policy
        probe (it can create a REST API) and the ECR replication fence. CDK
        still builds and uploads the stack's assets, as for a deploy.

        ``creates_stack`` says the stack does not exist yet. CDK then always
        creates a change set, and one CloudFormation does not show yet is read
        again for up to half a minute instead of being taken for "no changes".

        A change set left under ``change_set_name`` by an earlier run is deleted
        before CDK runs, so the one described afterwards is this run's.

        Raises:
            RuntimeError: CDK failed and left no change set to explain why, a
                new stack's change set never became visible, or the run was
                cancelled.
        """
        import boto3

        self.ensure_asset_sources_readable()
        if not preview:
            self._check_before_in_place_update(stack_name)
        self._sync_lambda_sources()
        self._ensure_lambda_build()
        region = self._get_deploy_region(stack_name)
        if not region:
            raise RuntimeError(f"Could not resolve deploy Region for {stack_name}")
        if not preview and not self.ensure_bootstrapped(region):
            raise RuntimeError(
                f"Region {region} could not be bootstrapped. Run 'gco stacks bootstrap "
                f"--region {region}' manually to diagnose."
            )
        runtime = _deploy._detect_container_runtime()
        if not runtime:
            from cli._container_runtime import container_runtime_error_message

            raise RuntimeError(container_runtime_error_message())
        if not preview:
            self._mirror_images_if_enabled(stack_name=stack_name, all_stacks=False)

        command = self._deploy_command(
            stack_name,
            all_stacks=False,
            exclusively=True,
            strict_deployment=False,
            change_set_name=None,
            require_approval=False,
            outputs_file=None,
            parameters=None,
            tags=None,
            progress="events",
            output_dir=None,
        )
        command += ["--method", "prepare-change-set", "--change-set-name", change_set_name]
        cfn = boto3.client("cloudformation", region_name=region)
        # Whatever carries this name after CDK runs is then this run's.
        self._delete_earlier_change_set(cfn, stack_name, change_set_name)
        env = {"CDK_DOCKER": runtime} if not os.environ.get("CDK_DOCKER") else None
        timeout = float(os.environ.get("GCO_CDK_DEPLOY_TIMEOUT_SECONDS", "3600"))
        try:
            prepared_by_cdk = (
                self._run_cdk(command, env=env, timeout=timeout, prepare_assets=False).returncode
                == 0
            )
        except subprocess.TimeoutExpired:
            prepared_by_cdk = False
        if self._cdk_cancel_event.is_set():
            raise RuntimeError(f"Cancelled while preparing the change set of {stack_name}")

        prepared = self._describe_in_place_change_set(cfn, stack_name, region, change_set_name)
        prepared.prepared_by_cdk = prepared_by_cdk
        if not prepared_by_cdk and prepared.empty:
            raise RuntimeError(
                f"CDK could not prepare a change set for {stack_name}; its output above says why"
            )
        for _attempt in range(_CREATE_VISIBILITY_ATTEMPTS if creates_stack else 0):
            if not prepared.empty:
                break
            time.sleep(_CREATE_VISIBILITY_RETRY_SECONDS)
            prepared = self._describe_in_place_change_set(cfn, stack_name, region, change_set_name)
            prepared.prepared_by_cdk = prepared_by_cdk
        if creates_stack and prepared.empty:
            raise RuntimeError(
                f"CDK reported a change set for the new stack {stack_name}, but CloudFormation "
                f"does not show {change_set_name}"
            )
        return prepared

    def _delete_earlier_change_set(self, cfn: Any, stack_name: str, change_set_name: str) -> None:
        """Delete a change set an earlier run left under ``change_set_name``.

        CDK replaces a same-name change set only when it prepares a new one; when
        it finds nothing to change it leaves an old one in place, which would
        then be read, and could be executed, as this run's.

        Raises:
            RuntimeError: CloudFormation refused, so what CDK prepares next could
                not be told apart from what was there.
        """
        try:
            cfn.delete_change_set(ChangeSetName=change_set_name, StackName=stack_name)
        except ClientError as exc:
            if self._change_set_missing(exc) or self._stack_missing(exc):
                return
            raise RuntimeError(
                f"Could not delete the change set {change_set_name} an earlier run left on "
                f"{stack_name}: {exc}"
            ) from exc

    def _check_before_in_place_update(self, stack_name: str) -> None:
        """The checks a deploy makes before CDK runs that ask AWS about the stack."""
        if stack_name == f"{self.config.project_name}-global":
            refusal = self._ecr_replication_deploy_preflight()
            if refusal is not None:
                from cli.ecr_replication import ReplicationConflictError

                raise ReplicationConflictError(refusal)
        self.check_api_tls_policies(
            self.api_tls_targets(stack_name, all_stacks=False, exclusively=True)
        )

    def _describe_in_place_change_set(
        self, cfn: Any, stack_name: str, region: str, change_set_name: str
    ) -> PreparedChangeSet:
        """Describe the named change set, every page, and its nested stacks' change sets.

        No change set (CDK found nothing to change and created none) comes back
        with an empty ``change_set_id``.
        """
        prepared = PreparedChangeSet(
            stack_name=stack_name, region=region, change_set_name=change_set_name
        )
        try:
            first = cfn.describe_change_set(ChangeSetName=change_set_name, StackName=stack_name)
        except ClientError as exc:
            if self._change_set_missing(exc) or self._stack_missing(exc):
                return prepared
            raise
        prepared.change_set_id = str(first.get("ChangeSetId") or "")
        prepared.stack_id = str(first.get("StackId") or "")
        prepared.status = str(first.get("Status") or "")
        prepared.status_reason = str(first.get("StatusReason") or "")
        prepared.execution_status = str(first.get("ExecutionStatus") or "")
        prepared.changes = self._change_set_pages(cfn, first, prepared.change_set_id)
        pending = list(prepared.changes)
        while pending:
            change = pending.pop(0)
            resource = change.get("ResourceChange") if isinstance(change, dict) else None
            if not isinstance(resource, dict) or resource.get("ResourceType") != NESTED_STACK_TYPE:
                continue
            nested_id = str(resource.get("ChangeSetId") or "")
            if not nested_id or nested_id in prepared.nested:
                continue
            page = cfn.describe_change_set(ChangeSetName=nested_id)
            prepared.nested[nested_id] = self._change_set_pages(cfn, page, nested_id)
            pending.extend(prepared.nested[nested_id])
        return prepared

    @staticmethod
    def _change_set_pages(cfn: Any, first: dict[str, Any], change_set_id: str) -> list[Any]:
        """The ``Changes`` of ``first`` and of every page after it."""
        changes = list(first.get("Changes") or [])
        token = first.get("NextToken")
        while token:
            page = cfn.describe_change_set(ChangeSetName=change_set_id, NextToken=token)
            changes.extend(page.get("Changes") or [])
            token = page.get("NextToken")
        return changes

    def execute_in_place_change_set(self, prepared: PreparedChangeSet) -> str | None:
        """Execute a prepared change set and wait for its stack to settle.

        Returns the status the stack settled in (``None`` when it could not be
        read). On ``CREATE_COMPLETE`` or ``UPDATE_COMPLETE`` the project's ECR
        repositories in the stack's Region get the default lifecycle policy, as
        after a deploy; on any other status the stack's failure events are
        printed.
        """
        import boto3

        if self._cdk_cancel_event.is_set():
            raise RuntimeError(
                f"Cancelled before executing the change set of {prepared.stack_name}"
            )
        cfn = boto3.client("cloudformation", region_name=prepared.region)
        cfn.execute_change_set(ChangeSetName=prepared.change_set_id)
        timeout = float(os.environ.get("GCO_CDK_DEPLOY_TIMEOUT_SECONDS", "3600"))
        settled = self._wait_for_in_place_execution(cfn, prepared, timeout)
        if settled in _EXECUTED_STATUSES:
            self._put_missing_lifecycle_policies(prepared.stack_name, False)
        else:
            logger.error(
                "Change set %s of %s settled as %s",
                prepared.change_set_id,
                prepared.stack_name,
                settled or "unknown",
            )
            self._diagnose_deploy_failure(prepared.stack_name)
        return settled

    def _wait_for_in_place_execution(
        self, cfn: Any, prepared: PreparedChangeSet, timeout: float
    ) -> str | None:
        """Wait until the stack settles and its change set says the execution finished.

        A stack reads ``UPDATE_COMPLETE`` before an execution starts as well as
        after it ends, so a settled status counts only once the change set no
        longer reads ``AVAILABLE`` or ``EXECUTE_IN_PROGRESS`` (or cannot be read).
        """
        deadline = time.monotonic() + timeout
        while True:
            settled = self._wait_for_stack_settle(
                prepared.stack_name,
                timeout=max(0.0, deadline - time.monotonic()),
                stack_identifier=prepared.stack_id or None,
            )
            if settled not in _EXECUTED_STATUSES or not self._execution_pending(cfn, prepared):
                return settled
            if time.monotonic() >= deadline or self._cdk_cancel_event.is_set():
                return None
            time.sleep(_EXECUTION_POLL_SECONDS)

    @staticmethod
    def _execution_pending(cfn: Any, prepared: PreparedChangeSet) -> bool:
        """Whether the change set says its execution has not finished."""
        try:
            described = cfn.describe_change_set(ChangeSetName=prepared.change_set_id)
        except Exception:
            logger.debug("Could not read change set %s", prepared.change_set_id, exc_info=True)
            return False
        return str(described.get("ExecutionStatus") or "") in _EXECUTION_PENDING

    def discard_in_place_change_set(self, prepared: PreparedChangeSet) -> str | None:
        """Delete a prepared change set that is not going to run.

        Returns a warning when CloudFormation refused, and ``None`` otherwise
        (also when there was no change set). A change set changes nothing
        until it is executed, so one left behind is harmless, and the next
        prepare under the same name replaces it.
        """
        import boto3

        if not prepared.change_set_id:
            return None
        cfn = boto3.client("cloudformation", region_name=prepared.region)
        try:
            cfn.delete_change_set(ChangeSetName=prepared.change_set_id)
        except Exception as exc:
            return (
                f"Could not delete the change set {prepared.change_set_name} of "
                f"{prepared.stack_name} ({exc}); it changes nothing unless executed, and "
                "you can delete it in the CloudFormation console."
            )
        return None
