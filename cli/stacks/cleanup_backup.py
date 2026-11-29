"""Teardown cleanup: the recovery points in the global stack's backup vault.

CloudFormation cannot delete a vault that holds a recovery point, so the
teardown stops the vault's unfinished backup jobs and deletes its recovery
points before it deletes the global stack.
"""

from __future__ import annotations

from typing import Any

from botocore.exceptions import ClientError

from .base import StackAuthorizationCallback
from .cloudformation import CloudFormationMixin

# AWS Backup job states that can still write a recovery point.
_BACKUP_JOB_UNFINISHED_STATES = ("CREATED", "PENDING", "RUNNING")


class BackupCleanupMixin(CloudFormationMixin):
    """Empty the global stack's backup vault."""

    @staticmethod
    def _stop_backup_vault_jobs(backup_client: Any, vault_name: str) -> dict[str, list[Any]]:
        """Ask AWS Backup to stop every unfinished job writing into ``vault_name``.

        ``ListBackupJobs`` takes one state per call. A job that finishes between
        the listing and the stop request (or one AWS Backup cannot stop) is
        reported as ``unstoppable``, not as an error: whatever it writes, the
        recovery-point sweep that follows deletes, or the global stack's retry
        does.
        """
        outcome: dict[str, list[Any]] = {"stopped": [], "unstoppable": [], "errors": []}
        try:
            paginator = backup_client.get_paginator("list_backup_jobs")
            for state in _BACKUP_JOB_UNFINISHED_STATES:
                for page in paginator.paginate(ByBackupVaultName=vault_name, ByState=state):
                    for job in page.get("BackupJobs", []):
                        job_id = str(job.get("BackupJobId") or "")
                        if not job_id or job.get("BackupVaultName") != vault_name:
                            continue
                        try:
                            backup_client.stop_backup_job(BackupJobId=job_id)
                        except ClientError as exc:
                            code = str(exc.response.get("Error", {}).get("Code") or "")
                            if code not in ("InvalidRequestException", "ResourceNotFoundException"):
                                raise
                            outcome["unstoppable"].append({"backup_job_id": job_id, "code": code})
                        else:
                            outcome["stopped"].append(job_id)
        except Exception as exc:  # the recovery-point sweep still runs
            outcome["errors"].append({"error": f"{type(exc).__name__}: {exc}"})
        return outcome

    def _cleanup_backup_vault(
        self,
        *,
        expected_stack_id: str | None = None,
        authorize_stack: StackAuthorizationCallback | None = None,
        require_expected_identity: bool = False,
    ) -> dict[str, Any]:
        """Empty only the exact stack resource's physical vault.

        Unfinished backup jobs writing into the vault are stopped first, so a
        scheduled job cannot add a recovery point right after the sweep. The
        vault resource's CloudFormation status is reported as
        ``resource_status``: ``DELETE_FAILED`` after a stack delete means the
        vault is what blocked it.
        """
        import boto3

        global_region = self.config.global_region
        global_stack_name = f"{self.config.project_name}-global"
        result: dict[str, Any] = {
            "stack_name": global_stack_name,
            "stack_id": expected_stack_id,
            "status": "not-needed",
            "deleted_recovery_points": 0,
            "stopped_backup_jobs": [],
            "errors": [],
        }

        try:
            target = self._describe_stack_target(
                global_stack_name,
                expected_stack_id=expected_stack_id,
                require_expected_identity=require_expected_identity,
            )
            if target is None:
                result["status"] = "stack-absent"
                return result
            region, cloudformation, stack = target
            stack_id = str(stack["StackId"])
            result["stack_id"] = stack_id
            if region != global_region:
                raise RuntimeError(f"Global stack resolved to {region}, expected {global_region}")
            if authorize_stack is not None:
                authorize_stack(global_stack_name, region, stack_id)

            resources: list[dict[str, Any]] = []
            for page in cloudformation.get_paginator("list_stack_resources").paginate(
                StackName=stack_id
            ):
                resources.extend(
                    resource
                    for resource in page.get("StackResourceSummaries", [])
                    if resource.get("ResourceType") == "AWS::Backup::BackupVault"
                    and resource.get("PhysicalResourceId")
                    # A stack delete that failed elsewhere has already deleted it.
                    and resource.get("ResourceStatus") != "DELETE_COMPLETE"
                )
            if not resources:
                result["status"] = "vault-resource-absent"
                return result
            if len(resources) != 1:
                raise RuntimeError(
                    f"Expected one AWS::Backup::BackupVault in {stack_id}; found {len(resources)}"
                )

            resource = resources[0]
            physical_id = str(resource["PhysicalResourceId"])
            if physical_id.startswith("arn:"):
                parts = physical_id.split(":", 5)
                if len(parts) != 6 or not parts[5].startswith("backup-vault:"):
                    raise RuntimeError(f"Invalid backup vault physical ARN: {physical_id}")
                vault_name = parts[5].removeprefix("backup-vault:")
            else:
                vault_name = physical_id
            if not vault_name:
                raise RuntimeError("CloudFormation returned an empty backup vault physical ID")

            backup_client = boto3.client("backup", region_name=global_region)
            described_vault = backup_client.describe_backup_vault(BackupVaultName=vault_name)
            vault_arn = str(described_vault.get("BackupVaultArn") or "")
            arn_parts = vault_arn.split(":", 5)
            if (
                len(arn_parts) != 6
                or arn_parts[2] != "backup"
                or arn_parts[3] != global_region
                or arn_parts[5] != f"backup-vault:{vault_name}"
            ):
                raise RuntimeError(
                    "AWS Backup identity does not match the CloudFormation physical resource"
                )
            if physical_id.startswith("arn:") and physical_id != vault_arn:
                raise RuntimeError("Backup vault ARN changed after CloudFormation resolution")

            result.update(
                {
                    "status": "inspected",
                    "logical_id": str(resource.get("LogicalResourceId") or ""),
                    "physical_id": physical_id,
                    "vault_name": vault_name,
                    "vault_arn": vault_arn,
                    "resource_status": str(resource.get("ResourceStatus") or ""),
                }
            )
            jobs = self._stop_backup_vault_jobs(backup_client, vault_name)
            result["stopped_backup_jobs"] = jobs["stopped"]
            result["errors"].extend(jobs["errors"])
            if jobs["stopped"]:
                print(
                    f"  Stopped {len(jobs['stopped'])} unfinished AWS Backup job(s) "
                    f"writing to {vault_name}"
                )
            paginator = backup_client.get_paginator("list_recovery_points_by_backup_vault")
            for page in paginator.paginate(BackupVaultName=vault_name):
                for recovery_point in page.get("RecoveryPoints", []):
                    recovery_point_arn = recovery_point.get("RecoveryPointArn")
                    if not recovery_point_arn:
                        continue
                    try:
                        backup_client.delete_recovery_point(
                            BackupVaultName=vault_name,
                            RecoveryPointArn=recovery_point_arn,
                        )
                        result["deleted_recovery_points"] += 1
                    except Exception as exc:
                        result["errors"].append(
                            {
                                "recovery_point_arn": str(recovery_point_arn),
                                "error": f"{type(exc).__name__}: {exc}",
                            }
                        )
            if result["deleted_recovery_points"]:
                print(
                    f"  Cleaned up {result['deleted_recovery_points']} backup recovery "
                    f"points from {vault_name}"
                )
            result["status"] = "completed" if not result["errors"] else "partial"
        except Exception as exc:
            result["status"] = "failed"
            result["errors"].append({"error": f"{type(exc).__name__}: {exc}"})
            print(f"  Warning: Backup vault cleanup failed (non-fatal): {exc}")
        return result
