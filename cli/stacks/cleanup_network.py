"""Teardown cleanup: EC2 networking that blocks a VPC's deletion.

The CLI's ephemeral bastions and their network interfaces, the security group
EKS creates for each cluster, and the network interfaces other services leave
in a stack's VPC.
"""

from __future__ import annotations

from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Thread
from typing import Any

from botocore.exceptions import ClientError

from .base import logger
from .cdk_cli import CdkCliMixin
from .cloudformation import CloudFormationMixin
from .ordering import _is_analytics_stack


class NetworkCleanupMixin(CdkCliMixin, CloudFormationMixin):
    """Remove the bastions, network interfaces and EKS security groups."""

    def cleanup_orphaned_bastions(
        self,
        stacks: list[str] | None = None,
        *,
        parallel: bool = True,
        resource_targets: Mapping[str, Mapping[str, str]] | None = None,
    ) -> int:
        """Terminate CLI bastions, using exact stack VPC IDs in strict mode."""
        if stacks is None:
            stacks = self.list_stacks()
        if resource_targets is not None:
            regional_stacks = [name for name in stacks if name in resource_targets]
        else:
            regional_stacks = [
                stack
                for stack in stacks
                if not stack.endswith(("-global", "-api-gateway", "-monitoring", "-analytics"))
            ]

        def cleanup_one(stack_name: str) -> int:
            details = (resource_targets or {}).get(stack_name, {})
            return self._cleanup_orphaned_bastions(
                stack_name,
                region=details.get("region"),
                vpc_id=details.get("vpc_id"),
                fail_closed=resource_targets is not None,
            )

        if not regional_stacks:
            return 0
        if len(regional_stacks) == 1 or not parallel:
            terminated = sum(cleanup_one(stack_name) for stack_name in regional_stacks)
        else:
            # Each region has independent EC2 waiters. Run them concurrently so
            # one slow termination does not add its full timeout to every other
            # region before CloudFormation can start deleting stacks.
            with ThreadPoolExecutor(max_workers=min(4, len(regional_stacks))) as executor:
                terminated = sum(executor.map(cleanup_one, regional_stacks))
        if terminated:
            print(
                f"  Requested termination for {terminated} orphaned ephemeral "
                "SSM bastion(s) before stack deletion."
            )
        return terminated

    def _cleanup_orphaned_bastions(
        self,
        stack_name: str,
        *,
        region: str | None = None,
        vpc_id: str | None = None,
        fail_closed: bool = False,
    ) -> int:
        """Terminate tagged bastions only inside a resolved stack VPC."""
        import boto3

        from ..ephemeral_bastion import (
            BASTION_PURPOSE,
            TAG_EPHEMERAL_KEY,
            TAG_PROJECT_KEY,
            TAG_PURPOSE_KEY,
            bastion_instance_name,
        )

        region = region or self._get_deploy_region(stack_name)
        if not region:
            if fail_closed:
                raise RuntimeError(f"Strict bastion cleanup lacks a Region for {stack_name}")
            return 0

        project_name = str(self.config.project_name)
        expected_name = bastion_instance_name(project_name)
        try:
            ec2 = boto3.client("ec2", region_name=region)
            if vpc_id:
                vpcs = [{"VpcId": vpc_id}]
            else:
                vpcs = ec2.describe_vpcs(
                    Filters=[
                        {
                            "Name": "tag:aws:cloudformation:stack-name",
                            "Values": [stack_name],
                        }
                    ]
                ).get("Vpcs", [])
        except Exception as exc:
            if fail_closed:
                raise RuntimeError(
                    f"Strict bastion cleanup could not inspect {stack_name}"
                ) from exc
            print(f"  Warning: Bastion cleanup could not inspect {stack_name}: {exc}")
            return 0

        instance_ids: list[str] = []
        eni_ids: list[str] = []
        for vpc in vpcs:
            candidate_vpc_id = str(vpc.get("VpcId") or "")
            if not candidate_vpc_id:
                if fail_closed:
                    raise RuntimeError(f"Strict bastion cleanup has no VPC ID for {stack_name}")
                continue
            try:
                reservations = ec2.describe_instances(
                    Filters=[
                        {"Name": "vpc-id", "Values": [candidate_vpc_id]},
                        {"Name": f"tag:{TAG_EPHEMERAL_KEY}", "Values": ["true"]},
                        {"Name": f"tag:{TAG_PURPOSE_KEY}", "Values": [BASTION_PURPOSE]},
                        {
                            "Name": "instance-state-name",
                            "Values": [
                                "pending",
                                "running",
                                "stopping",
                                "stopped",
                                "shutting-down",
                            ],
                        },
                    ]
                ).get("Reservations", [])
            except Exception as exc:
                if fail_closed:
                    raise RuntimeError(
                        f"Strict bastion lookup failed in {stack_name} ({candidate_vpc_id})"
                    ) from exc
                logger.warning(
                    "Bastion lookup failed in %s (%s): %s",
                    stack_name,
                    candidate_vpc_id,
                    exc,
                )
                continue

            for reservation in reservations:
                for instance in reservation.get("Instances", []):
                    tags = {
                        str(tag.get("Key")): str(tag.get("Value"))
                        for tag in instance.get("Tags", [])
                        if tag.get("Key") is not None
                    }
                    tagged_project = tags.get(TAG_PROJECT_KEY)
                    if tagged_project != project_name and not (
                        tagged_project is None and tags.get("Name") == expected_name
                    ):
                        continue
                    instance_id = instance.get("InstanceId")
                    if instance_id:
                        instance_ids.append(str(instance_id))
                    for interface in instance.get("NetworkInterfaces", []):
                        attachment = interface.get("Attachment") or {}
                        if not (
                            attachment.get("DeviceIndex") == 0
                            and attachment.get("DeleteOnTermination") is True
                        ):
                            continue
                        eni_id = interface.get("NetworkInterfaceId")
                        if eni_id:
                            eni_ids.append(str(eni_id))

        instance_ids = list(dict.fromkeys(instance_ids))
        eni_ids = list(dict.fromkeys(eni_ids))
        if not instance_ids:
            return 0

        try:
            ec2.terminate_instances(InstanceIds=instance_ids)
        except Exception as exc:
            if fail_closed:
                raise RuntimeError(f"Strict bastion termination failed in {stack_name}") from exc
            print(f"  Warning: Failed to terminate ephemeral bastion(s) in {stack_name}: {exc}")
            return 0

        print(
            f"  Terminating {len(instance_ids)} ephemeral SSM bastion(s) in "
            f"{stack_name}: {', '.join(instance_ids)}"
        )
        try:
            ec2.get_waiter("instance_terminated").wait(
                InstanceIds=instance_ids,
                WaiterConfig={"Delay": 5, "MaxAttempts": 60},
            )
        except Exception as exc:
            if fail_closed:
                raise RuntimeError(
                    f"Strict bastion termination did not converge in {stack_name}"
                ) from exc
            logger.warning("Timed out waiting for bastion termination in %s: %s", stack_name, exc)

        remaining_enis = self._wait_for_bastion_network_interfaces(ec2, eni_ids)
        if remaining_enis:
            message = (
                f"{len(remaining_enis)} bastion network interface(s) in {stack_name} "
                f"have not released: {', '.join(sorted(remaining_enis))}"
            )
            if fail_closed:
                raise RuntimeError(message)
            print(f"  Warning: {message}. The destroy retry will check again.")
        return len(instance_ids)

    @staticmethod
    def _wait_for_bastion_network_interfaces(
        ec2: Any,
        eni_ids: list[str],
        *,
        timeout_seconds: float = 120.0,
        poll_interval_seconds: float = 2.0,
    ) -> set[str]:
        """Wait for terminated bastion ENIs, deleting detached leftovers.

        EC2 normally deletes a primary ENI with its instance. If it becomes
        detached instead, it is safe to delete here because its owning instance
        was selected by the project/VPC bastion filters and termination has
        already been requested.
        """
        import time as _time

        remaining = set(eni_ids)
        deadline = _time.monotonic() + timeout_seconds
        while remaining:
            for eni_id in tuple(remaining):
                try:
                    response = ec2.describe_network_interfaces(NetworkInterfaceIds=[eni_id])
                except ClientError as exc:
                    code = exc.response.get("Error", {}).get("Code")
                    if code == "InvalidNetworkInterfaceID.NotFound":
                        remaining.discard(eni_id)
                        continue
                    logger.warning("Could not inspect bastion ENI %s: %s", eni_id, exc)
                    return remaining
                except Exception as exc:  # cleanup is best-effort
                    logger.warning("Could not inspect bastion ENI %s: %s", eni_id, exc)
                    return remaining

                interfaces = response.get("NetworkInterfaces", [])
                if not interfaces:
                    remaining.discard(eni_id)
                    continue
                if interfaces[0].get("Status") == "available":
                    try:
                        ec2.delete_network_interface(NetworkInterfaceId=eni_id)
                        remaining.discard(eni_id)
                    except ClientError as exc:
                        code = exc.response.get("Error", {}).get("Code")
                        if code == "InvalidNetworkInterfaceID.NotFound":
                            remaining.discard(eni_id)
                        else:
                            logger.debug("Delete of bastion ENI %s failed: %s", eni_id, exc)
                    except Exception as exc:  # retry until timeout
                        logger.debug("Delete of bastion ENI %s failed: %s", eni_id, exc)

            if not remaining or _time.monotonic() >= deadline:
                break
            _time.sleep(poll_interval_seconds)
        return remaining

    def cleanup_eks_security_groups(self) -> None:
        """Clean up EKS-managed security groups across all regional stacks.

        Called between destroy retries to remove orphaned security groups
        that block VPC deletion.
        """
        # Only base regional stacks own an EKS cluster; every other stack
        # (bridges and the analytics stack included) would yield a pseudo-Region.
        regional_stacks = [
            s for s in self.list_stacks() if self._regional_stack_region(s) is not None
        ]
        for stack_name in regional_stacks:
            self._cleanup_eks_security_groups(stack_name)

    def cleanup_orphaned_network_interfaces(self, *, keep_control_plane: bool = False) -> None:
        """Report and clear resources that can block VPC deletion, across all
        regional stacks. Run between destroy retries.

        Generalizes ``cleanup_eks_security_groups`` (which force-deletes the
        ``eks-cluster-sg-*`` security group + its ENIs that EKS leaves behind)
        with a broader sweep: for each regional stack's VPC it enumerates every
        remaining network interface, categorizes them (Global Accelerator / ELB
        / EKS / other), deletes the ones that are safe to remove (detached and
        not service-managed), and prints a friendly summary of what it found and
        what the next retry is waiting on. Service-managed ENIs (Global
        Accelerator, ELB) are released asynchronously by AWS once the endpoint /
        load balancer is gone, so we report them rather than fight them.

        The analytics stack owns a VPC too (SageMaker Studio, EMR Serverless)
        in the API Gateway Region, but no EKS cluster, so a full teardown sweeps
        only its ENIs, in that Region. ``keep_control_plane`` teardowns keep
        the analytics stack standing and leave its VPC alone.
        """
        project_name = self.config.project_name
        for stack_name in self.list_stacks():
            if self._regional_stack_region(stack_name) is not None:
                # Existing behaviour first: clear the EKS cluster SG + its ENIs.
                self._cleanup_eks_security_groups(stack_name)
                # Then report (and safely clear) anything else lingering in the VPC.
                summary = self._summarize_orphaned_enis(stack_name)
            elif not keep_control_plane and _is_analytics_stack(
                stack_name, project_name=project_name
            ):
                summary = self._summarize_orphaned_enis(
                    stack_name, region=self._get_deploy_region(stack_name)
                )
            else:
                continue
            self._print_orphaned_eni_summary(stack_name, summary)

    @staticmethod
    def _classify_orphaned_eni(eni: dict[str, Any]) -> str:
        """Bucket a network interface by which AWS service owns it.

        Uses ``InterfaceType`` first (authoritative for Global Accelerator and
        the load-balancer types) and falls back to the human ``Description``
        string for the EKS / ELB cases that present as a plain ``interface``.
        Returns one of ``global_accelerator`` / ``elb`` / ``eks`` / ``other``.
        """
        itype = str(eni.get("InterfaceType") or "").lower()
        desc = str(eni.get("Description") or "").lower()
        if (
            itype == "global_accelerator_managed"
            or "global_accelerator" in desc
            or "global accelerator" in desc
        ):
            return "global_accelerator"
        if itype in ("load_balancer", "network_load_balancer") or desc.startswith("elb "):
            return "elb"
        if "eks" in desc or "k8s" in desc or "kubernetes" in desc:
            return "eks"
        return "other"

    def _summarize_orphaned_enis(
        self,
        stack_name: str,
        *,
        region: str | None = None,
    ) -> dict[str, int]:
        """Inspect the stack's VPC(s) for lingering ENIs, categorize them, and
        best-effort delete the ones that are safe to remove.

        "Safe to remove" means ``Status == "available"`` (detached) and not
        ``RequesterManaged`` (i.e. not owned by a service like GA / ELB, which
        rejects manual deletion and releases the ENI on its own schedule).

        ``region`` defaults to the one a base regional stack's name encodes;
        any other stack is inspected only in an explicitly given Region.

        Returns a dict of counts: per-category totals plus ``deleted`` and
        ``vpcs``. Wholly best-effort — any AWS error degrades to the counts
        gathered so far rather than raising into the destroy flow.
        """
        import boto3

        region = region or self._regional_stack_region(stack_name)
        summary: dict[str, int] = {
            "global_accelerator": 0,
            "elb": 0,
            "eks": 0,
            "other": 0,
            "deleted": 0,
            "vpcs": 0,
        }
        if region is None:
            return summary
        try:
            ec2 = boto3.client("ec2", region_name=region)
            vpcs = ec2.describe_vpcs(
                Filters=[{"Name": "tag:aws:cloudformation:stack-name", "Values": [stack_name]}]
            ).get("Vpcs", [])
        except Exception as e:
            logger.debug("ENI sweep: VPC lookup failed for %s: %s", stack_name, e)
            return summary

        for vpc in vpcs:
            summary["vpcs"] += 1
            vpc_id = vpc.get("VpcId")
            try:
                enis = ec2.describe_network_interfaces(
                    Filters=[{"Name": "vpc-id", "Values": [vpc_id]}]
                ).get("NetworkInterfaces", [])
            except Exception as e:
                logger.debug("ENI sweep: describe ENIs failed for %s: %s", vpc_id, e)
                continue

            for eni in enis:
                summary[self._classify_orphaned_eni(eni)] += 1
                detached = eni.get("Status") == "available"
                service_managed = bool(eni.get("RequesterManaged", False))
                if detached and not service_managed:
                    eni_id = eni.get("NetworkInterfaceId")
                    try:
                        ec2.delete_network_interface(NetworkInterfaceId=eni_id)
                        summary["deleted"] += 1
                        logger.debug("ENI sweep: deleted detached ENI %s in %s", eni_id, vpc_id)
                    except Exception as e:
                        logger.debug("ENI sweep: delete of %s failed: %s", eni_id, e)
        return summary

    @staticmethod
    def _print_orphaned_eni_summary(stack_name: str, summary: dict[str, int]) -> None:
        """Print a friendly summary of what the ENI sweep found and handled."""
        categories = (
            ("global_accelerator", "Global Accelerator-managed"),
            ("elb", "ELB-managed"),
            ("eks", "EKS-managed"),
            ("other", "other"),
        )
        total = sum(summary.get(key, 0) for key, _ in categories)
        if total == 0:
            return
        breakdown = ", ".join(
            f"{summary[key]} {label}" for key, label in categories if summary.get(key)
        )
        print(f"  {stack_name}: {total} network interface(s) still in the VPC ({breakdown}).")
        if summary.get("deleted"):
            print(f"    Removed {summary['deleted']} detached interface(s).")
        remaining = total - summary.get("deleted", 0)
        if remaining > 0:
            print(
                f"    {remaining} still held by AWS — Global Accelerator / ELB release these "
                "asynchronously once the endpoint and load balancer are gone; the next retry "
                "proceeds once they drain."
            )

    def _cleanup_eks_security_groups(
        self,
        stack_name: str,
        *,
        region: str | None = None,
        security_group_id: str | None = None,
        vpc_id: str | None = None,
    ) -> dict[str, Any]:
        """Delete empty EKS SGs, optionally by one exact preauthorized ID."""
        import boto3

        stack_region = self._regional_stack_region(stack_name)
        region = region or stack_region
        cluster_name = stack_name
        outcome: dict[str, Any] = {
            "stack": stack_name,
            "region": region,
            "security_group_id": security_group_id,
            "inspected": 0,
            "deleted": [],
            "blocked_by_enis": [],
            "errors": [],
        }
        if stack_region is None:
            # Only a base regional stack owns an EKS cluster security group.
            outcome["skipped"] = "not-a-regional-stack"
            return outcome

        try:
            ec2 = boto3.client("ec2", region_name=region)
            try:
                if security_group_id:
                    response = ec2.describe_security_groups(GroupIds=[security_group_id])
                else:
                    response = ec2.describe_security_groups(
                        Filters=[
                            {
                                "Name": "group-name",
                                "Values": [f"eks-cluster-sg-{cluster_name}-*"],
                            },
                            # The name prefix also matches the group of any
                            # cluster whose name extends this one (gco-us-east-1
                            # and gco-us-east-1-dev); EKS tags each cluster
                            # security group with its own cluster's exact name.
                            {
                                "Name": "tag:aws:eks:cluster-name",
                                "Values": [cluster_name],
                            },
                        ]
                    )
            except ClientError as exc:
                if (
                    security_group_id
                    and exc.response.get("Error", {}).get("Code") == "InvalidGroup.NotFound"
                ):
                    outcome["absent"] = True
                    return outcome
                raise

            for security_group in response.get("SecurityGroups", []):
                if not security_group_id and not _is_eks_cluster_security_group(
                    security_group, cluster_name
                ):
                    # Never delete by name alone, whatever the filter returned.
                    continue
                outcome["inspected"] += 1
                group_id = str(security_group["GroupId"])
                group_name = str(security_group.get("GroupName", ""))
                if security_group_id and group_id != security_group_id:
                    raise RuntimeError(
                        f"EC2 returned changed security-group identity for {security_group_id}"
                    )
                if vpc_id and str(security_group.get("VpcId") or "") != vpc_id:
                    raise RuntimeError(
                        f"Security group {group_id} no longer belongs to exact VPC {vpc_id}"
                    )
                interfaces = ec2.describe_network_interfaces(
                    Filters=[{"Name": "group-id", "Values": [group_id]}]
                ).get("NetworkInterfaces", [])
                if interfaces:
                    outcome["blocked_by_enis"].append(
                        {
                            "group_id": group_id,
                            "group_name": group_name,
                            "network_interface_ids": sorted(
                                str(interface.get("NetworkInterfaceId") or "")
                                for interface in interfaces
                                if interface.get("NetworkInterfaceId")
                            ),
                        }
                    )
                    logger.debug(
                        "Waiting for AWS to release %d EKS-managed ENI(s) from %s",
                        len(interfaces),
                        group_name,
                    )
                    continue
                try:
                    ec2.delete_security_group(GroupId=group_id)
                    outcome["deleted"].append({"group_id": group_id, "group_name": group_name})
                    print(f"  Cleaned up empty EKS security group: {group_name} ({group_id})")
                except ClientError as exc:
                    if exc.response.get("Error", {}).get("Code") == "InvalidGroup.NotFound":
                        outcome["absent"] = True
                        continue
                    outcome["errors"].append(
                        {"group_id": group_id, "error": f"{type(exc).__name__}: {exc}"}
                    )
                except Exception as exc:
                    outcome["errors"].append(
                        {"group_id": group_id, "error": f"{type(exc).__name__}: {exc}"}
                    )
        except Exception as exc:
            outcome["errors"].append({"error": f"{type(exc).__name__}: {exc}"})
            logger.debug("EKS security group cleanup for %s failed: %s", stack_name, exc)
        return outcome

    def _start_eks_sg_watchdog(
        self,
        stack_name: str,
        stop_event: Event,
        *,
        region: str | None = None,
        security_group_id: str | None = None,
        vpc_id: str | None = None,
    ) -> Thread:
        """Start a background thread that polls for orphaned EKS security groups.

        EKS creates an ``eks-cluster-sg-<cluster-name>-*`` security group that
        is owned by the EKS service (not CloudFormation). The watchdog observes
        it throughout regional teardown and removes it only after AWS has
        released every attached ENI. Service-managed interfaces are never
        detached or deleted by the CLI.

        The thread exits when ``stop_event`` is set by the orchestrator at
        the end of the regional phase.
        """

        def _watchdog() -> None:
            while not stop_event.is_set():
                try:
                    self._cleanup_eks_security_groups(
                        stack_name,
                        region=region,
                        security_group_id=security_group_id,
                        vpc_id=vpc_id,
                    )
                except Exception as e:
                    logger.debug(
                        "EKS SG watchdog tick for %s failed (non-fatal): %s",
                        stack_name,
                        e,
                    )
                # ``wait`` returns immediately when the event is set, so this
                # doubles as the sleep-and-shutdown-check in one call.
                stop_event.wait(timeout=30)

        thread = Thread(
            target=_watchdog,
            name=f"eks-sg-watchdog-{stack_name}",
            daemon=True,
        )
        thread.start()
        return thread


def _is_eks_cluster_security_group(security_group: Mapping[str, Any], cluster_name: str) -> bool:
    """Whether EKS tagged ``security_group`` as the cluster security group of ``cluster_name``.

    EKS sets ``aws:eks:cluster-name`` on the group it creates and restores the
    tag when it is removed; the ``aws:`` prefix is reserved, so no user or
    other tool can set it.
    """
    return any(
        tag.get("Key") == "aws:eks:cluster-name" and tag.get("Value") == cluster_name
        for tag in security_group.get("Tags") or []
    )
