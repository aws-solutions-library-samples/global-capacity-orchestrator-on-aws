"""Reading CloudFormation stack state, and deleting a stack by its stack ID.

``CloudFormationMixin`` resolves a stack name to the exact live stack, never
adopting a same-name replacement of a checkpointed one, reads statuses and
outputs, waits for an operation to settle, and deletes a stack by its ARN with
a heartbeat until CloudFormation confirms it is gone.
"""

from __future__ import annotations

import math
import os
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from botocore.exceptions import ClientError

from .base import StackAuthorizationCallback, logger
from .regions import RegionsMixin

_CLOUDFORMATION_DELETE_TIMEOUT_SECONDS = 7200.0
_CLOUDFORMATION_DELETE_POLL_SECONDS = 15.0
_CLOUDFORMATION_DELETE_HEARTBEAT_SECONDS = 60.0
_CLOUDFORMATION_SETTLE_UNKNOWN_TIMEOUT_SECONDS = 60.0
_CLOUDFORMATION_SETTLE_UNKNOWN_POLL_SECONDS = 5.0


@dataclass
class StackInfo:
    """Information about a CDK stack."""

    name: str
    status: str
    region: str
    created_time: datetime | None = None
    updated_time: datetime | None = None
    outputs: dict[str, str] = field(default_factory=dict)
    tags: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status,
            "region": self.region,
            "created_time": self.created_time.isoformat() if self.created_time else None,
            "updated_time": self.updated_time.isoformat() if self.updated_time else None,
            "outputs": self.outputs,
            "tags": self.tags,
        }


class CloudFormationMixin(RegionsMixin):
    """Read, wait on and delete CloudFormation stacks."""

    @staticmethod
    def _stack_missing(exc: ClientError) -> bool:
        error = exc.response.get("Error", {})
        return bool(
            error.get("Code") == "ValidationError"
            and "does not exist" in str(error.get("Message", "")).lower()
        )

    @staticmethod
    def _change_set_missing(exc: ClientError) -> bool:
        """Return whether CloudFormation authoritatively reports an absent change set."""
        return bool(exc.response.get("Error", {}).get("Code") == "ChangeSetNotFound")

    def _describe_stack_target(
        self,
        stack_name: str,
        *,
        expected_stack_id: str | None = None,
        require_expected_identity: bool = False,
    ) -> tuple[str, Any, dict[str, Any]] | None:
        """Resolve live/absent/tombstone/replacement state without name adoption."""
        import boto3

        region = self._get_destroy_region(stack_name)
        cfn = boto3.client("cloudformation", region_name=region)

        def describe(identifier: str) -> dict[str, Any] | None:
            try:
                response = cfn.describe_stacks(StackName=identifier)
            except ClientError as exc:
                if self._stack_missing(exc):
                    return None
                raise
            stacks = response.get("Stacks", [])
            if len(stacks) != 1:
                raise RuntimeError(f"CloudFormation returned an invalid identity for {stack_name}")
            stack = stacks[0]
            if not isinstance(stack, dict):
                raise RuntimeError(f"CloudFormation returned an invalid identity for {stack_name}")
            stack_id = str(stack.get("StackId") or "")
            if stack.get("StackName") != stack_name or not stack_id:
                raise RuntimeError(f"CloudFormation returned an invalid identity for {stack_name}")
            return stack

        exact = describe(expected_stack_id) if expected_stack_id else None
        if exact is not None and str(exact.get("StackStatus") or "") != "DELETE_COMPLETE":
            if str(exact.get("StackId") or "") != expected_stack_id:
                raise RuntimeError(f"Stack identity changed for {region}:{stack_name}")
            return region, cfn, exact

        by_name = describe(stack_name)
        if by_name is None or str(by_name.get("StackStatus") or "") == "DELETE_COMPLETE":
            return None
        actual_id = str(by_name.get("StackId") or "")
        if expected_stack_id is not None and actual_id != expected_stack_id:
            raise RuntimeError(
                f"Checkpointed stack {expected_stack_id} is absent or deleted but same-name "
                f"replacement {actual_id} exists; refusing adoption"
            )
        if expected_stack_id is None and require_expected_identity:
            raise RuntimeError(
                f"Refusing name-authorized access to uncheckpointed stack "
                f"{region}:{stack_name} ({actual_id})"
            )
        return region, cfn, by_name

    def _stack_exists_in_cloudformation(
        self,
        stack_name: str,
        expected_stack_id: str | None = None,
        *,
        require_expected_identity: bool = False,
    ) -> bool:
        """Return whether the exact live target exists, rejecting replacements."""
        target = self._describe_stack_target(
            stack_name,
            expected_stack_id=expected_stack_id,
            require_expected_identity=require_expected_identity,
        )
        return target is not None

    def _get_stack_status(
        self,
        stack_name: str,
        stack_identifier: str | None = None,
    ) -> str | None:
        """Return the live CloudFormation status of ``stack_name`` or None.

        Used by ``deploy()`` to reconcile against AWS-side state when ``cdk
        deploy`` returns a non-zero exit code or times out — if the stack
        actually finished CREATE_COMPLETE or UPDATE_COMPLETE on the AWS
        side, the deploy succeeded regardless of what cdk reported.
        Returns None when the stack does not exist or the lookup itself
        fails (network blip, perms, etc.) so callers can treat the
        unknown case as 'cdk's verdict stands'.
        """
        import boto3

        try:
            region = self._get_destroy_region(stack_name)
            cfn = boto3.client("cloudformation", region_name=region)
            resp = cfn.describe_stacks(StackName=stack_identifier or stack_name)
            return str(resp["Stacks"][0]["StackStatus"])
        except Exception:
            return None

    def _get_stack_last_update_time(self, stack_name: str) -> datetime | None:
        """Return the UTC time of ``stack_name``'s most recent CloudFormation
        operation, or None if the stack is absent or the lookup fails.

        Uses ``LastUpdatedTime`` when the stack has been updated at least once,
        falling back to ``CreationTime`` for a stack that has only ever been
        created. ``deploy()`` compares this against the moment the deploy
        attempt started to decide whether a cdk failure/timeout that leaves the
        stack ``*_COMPLETE`` reflects a *fresh* operation (cdk's polling merely
        gave up early — success) or a *stale* one left by a previous deploy
        (cdk failed before touching CloudFormation — a real failure). A None
        return keeps the conservative 'cdk's failure stands' verdict.
        """
        import boto3

        try:
            region = self._get_destroy_region(stack_name)
            cfn = boto3.client("cloudformation", region_name=region)
            resp = cfn.describe_stacks(StackName=stack_name)
            stack = resp["Stacks"][0]
            last_op = stack.get("LastUpdatedTime") or stack.get("CreationTime")
            return last_op if isinstance(last_op, datetime) else None
        except Exception:
            return None

    def _wait_for_stack_settle(
        self,
        stack_name: str,
        timeout: float | None = None,
        stack_identifier: str | None = None,
    ) -> str | None:
        """Poll CloudFormation until a stack settles, retrying transient unknown reads.

        Every ``*_IN_PROGRESS`` status counts as unsettled, REVIEW_IN_PROGRESS
        included: right after ExecuteChangeSet a new stack can still read
        REVIEW_IN_PROGRESS before CREATE_IN_PROGRESS. A caller that has not just
        executed a change set must not wait on REVIEW_IN_PROGRESS, which never
        settles on its own (see the reconciliation in :meth:`deploy`).
        """
        import time

        if timeout is None:
            timeout = float(os.environ.get("GCO_CDK_SETTLE_TIMEOUT_SECONDS", "1200"))
        deadline = time.monotonic() + timeout
        unknown_started: float | None = None
        status = self._get_stack_status(stack_name, stack_identifier)
        while True:
            now = time.monotonic()
            if self._cdk_cancel_event.is_set():
                return status
            if status is None:
                if unknown_started is None:
                    unknown_started = now
                unknown_deadline = min(
                    deadline,
                    unknown_started + _CLOUDFORMATION_SETTLE_UNKNOWN_TIMEOUT_SECONDS,
                )
                if now >= unknown_deadline:
                    return None
                time.sleep(
                    min(
                        _CLOUDFORMATION_SETTLE_UNKNOWN_POLL_SECONDS,
                        unknown_deadline - now,
                    )
                )
                status = self._get_stack_status(stack_name, stack_identifier)
                continue
            unknown_started = None
            if not status.endswith("_IN_PROGRESS") or now >= deadline:
                return status
            time.sleep(min(15.0, deadline - now))
            status = self._get_stack_status(stack_name, stack_identifier)

    def _get_latest_stack_event(
        self,
        stack_name: str,
        stack_identifier: str | None = None,
    ) -> dict[str, Any] | None:
        """Return the newest CloudFormation event for delete heartbeats."""
        import boto3

        try:
            region = self._get_destroy_region(stack_name)
            cfn = boto3.client("cloudformation", region_name=region)
            events = cfn.describe_stack_events(StackName=stack_identifier or stack_name).get(
                "StackEvents", []
            )
            return events[0] if events else None
        except Exception:
            logger.debug("Could not read delete events for %s", stack_name, exc_info=True)
            return None

    def _print_stack_delete_heartbeat(
        self,
        stack_name: str,
        status: str | None,
        stack_identifier: str | None = None,
    ) -> None:
        """Print the latest AWS-side state while a long delete converges."""
        event = self._get_latest_stack_event(stack_name, stack_identifier)
        if not event:
            print(f"  {stack_name}: CloudFormation status {status or 'unknown'}")
            return

        timestamp = event.get("Timestamp")
        timestamp_text = (
            timestamp.isoformat() if isinstance(timestamp, datetime) else str(timestamp or "")
        )
        logical_id = str(event.get("LogicalResourceId") or stack_name)
        resource_status = str(event.get("ResourceStatus") or status or "unknown")
        reason = " ".join(str(event.get("ResourceStatusReason") or "").split())
        if len(reason) > 400:
            reason = reason[:397] + "..."
        suffix = f" — {reason}" if reason else ""
        print(
            f"  {stack_name}: {status or 'unknown'}; latest event "
            f"{timestamp_text} {logical_id} {resource_status}{suffix}"
        )

    def _wait_for_stack_delete_convergence(
        self,
        stack_name: str,
        *,
        timeout: float | None = None,
        poll_interval: float = _CLOUDFORMATION_DELETE_POLL_SECONDS,
        heartbeat_interval: float = _CLOUDFORMATION_DELETE_HEARTBEAT_SECONDS,
        initial_status: str = "DELETE_IN_PROGRESS",
        expected_stack_id: str | None = None,
        require_expected_identity: bool = False,
    ) -> bool:
        """Wait for an AWS-side stack delete to finish without trusting CDK polling.

        The caller must already have evidence that a delete operation started.
        Transient status-read failures are tolerated after that proof, but a
        terminal ``DELETE_FAILED`` or the overall deadline fails closed.
        """
        if timeout is None:
            try:
                timeout = float(
                    os.environ.get(
                        "GCO_CLOUDFORMATION_DELETE_TIMEOUT_SECONDS",
                        str(_CLOUDFORMATION_DELETE_TIMEOUT_SECONDS),
                    )
                )
            except ValueError:
                timeout = _CLOUDFORMATION_DELETE_TIMEOUT_SECONDS
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("CloudFormation delete timeout must be positive and finite")
        if (
            not math.isfinite(poll_interval)
            or not math.isfinite(heartbeat_interval)
            or poll_interval <= 0
            or heartbeat_interval <= 0
        ):
            raise ValueError("CloudFormation delete polling intervals must be positive and finite")

        deadline = time.monotonic() + timeout
        next_heartbeat = time.monotonic()
        status: str | None = initial_status
        last_printed_status: str | None = None

        while True:
            if self._cdk_cancel_event.is_set():
                logger.warning("CloudFormation delete wait cancelled for %s", stack_name)
                return False
            try:
                if not self._stack_exists_in_cloudformation(
                    stack_name,
                    expected_stack_id=expected_stack_id,
                    require_expected_identity=require_expected_identity,
                ):
                    print(f"  {stack_name} is absent from CloudFormation.")
                    return True
            except RuntimeError:
                raise
            except Exception:
                logger.debug(
                    "CloudFormation presence check failed for %s",
                    stack_name,
                    exc_info=True,
                )

            now = time.monotonic()
            if status == "DELETE_COMPLETE":
                return True
            if status == "DELETE_FAILED":
                self._print_stack_delete_heartbeat(
                    stack_name,
                    status,
                    expected_stack_id,
                )
                return False
            if status not in (None, "DELETE_IN_PROGRESS"):
                self._print_stack_delete_heartbeat(
                    stack_name,
                    status,
                    expected_stack_id,
                )
                print(
                    f"  {stack_name} left DELETE_IN_PROGRESS without being deleted; "
                    "refusing to continue teardown."
                )
                return False
            if now >= deadline:
                self._print_stack_delete_heartbeat(
                    stack_name,
                    status,
                    expected_stack_id,
                )
                print(
                    f"  Timed out after {timeout:.0f}s waiting for {stack_name} "
                    "to disappear from CloudFormation."
                )
                return False
            if status != last_printed_status or now >= next_heartbeat:
                self._print_stack_delete_heartbeat(
                    stack_name,
                    status,
                    expected_stack_id,
                )
                last_printed_status = status
                next_heartbeat = now + heartbeat_interval

            time.sleep(min(poll_interval, max(0.0, deadline - now)))
            status = self._get_stack_status(stack_name, expected_stack_id)

    def _cloudformation_delete_stack(
        self,
        stack_name: str,
        *,
        expected_stack_id: str | None = None,
        authorize_stack: StackAuthorizationCallback | None = None,
        require_expected_identity: bool = False,
    ) -> bool:
        """Delete an immediately revalidated stack by immutable ARN."""
        if self._cdk_cancel_event.is_set():
            raise RuntimeError(f"CloudFormation deletion cancelled before {stack_name}")
        target = self._describe_stack_target(
            stack_name,
            expected_stack_id=expected_stack_id,
            require_expected_identity=require_expected_identity,
        )
        if target is None:
            return True
        region, cfn, stack = target
        stack_id = str(stack["StackId"])
        status = str(stack.get("StackStatus") or "")
        if authorize_stack is not None:
            authorize_stack(stack_name, region, stack_id)
        if status == "DELETE_IN_PROGRESS":
            return self._wait_for_stack_delete_convergence(
                stack_name,
                initial_status=status,
                expected_stack_id=stack_id,
                require_expected_identity=require_expected_identity,
            )
        try:
            cfn.delete_stack(StackName=stack_id)
        except Exception as exc:
            # The caller's teardown barrier stops on this; say why.
            if isinstance(exc, ClientError):
                error = exc.response.get("Error", {})
                reason = f"{error.get('Code') or 'ClientError'}: {error.get('Message') or exc}"
            else:
                reason = f"{type(exc).__name__}: {exc}"
            print(f"  CloudFormation did not delete {stack_name}: {reason}")
            logger.debug("Direct CloudFormation delete failed for %s", stack_id, exc_info=True)
            return False
        return self._wait_for_stack_delete_convergence(
            stack_name,
            expected_stack_id=stack_id,
            require_expected_identity=require_expected_identity,
        )

    def get_outputs(self, stack_name: str, region: str) -> dict[str, str]:
        """Get stack outputs from CloudFormation."""
        import boto3

        cf = boto3.client("cloudformation", region_name=region)
        try:
            response = cf.describe_stacks(StackName=stack_name)
            if response["Stacks"]:
                stack = response["Stacks"][0]
                outputs: dict[str, str] = {}
                for output in stack.get("Outputs", []):
                    outputs[str(output["OutputKey"])] = str(output["OutputValue"])
                return outputs
        except Exception as e:
            logger.debug("Failed to get outputs for %s in %s: %s", stack_name, region, e)
        return {}

    def get_stack_status(self, stack_name: str, region: str) -> StackInfo | None:
        """Get detailed stack status from CloudFormation.

        Returns None only when CloudFormation reports that the stack does not
        exist. Every other failure (access denied, throttling, missing
        credentials, the network) raises, so a caller never mistakes a read
        it could not make for an absent stack.
        """
        import boto3

        cf = boto3.client("cloudformation", region_name=region)
        try:
            response = cf.describe_stacks(StackName=stack_name)
        except ClientError as e:
            if self._stack_missing(e):
                return None
            raise
        if response["Stacks"]:
            stack = response["Stacks"][0]
            return StackInfo(
                name=stack["StackName"],
                status=stack["StackStatus"],
                region=region,
                created_time=stack.get("CreationTime"),
                updated_time=stack.get("LastUpdatedTime"),
                outputs={o["OutputKey"]: o["OutputValue"] for o in stack.get("Outputs", [])},
                tags={t["Key"]: t["Value"] for t in stack.get("Tags", [])},
            )
        return None
