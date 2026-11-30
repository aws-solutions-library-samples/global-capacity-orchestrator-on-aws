"""CDK bootstrap: checking and creating the ``CDKToolkit`` stack of each Region."""

from __future__ import annotations

from collections.abc import Mapping

from botocore.exceptions import ClientError

from .cdk_cli import CdkCliMixin
from .cloudformation import CloudFormationMixin
from .file_locks import _env_timeout_seconds

_BOOTSTRAP_HEALTHY_STATUSES = frozenset({"CREATE_COMPLETE", "UPDATE_COMPLETE"})
# CDKToolkit statuses CloudFormation leaves on its own; a bootstrap check waits
# for them. REVIEW_IN_PROGRESS is not one: it is a change set nobody executed,
# which `cdk bootstrap` replaces.
_BOOTSTRAP_IN_PROGRESS_STATUSES = frozenset(
    {
        "CREATE_IN_PROGRESS",
        "DELETE_IN_PROGRESS",
        "IMPORT_IN_PROGRESS",
        "IMPORT_ROLLBACK_IN_PROGRESS",
        "ROLLBACK_IN_PROGRESS",
        "UPDATE_COMPLETE_CLEANUP_IN_PROGRESS",
        "UPDATE_IN_PROGRESS",
        "UPDATE_ROLLBACK_COMPLETE_CLEANUP_IN_PROGRESS",
        "UPDATE_ROLLBACK_IN_PROGRESS",
    }
)
_BOOTSTRAP_SETTLE_POLL_SECONDS = 15.0


class BootstrapMixin(CdkCliMixin, CloudFormationMixin):
    """Check and create the CDKToolkit stack of a Region."""

    def bootstrap(
        self,
        account: str | None = None,
        region: str | None = None,
    ) -> bool:
        """Bootstrap CDK in an AWS account/region."""
        cmd = ["bootstrap"]

        if account and region:
            cmd.append(f"aws://{account}/{region}")
        elif region:
            cmd.append(f"aws://unknown-account/{region}")

        result = self._run_cdk(cmd)
        return result.returncode == 0

    def is_bootstrapped(self, region: str) -> bool:
        """Check if CDK has been bootstrapped in a region.

        Looks for the CDKToolkit CloudFormation stack which is created by
        ``cdk bootstrap``. Only CREATE_COMPLETE and UPDATE_COMPLETE count as
        bootstrapped, the statuses strict deployments require; a failed,
        rolled-back or unexecuted bootstrap does not, so
        :meth:`ensure_bootstrapped` reruns ``cdk bootstrap`` to repair it. A
        stack CloudFormation is still working on is waited for, up to
        GCO_CDK_SETTLE_TIMEOUT_SECONDS. Only CloudFormation's "does not exist"
        answer means absent. The result is cached per region for the lifetime
        of this StackManager instance.

        Raises:
            botocore.exceptions.BotoCoreError, ClientError: when CloudFormation
                cannot be read (expired credentials, AccessDenied, throttling);
                bootstrapping would fail the same way.
            RuntimeError: when CDKToolkit stays in progress past the timeout.
        """
        if not hasattr(self, "_bootstrap_cache"):
            self._bootstrap_cache: dict[str, bool] = {}

        if region in self._bootstrap_cache:
            return self._bootstrap_cache[region]

        import time

        import boto3

        cf = boto3.client("cloudformation", region_name=region)
        timeout = _env_timeout_seconds("GCO_CDK_SETTLE_TIMEOUT_SECONDS", 1200.0)
        deadline = time.monotonic() + timeout
        reported = False
        while True:
            try:
                stacks = cf.describe_stacks(StackName="CDKToolkit").get("Stacks", [])
            except ClientError as exc:
                if not self._stack_missing(exc):
                    raise
                stacks = []
            status = str(stacks[0].get("StackStatus") or "") if stacks else ""
            if status not in _BOOTSTRAP_IN_PROGRESS_STATUSES:
                break
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    f"CDKToolkit in {region} is still {status} after {timeout:.0f}s. Wait for "
                    "the bootstrap or deletion running there to finish and retry, or raise "
                    "GCO_CDK_SETTLE_TIMEOUT_SECONDS to wait longer."
                )
            if not reported:
                print(f"  CDKToolkit in {region} is {status}; waiting for it to settle...")
                reported = True
            time.sleep(_BOOTSTRAP_SETTLE_POLL_SECONDS)

        result = status in _BOOTSTRAP_HEALTHY_STATUSES
        self._bootstrap_cache[region] = result
        return result

    def _validate_bootstrap_stack(
        self,
        region: str,
        expected: Mapping[str, str],
    ) -> None:
        """Require the exact preflighted CDKToolkit ARN and healthy status."""
        import boto3

        expected_id = str(expected.get("stack_id") or "")
        expected_status = str(expected.get("status") or "")
        if not expected_id or expected_status not in _BOOTSTRAP_HEALTHY_STATUSES:
            raise RuntimeError(f"Invalid checkpointed CDKToolkit identity for {region}")
        cfn = boto3.client("cloudformation", region_name=region)
        try:
            response = cfn.describe_stacks(StackName=expected_id)
        except Exception as exc:
            raise RuntimeError(
                f"Could not revalidate checkpointed CDKToolkit {expected_id} in {region}"
            ) from exc
        stacks = response.get("Stacks", [])
        if len(stacks) != 1:
            raise RuntimeError(f"CDKToolkit {expected_id} returned an invalid identity")
        stack = stacks[0]
        actual_id = str(stack.get("StackId") or "")
        actual_status = str(stack.get("StackStatus") or "")
        if stack.get("StackName") != "CDKToolkit" or actual_id != expected_id:
            raise RuntimeError(f"CDKToolkit identity changed in {region}")
        if actual_status != expected_status or actual_status not in _BOOTSTRAP_HEALTHY_STATUSES:
            raise RuntimeError(
                f"CDKToolkit {expected_id} status changed from {expected_status} "
                f"to {actual_status or 'unknown'}"
            )

    def ensure_bootstrapped(self, region: str) -> bool:
        """Ensure a region is CDK-bootstrapped, auto-bootstrapping if needed.

        Returns True if the region is (or was successfully) bootstrapped. An
        error reading the CDKToolkit stack propagates from
        :meth:`is_bootstrapped` instead of starting a bootstrap.
        """
        if self.is_bootstrapped(region):
            return True

        print(f"ℹ Region {region} is not CDK-bootstrapped. Bootstrapping now...")
        success = self.bootstrap(region=region)
        if success:
            # Update cache so we don't re-check this region
            if not hasattr(self, "_bootstrap_cache"):
                self._bootstrap_cache = {}
            self._bootstrap_cache[region] = True
            print(f"✓ CDK bootstrapped in {region}")
        else:
            print(f"✗ Failed to bootstrap CDK in {region}")
        return success
