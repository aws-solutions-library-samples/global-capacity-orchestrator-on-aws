"""Teardown cleanup: IAM that blocks a stack delete or outlives the stacks.

The ephemeral bastions share one IAM role and instance profile that no stack
owns, and a regional stack's role that something else added to an instance
profile makes IAM refuse to delete it.
"""

from __future__ import annotations

from typing import Any

from botocore.exceptions import ClientError

from .base import logger
from .regions import RegionsMixin


class IamCleanupMixin(RegionsMixin):
    """Retire the bastion IAM role and free stack roles from instance profiles."""

    def _cleanup_bastion_iam(self) -> dict[str, Any]:
        """Best-effort teardown of the ephemeral-bastion IAM role + profile.

        Every ``--via-ssm auto`` bastion of the project shares the pair, so
        ``destroy_ephemeral_bastion`` leaves it in place when a tunnel closes;
        this full teardown is where it goes (it costs nothing, yet fails any
        clean-account audit). Deletion is by the exact project-scoped names
        from the bastion naming contract; a ``NoSuchEntity`` response simply
        means there was nothing to clean.
        """
        from ..ephemeral_bastion import (
            _run_aws,
            bastion_profile_name,
            bastion_role_name,
            build_iam_teardown_commands,
        )

        outcome: dict[str, Any] = {
            "completed_steps": 0,
            "absent_steps": 0,
            "errors": [],
        }
        try:
            role_name = bastion_role_name(self.config.project_name)
            profile_name = bastion_profile_name(self.config.project_name)
            outcome["role"] = role_name
            outcome["profile"] = profile_name
            steps = build_iam_teardown_commands(
                role_name,
                profile_name,
                self.config.global_region,
            )
        except Exception as exc:  # best-effort cleanup
            outcome["errors"].append(f"{type(exc).__name__}: {exc}")
            return outcome
        for step in steps:
            try:
                _run_aws(step)
                outcome["completed_steps"] += 1
            except RuntimeError as exc:
                if "NoSuchEntity" in str(exc):
                    outcome["absent_steps"] += 1
                    continue
                outcome["errors"].append(f"{' '.join(step[:3])}: {exc}")
        if outcome["completed_steps"] and not outcome["errors"]:
            print("  Removed the ephemeral-bastion IAM role and instance profile.")
        for failure in outcome["errors"]:
            logger.warning("Bastion IAM teardown step failed: %s", failure)
        return outcome

    def _detach_stack_roles_from_instance_profiles(
        self, regional_stacks: list[str]
    ) -> dict[str, Any]:
        """Remove each regional stack's own IAM roles from any instance profile.

        IAM refuses to delete a role that is still in an instance profile
        (``DeleteConflict``: "must remove roles from instance profile first"),
        and CloudFormation then leaves the stack in ``DELETE_FAILED``. Profiles
        are created outside the stack (by hand, by another tool, or by a
        service), so the stack never models them. Only roles the stack itself
        owns (``AWS::IAM::Role`` resources) are touched, and only the role
        membership is removed; the profile is left for whoever created it.
        Best-effort: failures are recorded and the stack delete still runs.
        """
        import boto3

        outcome: dict[str, Any] = {"detached": [], "errors": []}
        if not regional_stacks:
            return outcome
        iam = boto3.client("iam")
        for stack_name in regional_stacks:
            region = self._regional_stack_region(stack_name)
            if region is None:
                continue
            try:
                cfn = boto3.client("cloudformation", region_name=region)
                role_names: list[str] = []
                for page in cfn.get_paginator("list_stack_resources").paginate(
                    StackName=stack_name
                ):
                    for resource in page.get("StackResourceSummaries", []):
                        if resource.get("ResourceType") != "AWS::IAM::Role":
                            continue
                        if resource.get("ResourceStatus") == "DELETE_COMPLETE":
                            continue
                        physical_id = resource.get("PhysicalResourceId")
                        if physical_id:
                            role_names.append(str(physical_id))
            except ClientError as exc:
                if "does not exist" in str(exc):
                    continue
                outcome["errors"].append(f"{stack_name}: {exc}")
                continue
            except Exception as exc:  # best-effort cleanup
                outcome["errors"].append(f"{stack_name}: {type(exc).__name__}: {exc}")
                continue

            for role_name in role_names:
                try:
                    profiles = [
                        profile["InstanceProfileName"]
                        for page in iam.get_paginator("list_instance_profiles_for_role").paginate(
                            RoleName=role_name
                        )
                        for profile in page.get("InstanceProfiles", [])
                    ]
                except ClientError as exc:
                    if exc.response.get("Error", {}).get("Code") == "NoSuchEntity":
                        continue
                    outcome["errors"].append(f"{role_name}: {exc}")
                    continue
                for profile_name in profiles:
                    try:
                        iam.remove_role_from_instance_profile(
                            InstanceProfileName=profile_name, RoleName=role_name
                        )
                    except ClientError as exc:
                        if exc.response.get("Error", {}).get("Code") == "NoSuchEntity":
                            continue
                        outcome["errors"].append(f"{role_name} in {profile_name}: {exc}")
                        continue
                    outcome["detached"].append(
                        {"stack": stack_name, "role": role_name, "instance_profile": profile_name}
                    )
                    print(
                        f"  Removed {stack_name} role {role_name} from instance profile "
                        f"{profile_name} so the stack can delete it (the profile is kept)."
                    )
        for failure in outcome["errors"]:
            logger.warning("Instance-profile detach before stack deletion failed: %s", failure)
        return outcome
