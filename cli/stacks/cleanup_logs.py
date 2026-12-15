"""Teardown cleanup: the CloudWatch log groups the services create outside CloudFormation.

The names are derived from each stack's own resources while the stacks still
exist, and the groups are deleted only for stacks whose deletion succeeded.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import Any

from botocore.exceptions import ClientError

from .base import logger
from .cloudformation import CloudFormationMixin


class LogGroupCleanupMixin(CloudFormationMixin):
    """Delete the log groups the stacks' services created on their own."""

    # ------------------------------------------------------------------
    # Implicit log-group cleanup (non-strict destroy only)
    # ------------------------------------------------------------------
    #
    # CloudFormation only deletes the log groups it modeled. Lambda default
    # groups (``/aws/lambda/<function>``), the EKS control-plane group
    # (``/aws/eks/<cluster>/cluster``), the Container Insights groups
    # (``/aws/containerinsights/<cluster>/…``), the API Gateway execution-log
    # groups (``API-Gateway-Execution-Logs_<rest api id>/<stage>``) and a
    # SageMaker HyperPod cluster's node-log group
    # (``/aws/sagemaker/Clusters/<name>/<id>``) are created out-of-band by
    # the services themselves. The stacks' ``Custom::LogRetention`` resources
    # delete them with the stack (``gco/stacks/log_retention.py``), but a
    # function or service that writes again during the deletion creates its
    # group anew, and stacks of earlier releases have no such resources.
    # Before those resources existed, ``destroy-all`` used
    # to report success while leaving them behind — a real teardown orphaned
    # 22 of them plus the ephemeral-bastion IAM role/profile, which then
    # failed the live release validation's clean-account baseline gate, and
    # the fourth #502 release attempt's final inventory found the HyperPod
    # group the same way.
    #
    # The cleanup below deletes ONLY exact names derived from the project's
    # own stack resources, captured while the stacks still exist, and only
    # for stacks whose deletion actually succeeded, or for functions an
    # in-place update removed (``_removed_function_log_groups``: the
    # monitoring stack's export reader in a keep-control-plane teardown).
    # It never runs in strict (live-validation) teardowns: the harness
    # checkpoints, tags, and fences its own log-group generations and must
    # remain the single owner of that deletion authority.

    # The service-side patterns implicit log groups follow. An explicit
    # ``AWS::Logs::LogGroup`` resource is deliberately absent here —
    # CloudFormation owns those directly. The one gap, a group Lambda
    # recreates after CloudFormation deleted it, is handled by
    # ``_cleanup_regenerated_log_groups``.
    _EKS_CONTAINER_INSIGHTS_SUFFIXES = ("application", "dataplane", "host", "performance")
    # Where SageMaker HyperPod writes a cluster's node logs:
    # ``/aws/sagemaker/Clusters/<cluster name>/<cluster id>``, created with the
    # cluster and never deleted by the service.
    _HYPERPOD_LOG_GROUP_PREFIX = "/aws/sagemaker/Clusters"
    # Where API Gateway writes the execution logs of a REST API's stage:
    # ``API-Gateway-Execution-Logs_<rest api id>/<stage name>``, created on
    # the first request the stage logs and never deleted by the service.
    _API_GATEWAY_EXECUTION_LOG_GROUP_PREFIX = "API-Gateway-Execution-Logs_"

    @staticmethod
    def _implicit_log_group_names(
        resource_type: str,
        physical_id: str,
        cluster_name: str | None = None,
        stage_names: Collection[str] = (),
    ) -> tuple[str, ...]:
        """Exact implicit log-group names a stack resource creates out-of-band.

        A HyperPod cluster's group carries the cluster *name*, which the
        resource's physical id (the cluster ARN) lacks; the caller passes it
        from ``describe_cluster`` and gets nothing back without it. A REST
        API's execution-log groups carry the names of its stages, which the
        caller passes from the stack's ``AWS::ApiGateway::Stage`` resources.
        Every name starts with the API's own id, so a stage name paired with
        another API of the same stack names a group that does not exist,
        never another API's group.
        """
        if resource_type == "AWS::Lambda::Function":
            return (f"/aws/lambda/{physical_id}",)
        if resource_type == "AWS::EKS::Cluster":
            return (
                f"/aws/eks/{physical_id}/cluster",
                *(
                    f"/aws/containerinsights/{physical_id}/{suffix}"
                    for suffix in LogGroupCleanupMixin._EKS_CONTAINER_INSIGHTS_SUFFIXES
                ),
            )
        if resource_type == "AWS::SageMaker::Cluster" and cluster_name and "/" not in cluster_name:
            cluster_id = physical_id.rsplit("/", 1)[-1]
            if ":cluster/" in physical_id and cluster_id:
                return (
                    f"{LogGroupCleanupMixin._HYPERPOD_LOG_GROUP_PREFIX}/{cluster_name}/{cluster_id}",
                )
        if resource_type == "AWS::ApiGateway::RestApi" and "/" not in physical_id:
            prefix = LogGroupCleanupMixin._API_GATEWAY_EXECUTION_LOG_GROUP_PREFIX
            return tuple(
                f"{prefix}{physical_id}/{stage}"
                for stage in sorted(set(stage_names))
                if stage and "/" not in stage
            )
        return ()

    @staticmethod
    def _hyperpod_cluster_name(region: str, cluster_arn: str) -> str | None:
        """The name of a live HyperPod cluster, or ``None`` when the service cannot say.

        ``describe_cluster`` accepts the ARN. Best-effort like the rest of the
        collection: a cluster the service no longer knows, or a refused read,
        leaves the group unnamed and uncollected rather than blocking the
        destroy.
        """
        import boto3

        try:
            cluster = boto3.client("sagemaker", region_name=region).describe_cluster(
                ClusterName=cluster_arn
            )
        except Exception as exc:  # best-effort collection
            logger.warning("Could not describe HyperPod cluster %s: %s", cluster_arn, exc)
            return None
        name = str(cluster.get("ClusterName") or "")
        return name or None

    def _stack_implicit_log_groups(
        self, region: str, cloudformation: Any, stack_id: str
    ) -> list[str]:
        """The implicit log-group names of one stack, from the resources it lists by ID.

        A stack lists a resource it has already deleted, physical ID included,
        so this also names what a rolled-back stack's functions logged to.
        """
        paginator = cloudformation.get_paginator("list_stack_resources")
        resources = [
            (str(item.get("ResourceType") or ""), str(item.get("PhysicalResourceId") or ""))
            for page in paginator.paginate(StackName=stack_id)
            for item in page.get("StackResourceSummaries", [])
        ]
        # The physical id of an AWS::ApiGateway::Stage is the stage's
        # name, which its REST API's execution-log group carries.
        stage_names = [
            physical_id
            for resource_type, physical_id in resources
            if resource_type == "AWS::ApiGateway::Stage"
        ]
        names: list[str] = []
        for resource_type, physical_id in resources:
            if not physical_id:
                continue
            cluster_name = (
                self._hyperpod_cluster_name(region, physical_id)
                if resource_type == "AWS::SageMaker::Cluster"
                else None
            )
            names.extend(
                self._implicit_log_group_names(
                    resource_type, physical_id, cluster_name, stage_names
                )
            )
        return sorted(set(names))

    def _collect_implicit_log_groups(self, stacks: Collection[str]) -> dict[str, dict[str, Any]]:
        """Derive per-stack implicit log-group names while the stacks are live.

        Best-effort: a stack that cannot be described or listed is skipped
        with a warning — collection must never block the destroy itself.
        """
        collected: dict[str, dict[str, Any]] = {}
        for stack_name in stacks:
            try:
                target = self._describe_stack_target(stack_name)
                if target is None:
                    continue
                region, cloudformation, stack = target
                names = self._stack_implicit_log_groups(
                    region, cloudformation, str(stack["StackId"])
                )
                if names:
                    collected[stack_name] = {"region": region, "log_groups": names}
            except Exception as exc:  # best-effort collection
                logger.warning("Could not derive implicit log groups for %s: %s", stack_name, exc)
        return collected

    def _cleanup_implicit_log_groups(
        self,
        collected: Mapping[str, Mapping[str, Any]],
        successful_stacks: Collection[str],
    ) -> dict[str, Any]:
        """Delete the exact derived log groups of successfully destroyed stacks.

        A missing group is normal (a Lambda that never logged, or a custom
        ``LoggingConfig`` pointing elsewhere) and is recorded, not retried.
        Every error is recorded and swallowed: cleanup never converts a
        successful destroy into a failure.
        """
        import boto3

        outcome: dict[str, Any] = {"deleted": [], "missing": [], "errors": []}
        clients: dict[str, Any] = {}
        for stack_name in sorted(successful_stacks):
            details = collected.get(stack_name)
            if not details:
                continue
            region = str(details.get("region") or "")
            for name in details.get("log_groups", []):
                try:
                    client = clients.get(region)
                    if client is None:
                        client = boto3.client("logs", region_name=region)
                        clients[region] = client
                    client.delete_log_group(logGroupName=name)
                    outcome["deleted"].append(f"{region}:{name}")
                except ClientError as exc:
                    code = str(exc.response.get("Error", {}).get("Code") or "")
                    if code == "ResourceNotFoundException":
                        outcome["missing"].append(f"{region}:{name}")
                    else:
                        outcome["errors"].append(f"{region}:{name}: {code}")
                except Exception as exc:  # best-effort cleanup
                    outcome["errors"].append(f"{region}:{name}: {type(exc).__name__}: {exc}")
        if outcome["deleted"]:
            print(
                f"  Deleted {len(outcome['deleted'])} implicit CloudWatch log group(s) "
                "left behind by Lambda/EKS/Container Insights/API Gateway/HyperPod."
            )
        for failure in outcome["errors"]:
            logger.warning("Implicit log-group cleanup failed for %s", failure)
        return outcome

    def _collect_stack_identities(self, stacks: Collection[str]) -> dict[str, dict[str, str]]:
        """Each live stack's Region and stack ID, read before deletion.

        A deleted stack can only be read by its ID. Best-effort like the
        log-group collection: a stack that cannot be described is skipped
        with a warning.
        """
        identities: dict[str, dict[str, str]] = {}
        for stack_name in stacks:
            try:
                target = self._describe_stack_target(stack_name)
            except Exception as exc:  # best-effort collection
                logger.warning("Could not read the stack ID of %s: %s", stack_name, exc)
                continue
            if target is not None:
                region, _cloudformation, stack = target
                identities[stack_name] = {"region": region, "stack_id": str(stack["StackId"])}
        return identities

    def _cleanup_regenerated_log_groups(
        self,
        identities: Mapping[str, Mapping[str, str]],
        successful_stacks: Collection[str],
    ) -> dict[str, Any]:
        """Delete explicit log groups that reappeared after CloudFormation deleted them.

        A Lambda function's last log lines can arrive a few seconds after
        CloudFormation has deleted the function's explicit log group, and
        Lambda then creates the group again: untagged, with no retention, and
        owned by no stack. A two-Region teardown left four CDK provider-framework
        log groups behind this way.

        For each deleted stack this reads, by stack ID, the
        ``AWS::Logs::LogGroup`` resources CloudFormation reports as
        ``DELETE_COMPLETE``, and deletes those that exist again. A retained
        group (``DELETE_SKIPPED``) is never touched. Every error is recorded and
        swallowed: cleanup never converts a successful destroy into a failure.
        """
        import boto3

        outcome: dict[str, Any] = {"deleted": [], "errors": []}
        for stack_name in sorted(successful_stacks):
            identity = identities.get(stack_name)
            if not identity:
                continue
            region = str(identity.get("region") or "")
            try:
                cloudformation = boto3.client("cloudformation", region_name=region)
                paginator = cloudformation.get_paginator("list_stack_resources")
                names = [
                    str(item["PhysicalResourceId"])
                    for page in paginator.paginate(StackName=str(identity["stack_id"]))
                    for item in page.get("StackResourceSummaries", [])
                    if item.get("ResourceType") == "AWS::Logs::LogGroup"
                    and item.get("ResourceStatus") == "DELETE_COMPLETE"
                    and item.get("PhysicalResourceId")
                ]
                logs_client = boto3.client("logs", region_name=region)
            except Exception as exc:  # best-effort cleanup
                outcome["errors"].append(f"{region}:{stack_name}: {type(exc).__name__}: {exc}")
                continue
            for name in names:
                try:
                    logs_client.delete_log_group(logGroupName=name)
                except ClientError as exc:
                    code = str(exc.response.get("Error", {}).get("Code") or "")
                    if code != "ResourceNotFoundException":
                        outcome["errors"].append(f"{region}:{name}: {code}")
                except Exception as exc:  # best-effort cleanup
                    outcome["errors"].append(f"{region}:{name}: {type(exc).__name__}: {exc}")
                else:
                    outcome["deleted"].append(f"{region}:{name}")
        if outcome["deleted"]:
            print(
                f"  Deleted {len(outcome['deleted'])} CloudWatch log group(s) that Lambda "
                "recreated after CloudFormation deleted them."
            )
        for failure in outcome["errors"]:
            logger.warning("Regenerated log-group cleanup failed for %s", failure)
        return outcome

    @staticmethod
    def _stack_function_names(cloudformation: Any, stack_id: str) -> set[str]:
        """The names (physical IDs) of a stack's ``AWS::Lambda::Function`` resources."""
        paginator = cloudformation.get_paginator("list_stack_resources")
        return {
            str(item["PhysicalResourceId"])
            for page in paginator.paginate(StackName=stack_id)
            for item in page.get("StackResourceSummaries", [])
            if item.get("ResourceType") == "AWS::Lambda::Function"
            and item.get("PhysicalResourceId")
        }

    def _collect_stack_functions(self, stack_name: str) -> dict[str, Any] | None:
        """A live stack's Region, stack ID and Lambda function names.

        ``None`` when the stack is absent or cannot be read, with a warning for
        the latter: like the log-group collection, this never blocks the
        teardown.
        """
        try:
            target = self._describe_stack_target(stack_name)
            if target is None:
                return None
            region, cloudformation, stack = target
            stack_id = str(stack["StackId"])
            functions = self._stack_function_names(cloudformation, stack_id)
        except Exception as exc:  # best-effort collection
            logger.warning("Could not list the Lambda functions of %s: %s", stack_name, exc)
            return None
        return {"region": region, "stack_id": stack_id, "functions": sorted(functions)}

    def _removed_function_log_groups(
        self, stack_name: str, before: Mapping[str, Any]
    ) -> dict[str, dict[str, Any]]:
        """The log groups of the functions an in-place update removed from a stack.

        ``before`` is what ``_collect_stack_functions`` read ahead of the
        update. CloudFormation deletes a function its template no longer has,
        but not the ``/aws/lambda/<function>`` group Lambda created for it; a
        ``gco upgrade`` left the monitoring stack's cross-region export reader's
        group behind this way. The result has the shape
        ``_cleanup_implicit_log_groups`` takes. It is empty when the update
        removed no function or the stack cannot be read again.
        """
        import boto3

        region = str(before["region"])
        try:
            cloudformation = boto3.client("cloudformation", region_name=region)
            after = self._stack_function_names(cloudformation, str(before["stack_id"]))
        except Exception as exc:  # best-effort collection
            logger.warning("Could not list the Lambda functions of %s: %s", stack_name, exc)
            return {}
        removed = sorted(set(before["functions"]) - after)
        if not removed:
            return {}
        return {
            stack_name: {
                "region": region,
                "log_groups": [f"/aws/lambda/{name}" for name in removed],
            }
        }
