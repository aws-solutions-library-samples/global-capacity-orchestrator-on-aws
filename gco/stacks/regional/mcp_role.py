"""The IAM role the GCO MCP server runs as (``McpServerRole``, ``GCO_MCP_ROLE_ARN``).

Its statements come from ``gco/stacks/mcp_role_permissions.py``.
"""

from __future__ import annotations

from aws_cdk import CfnOutput, Duration
from aws_cdk import aws_eks as eks_l1  # L1 constructs (CfnPodIdentityAssociation)
from aws_cdk import aws_iam as iam

from gco.config.config_loader import read_block_flag
from gco.stacks.regional.base import RegionalStackBase


class McpRoleMixin(RegionalStackBase):
    """The MCP server's role, its EKS access entry and its ARN output."""

    def _create_mcp_role(self) -> None:
        """Create the IAM role the MCP server and the processes it starts run as.

        The MCP server exposes GCO CLI tools to LLM agents. With
        ``GCO_MCP_ROLE_ARN`` set to this role (the ``McpServerRoleArn``
        output), the server assumes it at startup and every ``gco`` and
        ``kubectl`` process it starts runs as the role rather than with the
        ambient credentials of whoever launched the server.

        The permissions cover the tools the server registers with no
        ``GCO_ENABLE_*`` flag, as ``gco/stacks/mcp_role_permissions.py``
        derives them: the read-only AWS calls behind those tools,
        ``execute-api:Invoke`` on the GCO APIs, and job submission to the
        regional job queues. No statement lets the role assume or pass a role,
        so CDK's bootstrap roles are out of its reach, and it cannot write a
        stack, an image, a model or a bucket object. An EKS access entry gives
        it read-only Kubernetes access to this Region's cluster.

        The trust policy names the account (``AccountRootPrincipal``), which
        leaves the decision to IAM: a principal in the account can assume the
        role only when its own identity policy allows ``sts:AssumeRole`` on the
        role's ARN, so grant that to the people and hosts that run the server.

        Operators can disable this component entirely by setting
        ``mcp_server.enabled`` to ``false`` in cdk.json.
        """
        if not read_block_flag(
            self.node.try_get_context("mcp_server"), "mcp_server.enabled", default=True
        ):
            return

        from gco.stacks.mcp_role_permissions import (
            MCP_EKS_ACCESS_POLICY,
            MCP_KUBERNETES_GROUP,
            McpRoleScope,
            mcp_server_role_statements,
            wildcard_resources,
        )
        from gco.stacks.nag_suppressions import acknowledge_nag_findings

        project_name = self.config.get_project_name()
        workload_regions = tuple(self.config.get_regions())
        statements = mcp_server_role_statements(
            McpRoleScope(
                partition=self.partition,
                account=self.account,
                project_name=project_name,
                global_region=self.config.get_global_region(),
                api_regions=tuple(
                    sorted({self.config.get_api_gateway_region(), *workload_regions})
                ),
                workload_regions=workload_regions,
                model_bucket_arn=self.model_bucket_arn,
            )
        )

        self.mcp_server_role = iam.Role(
            self,
            "McpServerRole",
            assumed_by=iam.AccountRootPrincipal(),
            description=(
                "Role the GCO MCP server and its gco and kubectl processes run as "
                "(GCO_MCP_ROLE_ARN): read-only AWS access for the default tools, "
                "execute-api:Invoke on the GCO APIs and job queue submission. "
                "No role assumption or stack, image or model writes."
            ),
            max_session_duration=Duration.hours(12),
        )
        for statement in statements:
            self.mcp_server_role.add_to_policy(statement)

        # Read-only Kubernetes access to this Region's cluster for the
        # kubectl-backed default tools: AmazonEKSViewPolicy (no Secrets, exec,
        # port-forward or writes) plus the group 02-rbac.yaml binds to reading
        # nodes and NodePools, which the view policy does not cover.
        eks_l1.CfnAccessEntry(
            self,
            "McpServerAccessEntry",
            cluster_name=self.cluster.cluster_name,
            principal_arn=self.mcp_server_role.role_arn,
            type="STANDARD",
            kubernetes_groups=[MCP_KUBERNETES_GROUP],
            access_policies=[
                eks_l1.CfnAccessEntry.AccessPolicyProperty(
                    policy_arn=(
                        f"arn:{self.partition}:eks::aws:cluster-access-policy/"
                        f"{MCP_EKS_ACCESS_POLICY}"
                    ),
                    access_scope=eks_l1.CfnAccessEntry.AccessScopeProperty(type="cluster"),
                )
            ],
        )

        # Export the role ARN so operators can set GCO_MCP_ROLE_ARN in their
        # MCP server environment.
        CfnOutput(
            self,
            "McpServerRoleArn",
            value=self.mcp_server_role.role_arn,
            description=(
                "IAM role ARN for the GCO MCP server. Set GCO_MCP_ROLE_ARN to "
                "this value when launching the MCP server so it assumes a "
                "least-privilege role instead of ambient credentials."
            ),
            export_name=f"{project_name}-mcp-server-role-arn-{self.deployment_region}",
        )

        acknowledge_nag_findings(
            self.mcp_server_role,
            [
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "Read-only calls without resource-level permissions (EC2 "
                        "capacity and zone describes, Pricing, Cost Explorer, "
                        "CloudWatch metrics, Logs Insights results, ECR repository "
                        "and registry listings, EFS/FSx describes, SageMaker and "
                        "Service Quotas listings) use Resource:*. The other "
                        "wildcards stay inside GCO: <project>-* stacks, clusters and "
                        "Container Insights log groups, /<project>/ parameters, the "
                        "<project>/ ECR repositories, the capacity-history table's "
                        "indexes, the GCO APIs' prod stage paths, and HyperPod, PCS, "
                        "training-plan, Cognito pool and Bedrock model ARNs, whose "
                        "names are generated ids. Nothing lets the role assume or "
                        "pass a role or write a stack, image, model or object."
                    ),
                    "appliesTo": wildcard_resources(statements),
                },
            ],
        )
