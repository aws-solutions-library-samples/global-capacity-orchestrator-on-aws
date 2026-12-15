"""Recovering from and explaining a failed deploy.

Before a deploy, ``_check_and_fix_stuck_stack`` deletes a stack left in a state
CloudFormation cannot update, such as ``ROLLBACK_COMPLETE``, and then the log
groups that stack's functions and services created outside CloudFormation.
After a failed deploy, ``_diagnose_deploy_failure`` prints the resource events
that caused it and a suggested fix.
"""

from __future__ import annotations

from typing import Any

from botocore.exceptions import ClientError

from .base import StackAuthorizationCallback, logger
from .cleanup_logs import LogGroupCleanupMixin


class DeployDiagnosticsMixin(LogGroupCleanupMixin):
    """Clear stuck stacks before a deploy and explain a failed one."""

    def _check_and_fix_stuck_stack(
        self,
        stack_name: str,
        *,
        expected_stack_id: str | None = None,
        authorize_stack: StackAuthorizationCallback | None = None,
        strict_ownership: bool = False,
    ) -> None:
        """Delete a stuck stack only after revalidating its immutable identity."""
        import boto3

        region = self._get_deploy_region(stack_name)
        if not region:
            if strict_ownership:
                raise RuntimeError(f"Could not resolve deploy Region for {stack_name}")
            return

        cfn = boto3.client("cloudformation", region_name=region)
        try:
            response = cfn.describe_stacks(StackName=stack_name)
        except ClientError as exc:
            error = exc.response.get("Error", {})
            if (
                error.get("Code") == "ValidationError"
                and "does not exist" in str(error.get("Message", "")).lower()
            ):
                return
            if strict_ownership:
                raise
            logger.debug("Stack pre-check for %s failed: %s", stack_name, exc)
            return
        except Exception as exc:
            if strict_ownership:
                raise
            logger.debug("Stack pre-check for %s failed: %s", stack_name, exc)
            return

        stacks = response.get("Stacks", [])
        if len(stacks) != 1:
            raise RuntimeError(f"CloudFormation returned an invalid identity for {stack_name}")
        stack = stacks[0]
        stack_id = str(stack.get("StackId") or "")
        if stack.get("StackName") != stack_name or not stack_id:
            raise RuntimeError(f"CloudFormation returned an invalid identity for {stack_name}")
        if strict_ownership and expected_stack_id is None:
            raise RuntimeError(
                f"Refusing to adopt uncheckpointed stack {region}:{stack_name} ({stack_id})"
            )
        if expected_stack_id is not None and stack_id != expected_stack_id:
            raise RuntimeError(
                f"Stack identity changed for {region}:{stack_name}; expected {expected_stack_id}, "
                f"found {stack_id}"
            )

        stuck_states = {
            "REVIEW_IN_PROGRESS",
            "ROLLBACK_COMPLETE",
            "ROLLBACK_FAILED",
            "CREATE_FAILED",
            "DELETE_FAILED",
        }
        status = str(stack.get("StackStatus") or "")
        if status not in stuck_states:
            return
        if authorize_stack is not None:
            authorize_stack(stack_name, region, stack_id)

        print(f"  Stack {stack_name} is in {status} state, cleaning up...")
        # A failed stack leaves log groups CloudFormation does not own: the
        # default group of each function that ran before the failure, and an
        # explicit group Lambda created again after the rollback deleted it.
        # Nothing expires them, so every failed attempt would add its own.
        # Their names are read now, from the resources the stack still lists,
        # and the groups go once the stack has. A caller with strict
        # ownership (the live validation harness) owns its stacks' log groups
        # itself.
        log_groups: dict[str, dict[str, Any]] = {}
        identities: dict[str, dict[str, str]] = {}
        if not strict_ownership:
            identities[stack_name] = {"region": region, "stack_id": stack_id}
            try:
                names = self._stack_implicit_log_groups(region, cfn, stack_id)
            except Exception as exc:  # best-effort, as in a teardown
                logger.warning("Could not derive implicit log groups for %s: %s", stack_name, exc)
            else:
                log_groups[stack_name] = {"region": region, "log_groups": names}
        cfn.delete_stack(StackName=stack_id)
        waiter = cfn.get_waiter("stack_delete_complete")
        waiter.wait(StackName=stack_id, WaiterConfig={"Delay": 10, "MaxAttempts": 60})
        self._cleanup_implicit_log_groups(log_groups, [stack_name])
        self._cleanup_regenerated_log_groups(identities, [stack_name])
        print(f"  Stack {stack_name} cleaned up, will recreate on deploy")

    #: Resource statuses that carry the *cause* of a failed stack operation.
    _ROOT_CAUSE_STATUSES = frozenset(
        {"CREATE_FAILED", "UPDATE_FAILED", "DELETE_FAILED", "IMPORT_FAILED"}
    )
    #: Reasons CloudFormation attaches to resources it merely abandoned because
    #: a sibling failed first; they are noise next to the real failure.
    _CASCADE_REASON_MARKERS = ("Resource creation cancelled", "Resource update cancelled")
    #: Pagination ceiling for the operation-event walk (100 events per page).
    _MAX_EVENT_PAGES = 10
    #: How many root-cause events to print before truncating.
    _MAX_DIAGNOSED_EVENTS = 5
    #: Failure reasons GCO can explain, and what to do about each. A marker is
    #: matched as a substring of a printed event's reason.
    _FAILURE_REASON_HINTS: tuple[tuple[str, str], ...] = (
        (
            # AWS::SageMaker::Cluster: CreateCluster refuses the EKS minor,
            # though HyperPod's node AMI tree can already list it.
            "Specified EKS cluster version is not supported",
            "SageMaker HyperPod's CreateCluster does not accept the EKS minor this cluster "
            "runs. Deploy the cluster at a minor the error lists before HyperPod is created "
            "(cdk.json kubernetes_version, or --kubernetes-version on gco release validate); "
            "EKS cannot downgrade a running cluster. `gco stacks hyperpod preflight` checks "
            "the minor before a deploy.",
        ),
        (
            # AWS::EKS::Cluster: EKS creates a grant on the stack's new secrets
            # key and uses it at once, and a new grant can take a moment to
            # work throughout KMS. CloudTrail showed CreateGrant succeed in
            # the second the cluster's creation failed, and the next deploy,
            # unchanged, succeeded.
            "due to explicit deny policy or revoked grant",
            "EKS created its grant on the cluster's new KMS key and used it before the grant "
            "had taken effect throughout KMS. This is usually transient, and the key policy "
            "is not at fault: run the deploy again, which deletes the rolled-back stack and "
            "recreates it. If the same error returns, look for a service control policy or "
            "a permissions boundary that denies KMS to EKS.",
        ),
    )

    @classmethod
    def _collect_operation_events(cls, cfn: Any, stack_name: str) -> list[dict[str, Any]]:
        """Return the newest-first events of the stack's most recent operation.

        ``describe_stack_events`` pages newest first and a rolled-back create
        of a large stack buries the one ``CREATE_FAILED`` that explains
        everything under dozens of ``DELETE_COMPLETE`` rollback rows — the
        first page alone is not enough. Walk pages until the stack-level
        ``*_IN_PROGRESS`` event CloudFormation records as "User Initiated"
        (the operation's start), bounded by ``_MAX_EVENT_PAGES``.
        """
        collected: list[dict[str, Any]] = []
        token: str | None = None
        for _ in range(cls._MAX_EVENT_PAGES):
            kwargs: dict[str, Any] = {"StackName": stack_name}
            if token:
                kwargs["NextToken"] = token
            response = cfn.describe_stack_events(**kwargs)
            for event in response.get("StackEvents", []):
                collected.append(event)
                status = str(event.get("ResourceStatus") or "")
                if (
                    event.get("LogicalResourceId") == stack_name
                    and status.endswith("_IN_PROGRESS")
                    and not status.startswith("ROLLBACK")
                    and not status.startswith("UPDATE_ROLLBACK")
                    and "User Initiated" in str(event.get("ResourceStatusReason") or "")
                ):
                    return collected
            token_value = response.get("NextToken")
            token = token_value if isinstance(token_value, str) and token_value else None
            if not token:
                break
        return collected

    @classmethod
    def _summarize_failure_events(
        cls, events: list[dict[str, Any]], stack_name: str
    ) -> list[dict[str, Any]]:
        """Pick the events worth showing: resource root causes, then the stack verdict.

        Root causes are resource-level ``*_FAILED`` events whose reason is not
        a cascade marker; they are printed oldest first so the first failure —
        the one that triggered the rollback — leads. The stack-level
        ``ROLLBACK_IN_PROGRESS``/``*_FAILED`` event follows because its reason
        lists every failed logical id. When no root cause survives the filter
        (the event window was exhausted), fall back to any failed/rollback
        events so the operator still sees CloudFormation's own words.
        """
        root_causes = [
            event
            for event in reversed(events)
            if str(event.get("ResourceStatus") or "") in cls._ROOT_CAUSE_STATUSES
            and event.get("LogicalResourceId") != stack_name
            and not any(
                marker in str(event.get("ResourceStatusReason") or "")
                for marker in cls._CASCADE_REASON_MARKERS
            )
        ]
        stack_verdicts = [
            event
            for event in events
            if event.get("LogicalResourceId") == stack_name
            and (
                "ROLLBACK" in str(event.get("ResourceStatus") or "")
                or "FAILED" in str(event.get("ResourceStatus") or "")
            )
            and event.get("ResourceStatusReason")
        ]
        selected = root_causes[: cls._MAX_DIAGNOSED_EVENTS] + stack_verdicts[:1]
        if selected:
            return selected
        return [
            event
            for event in events
            if "FAILED" in str(event.get("ResourceStatus") or "")
            or "ROLLBACK" in str(event.get("ResourceStatus") or "")
        ][: cls._MAX_DIAGNOSED_EVENTS]

    def _diagnose_deploy_failure(self, stack_name: str) -> None:
        """Fetch CloudFormation events after a failed deploy and print diagnostics.

        Gives users actionable information instead of just the CDK error
        message: the resource-level reason that actually failed (an S3
        ``BucketAlreadyExists``, an IAM propagation error, ...) rather than
        the stack's bare ``ROLLBACK_COMPLETE``.
        """
        import boto3

        region = self._get_deploy_region(stack_name)
        if not region:
            return

        try:
            cfn = boto3.client("cloudformation", region_name=region)

            events = self._collect_operation_events(cfn, stack_name)
            failed = self._summarize_failure_events(events, stack_name)

            if failed:
                print(f"\n  CloudFormation failure details for {stack_name}:")
                for event in failed:
                    resource = event.get("LogicalResourceId", "unknown")
                    resource_type = event.get("ResourceType")
                    status = event.get("ResourceStatus", "unknown")
                    reason = event.get("ResourceStatusReason", "no reason given")
                    label = f"{resource} ({resource_type})" if resource_type else str(resource)
                    print(f"    {label}: {status}")
                    print(f"      {reason}")
                reasons = " ".join(str(event.get("ResourceStatusReason") or "") for event in failed)
                for marker, hint in self._FAILURE_REASON_HINTS:
                    if marker in reasons:
                        print(f"\n  Likely cause: {hint}")

            # Check stack status for actionable advice
            try:
                stack_resp = cfn.describe_stacks(StackName=stack_name)
                status = stack_resp["Stacks"][0]["StackStatus"]

                advice = {
                    "REVIEW_IN_PROGRESS": (
                        "Stack is stuck in REVIEW_IN_PROGRESS. "
                        "Run: aws cloudformation delete-stack "
                        f"--stack-name {stack_name} --region {region}"
                    ),
                    "ROLLBACK_COMPLETE": (
                        "Stack rolled back. Delete it and retry: "
                        f"aws cloudformation delete-stack "
                        f"--stack-name {stack_name} --region {region}"
                    ),
                    "ROLLBACK_FAILED": (
                        "Stack rollback failed. Delete with --retain: "
                        f"aws cloudformation delete-stack "
                        f"--stack-name {stack_name} --region {region}"
                    ),
                    "UPDATE_ROLLBACK_COMPLETE": (
                        "Update rolled back but stack is stable. "
                        "Check the events above and retry the deploy."
                    ),
                }

                if status in advice:
                    print(f"\n  Suggested fix: {advice[status]}")

            except Exception as e:
                logger.debug("Failed to parse stack events: %s", e)

        except Exception as e:
            logger.debug("Failed to diagnose deploy failure for %s: %s", stack_name, e)
