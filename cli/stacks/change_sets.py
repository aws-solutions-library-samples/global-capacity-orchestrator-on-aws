"""Strict deployments through prepared change sets.

A strict deployment (the live release validation harness) never lets CDK
create or update a stack directly. CDK prepares a change set with a
deterministic name; ``_execute_prepared_change_set`` checks its stack and
change-set ARNs, its type and its tags against the checkpointed state, reports
it through the caller's callback, and only then executes it.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Mapping
from typing import Any

from botocore.exceptions import ClientError

from .base import ChangeSetPreparedCallback, StackAuthorizationCallback, logger
from .bootstrap import _BOOTSTRAP_HEALTHY_STATUSES
from .cloudformation import CloudFormationMixin

# <pyflowchart-code-diagram> BEGIN - auto-inserted, do not edit
# Flowchart(s) generated from this file:
#   * ``ChangeSetMixin._execute_prepared_change_set`` -> ``diagrams/code_diagrams/cli/stacks/change_sets.ChangeSetMixin__execute_prepared_change_set.html``
#     (PNG: ``diagrams/code_diagrams/cli/stacks/change_sets.ChangeSetMixin__execute_prepared_change_set.png``)
# After changing one of these functions, run ``python diagrams/generate.py --code-only``.
# <pyflowchart-code-diagram> END


# CDK's ``prepare-change-set`` mode can return before a fresh CREATE change set
# is visible through CloudFormation's read path. Poll only that authoritative
# fresh-create absence window; every access, identity, tag, and ownership error
# still fails immediately. Sixteen reads at two-second intervals bound the
# eventual-consistency allowance to 30 seconds after the first attempt.
_STRICT_CHANGE_SET_INSPECTION_ATTEMPTS = 16
_STRICT_CHANGE_SET_INSPECTION_RETRY_SECONDS = 2.0


class ChangeSetMixin(CloudFormationMixin):
    """Preflight, checkpoint and execute strict prepared change sets."""

    @staticmethod
    def _strict_change_set_name(stack_name: str, token: str) -> str:
        """Return one deterministic, run-scoped CloudFormation change-set name."""
        safe_token = "".join(
            character if character.isascii() and character.isalnum() else "-" for character in token
        )
        safe_token = "-".join(part for part in safe_token.split("-") if part)
        digest = hashlib.sha256(f"{token}:{stack_name}".encode()).hexdigest()[:16]
        namespace = "gco"
        max_token_length = 128 - len(namespace) - len(digest) - 2
        safe_token = (safe_token or "live-validation")[:max_token_length]
        return f"{namespace}-{safe_token}-{digest}"

    def _preflight_strict_change_set(
        self,
        *,
        stack_name: str,
        change_set_name: str,
        expected_stack_id: str | None,
        prepared_change_sets: Mapping[str, Mapping[str, str]],
    ) -> None:
        """Reject an existing deterministic change set without checkpoint authority."""
        import boto3

        region = self._get_deploy_region(stack_name)
        if not region:
            raise RuntimeError(f"Could not resolve deploy Region for {stack_name}")
        cfn = boto3.client("cloudformation", region_name=region)
        try:
            change_set = cfn.describe_change_set(
                ChangeSetName=change_set_name,
                StackName=stack_name,
            )
        except ClientError as exc:
            if self._change_set_missing(exc):
                return
            # DescribeChangeSet reports a stack-style ValidationError when both
            # the deterministic change set and its fresh target stack are absent.
            # The target was authoritatively checked immediately above; only an
            # empty create history can safely interpret this as "not prepared".
            if expected_stack_id is None and not prepared_change_sets and self._stack_missing(exc):
                return
            raise RuntimeError(
                f"Could not preflight strict change set {change_set_name} for {stack_name}"
            ) from exc

        change_set_id = str(change_set.get("ChangeSetId") or "")
        observed_change_set_name = str(change_set.get("ChangeSetName") or "")
        stack_id = str(change_set.get("StackId") or "")
        if not change_set_id or not stack_id or observed_change_set_name != change_set_name:
            raise RuntimeError(
                f"Existing strict change set {change_set_name} omitted immutable identities"
            )
        self._validate_strict_change_set_arns(
            stack_name=stack_name,
            change_set_name=change_set_name,
            stack_id=stack_id,
            change_set_id=change_set_id,
            region=region,
        )
        prepared_record = prepared_change_sets.get(change_set_id)
        if prepared_record is None:
            raise RuntimeError(
                f"Existing strict change set {change_set_id} lacks checkpoint authority"
            )
        recorded_change_set_id = str(prepared_record.get("change_set_id") or "")
        recorded_stack_id = str(prepared_record.get("stack_id") or "")
        recorded_type = str(prepared_record.get("change_set_type") or "")
        if (
            expected_stack_id is None
            or stack_id != expected_stack_id
            or recorded_change_set_id != change_set_id
            or recorded_stack_id != stack_id
            or recorded_type not in {"CREATE", "UPDATE"}
        ):
            raise RuntimeError(f"Existing strict change-set authority changed for {stack_name}")

    @staticmethod
    def _validate_strict_change_set_arns(
        *,
        stack_name: str,
        change_set_name: str,
        stack_id: str,
        change_set_id: str,
        region: str,
    ) -> None:
        """Require both prepared identities to be exact, related CloudFormation ARNs."""

        def split_arn(identifier: str, label: str) -> tuple[str, str, str, str]:
            parts = identifier.split(":", 5)
            if (
                len(parts) != 6
                or parts[0] != "arn"
                or not (parts[1] == "aws" or parts[1].startswith("aws-"))
                or parts[2] != "cloudformation"
                or parts[3] != region
                or not parts[4]
                or not parts[5]
            ):
                raise RuntimeError(f"Strict {label} has an invalid CloudFormation ARN")
            return parts[1], parts[3], parts[4], parts[5]

        stack_partition, _stack_region, stack_account, stack_resource = split_arn(
            stack_id,
            "stack identity",
        )
        stack_prefix = f"stack/{stack_name}/"
        if not stack_resource.startswith(stack_prefix) or not stack_resource.removeprefix(
            stack_prefix
        ):
            raise RuntimeError(
                f"Strict stack identity {stack_id} does not name expected stack {stack_name}"
            )

        change_partition, _change_region, change_account, change_resource = split_arn(
            change_set_id,
            "change-set identity",
        )
        change_prefix = f"changeSet/{change_set_name}/"
        if not change_resource.startswith(change_prefix) or not change_resource.removeprefix(
            change_prefix
        ):
            raise RuntimeError(
                f"Strict change-set identity {change_set_id} does not name {change_set_name}"
            )
        if change_partition != stack_partition or change_account != stack_account:
            raise RuntimeError(
                "Strict stack and change-set identities belong to different AWS authorities"
            )

    def _execute_prepared_change_set(
        self,
        *,
        stack_name: str,
        change_set_name: str,
        expected_stack_id: str | None,
        expected_tags: Mapping[str, str] | None,
        prepared_change_sets: Mapping[str, Mapping[str, str]],
        preparation_succeeded: bool,
        authorize_stack: StackAuthorizationCallback | None,
        on_change_set_prepared: ChangeSetPreparedCallback,
        allow_noop: bool,
        timeout: float,
    ) -> bool:
        """Validate, checkpoint, and execute only the deterministic CDK change set."""
        import boto3

        region = self._get_deploy_region(stack_name)
        if not region:
            raise RuntimeError(f"Could not resolve deploy Region for {stack_name}")
        cfn = boto3.client("cloudformation", region_name=region)
        change_set = self._inspect_prepared_change_set(
            cfn,
            region=region,
            stack_name=stack_name,
            change_set_name=change_set_name,
            expected_stack_id=expected_stack_id,
            prepared_change_sets=prepared_change_sets,
            authorize_stack=authorize_stack,
            allow_noop=allow_noop,
        )
        if change_set is None:
            # No change set, but the exact stack is healthy: an authorized no-op.
            return True

        change_set_id = str(change_set.get("ChangeSetId") or "")
        observed_change_set_name = str(change_set.get("ChangeSetName") or "")
        stack_id = str(change_set.get("StackId") or "")
        status = str(change_set.get("Status") or "")
        execution_status = str(change_set.get("ExecutionStatus") or "")
        if not change_set_id or not stack_id:
            raise RuntimeError(f"Strict change set {change_set_name} omitted immutable identities")
        if observed_change_set_name != change_set_name:
            raise RuntimeError(
                f"Strict change set identity changed from {change_set_name} "
                f"to {observed_change_set_name or 'unknown'}"
            )
        self._validate_strict_change_set_arns(
            stack_name=stack_name,
            change_set_name=change_set_name,
            stack_id=stack_id,
            change_set_id=change_set_id,
            region=region,
        )
        prepared_record = prepared_change_sets.get(change_set_id)
        change_set_type = self._prepared_change_set_type(
            prepared_record,
            stack_name=stack_name,
            stack_id=stack_id,
            change_set_id=change_set_id,
            expected_stack_id=expected_stack_id,
        )
        if change_set_type == "UPDATE" and expected_stack_id is None:
            raise RuntimeError(
                f"Strict change set for absent {stack_name} unexpectedly performs UPDATE"
            )
        if expected_stack_id is not None and stack_id != expected_stack_id:
            raise RuntimeError(
                f"Strict change set targets replacement {stack_id}; expected {expected_stack_id}"
            )
        observed_tags = {
            str(tag.get("Key")): str(tag.get("Value"))
            for tag in change_set.get("Tags", [])
            if tag.get("Key") is not None
        }
        for key, value in (expected_tags or {}).items():
            if observed_tags.get(str(key)) != str(value):
                raise RuntimeError(f"Strict change set {change_set_id} omitted required tag {key}")

        status_reason = " ".join(str(change_set.get("StatusReason") or "").split()).lower()
        empty_change_set = (
            "submitted information didn't contain changes" in status_reason
            or "no updates are to be performed" in status_reason
        )
        if (
            status == "FAILED"
            and empty_change_set
            and (allow_noop or prepared_record is not None)
            and expected_stack_id
        ):
            # stack_id == expected_stack_id is already guaranteed here: the
            # identity check above raises for any mismatch whenever
            # expected_stack_id is not None, and this branch requires a
            # truthy expected_stack_id.
            target = self._describe_stack_target(
                stack_name,
                expected_stack_id=expected_stack_id,
                require_expected_identity=True,
            )
            if target is None or str(target[2].get("StackStatus") or "") not in (
                _BOOTSTRAP_HEALTHY_STATUSES
            ):
                raise RuntimeError(
                    f"Empty strict change set {change_set_id} has no healthy exact stack"
                )
            if authorize_stack is None:
                raise RuntimeError(f"Strict no-op for {stack_name} lacks exact authorization")
            authorize_stack(stack_name, region, expected_stack_id)
            on_change_set_prepared(
                stack_name,
                region,
                stack_id,
                change_set_id,
                change_set_type,
            )
            return True
        if status != "CREATE_COMPLETE" or execution_status not in {
            "AVAILABLE",
            "EXECUTE_COMPLETE",
        }:
            raise RuntimeError(
                f"Strict change set {change_set_id} is {status}/{execution_status}, not usable"
            )

        if execution_status == "AVAILABLE" and (
            prepared_record is None and not preparation_succeeded
        ):
            raise RuntimeError(
                f"Strict change set {change_set_id} was not produced by this preparation"
            )
        if execution_status == "EXECUTE_COMPLETE" and (
            prepared_record is None or expected_stack_id is None
        ):
            raise RuntimeError(
                f"Executed strict change set {change_set_id} lacks prior checkpoint authority"
            )

        if expected_stack_id is not None:
            if authorize_stack is None:
                raise RuntimeError(f"Strict change set for {stack_name} lacks exact authorization")
            authorize_stack(stack_name, region, stack_id)

        if execution_status == "EXECUTE_COMPLETE":
            target = self._describe_stack_target(
                stack_name,
                expected_stack_id=stack_id,
                require_expected_identity=True,
            )
            if target is None or str(target[2].get("StackStatus") or "") not in (
                _BOOTSTRAP_HEALTHY_STATUSES
            ):
                raise RuntimeError(
                    f"Executed strict change set {change_set_id} has no healthy exact stack"
                )
        elif change_set_type == "CREATE":
            target = self._describe_stack_target(
                stack_name,
                expected_stack_id=stack_id,
                require_expected_identity=True,
            )
            if target is None or str(target[2].get("StackStatus") or "") != "REVIEW_IN_PROGRESS":
                raise RuntimeError(
                    f"Prepared CREATE change set {change_set_id} has no exact review stack"
                )

        on_change_set_prepared(
            stack_name,
            region,
            stack_id,
            change_set_id,
            change_set_type,
        )
        if execution_status == "EXECUTE_COMPLETE":
            return True
        if self._cdk_cancel_event.is_set():
            raise RuntimeError(
                f"Strict change set {change_set_id} was checkpointed but execution was cancelled"
            )

        cfn.execute_change_set(ChangeSetName=change_set_id)
        settled = self._wait_for_stack_settle(
            stack_name,
            timeout=timeout,
            stack_identifier=stack_id,
        )
        if settled not in _BOOTSTRAP_HEALTHY_STATUSES:
            logger.error(
                "Strict change set %s for %s settled as %s",
                change_set_id,
                stack_name,
                settled or "unknown",
            )
            return False
        return True

    def _inspect_prepared_change_set(
        self,
        cfn: Any,
        *,
        region: str,
        stack_name: str,
        change_set_name: str,
        expected_stack_id: str | None,
        prepared_change_sets: Mapping[str, Mapping[str, str]],
        authorize_stack: StackAuthorizationCallback | None,
        allow_noop: bool,
    ) -> dict[str, Any] | None:
        """Describe the deterministic change set CDK prepared for ``stack_name``.

        A fresh CREATE (no expected stack and no prepared history) can stay
        invisible for a moment after CDK returns, so only its absence is
        retried, up to ``_STRICT_CHANGE_SET_INSPECTION_ATTEMPTS`` reads; every
        other error fails at once.

        Returns:
            The change set, or None when there is none but a no-op is allowed
            and the exact expected stack is healthy: the stack is then
            authorized and there is nothing to execute.
        """
        change_set: dict[str, Any] = {}
        inspection_attempts = (
            _STRICT_CHANGE_SET_INSPECTION_ATTEMPTS
            if expected_stack_id is None and not prepared_change_sets
            else 1
        )
        inspection_attempt = 0
        while True:
            try:
                change_set = cfn.describe_change_set(
                    ChangeSetName=change_set_name,
                    StackName=stack_name,
                )
                break
            except ClientError as exc:
                fresh_create_not_visible = bool(
                    expected_stack_id is None
                    and not prepared_change_sets
                    and (self._change_set_missing(exc) or self._stack_missing(exc))
                )
                if fresh_create_not_visible and inspection_attempt + 1 < inspection_attempts:
                    if self._cdk_cancel_event.is_set():
                        raise RuntimeError(
                            "Strict change-set inspection cancelled before ownership checkpoint"
                        ) from exc
                    time.sleep(_STRICT_CHANGE_SET_INSPECTION_RETRY_SECONDS)
                    inspection_attempt += 1
                    continue
                if not self._change_set_missing(exc) and not fresh_create_not_visible:
                    raise RuntimeError(
                        f"Could not inspect strict change set {change_set_name} for {stack_name}"
                    ) from exc
                if allow_noop and expected_stack_id:
                    target = self._describe_stack_target(
                        stack_name,
                        expected_stack_id=expected_stack_id,
                        require_expected_identity=True,
                    )
                    if target is not None:
                        stack = target[2]
                        status = str(stack.get("StackStatus") or "")
                        if status in _BOOTSTRAP_HEALTHY_STATUSES:
                            if authorize_stack is None:
                                raise RuntimeError(
                                    f"Strict no-op for {stack_name} lacks exact authorization"
                                ) from exc
                            authorize_stack(stack_name, region, expected_stack_id)
                            return None
                raise RuntimeError(
                    f"CDK did not create the strict change set {change_set_name} for {stack_name}"
                ) from exc
        return change_set

    @staticmethod
    def _prepared_change_set_type(
        prepared_record: Mapping[str, str] | None,
        *,
        stack_name: str,
        stack_id: str,
        change_set_id: str,
        expected_stack_id: str | None,
    ) -> str:
        """Return whether a prepared change set is a CREATE or an UPDATE.

        DescribeChangeSet does not expose ChangeSetType. For a newly prepared
        change set (no ``prepared_record``), the pre-CDK exact target state is
        the only authoritative source: absence means CREATE; an exact stack
        means UPDATE. A resume uses the persisted per-change-set record, which
        must name this change set and stack and a valid type.
        """
        if prepared_record is None:
            return "CREATE" if expected_stack_id is None else "UPDATE"
        recorded_change_set_id = str(prepared_record.get("change_set_id") or "")
        recorded_stack_id = str(prepared_record.get("stack_id") or "")
        change_set_type = str(prepared_record.get("change_set_type") or "")
        if recorded_change_set_id != change_set_id or recorded_stack_id != stack_id:
            raise RuntimeError(f"Persisted strict change-set authority changed for {stack_name}")
        if change_set_type not in {"CREATE", "UPDATE"}:
            raise RuntimeError(
                f"Persisted strict change set for {stack_name} has invalid type "
                f"{change_set_type or 'unknown'}"
            )
        return change_set_type
