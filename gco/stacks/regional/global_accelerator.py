"""Publication of the Gateway ALB, and its Global Accelerator endpoint where available.

The registration Lambda discovers the ALB the AWS Load Balancer Controller
creates for the Gateway and records it in the global endpoint registry; in
the commercial ``aws`` partition it also registers the ALB with this Region's
Global Accelerator endpoint group. On stack deletion the deregistration
resource removes the registry entry, after the endpoint where there is one.
"""

from __future__ import annotations

from typing import Any, cast

import aws_cdk.aws_eks_v2 as eks
from aws_cdk import CustomResource, Duration, Fn
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import custom_resources as cr

from gco.stacks.constants import LAMBDA_PYTHON_RUNTIME
from gco.stacks.lambda_assets import lambda_source_code
from gco.stacks.regional.base import RegionalStackBase


class GlobalAcceleratorMixin(RegionalStackBase):
    """The ALB registration Lambda and the endpoint deregistration guard."""

    def _alb_hostname_parameter_arn(self) -> str:
        """ARN of this Region's endpoint-registry parameter in the global region."""
        return (
            f"arn:{self.partition}:ssm:{self.config.get_global_region()}:{self.account}:"
            f"parameter/{self.config.get_project_name()}/alb-hostname-{self.deployment_region}"
        )

    @staticmethod
    def _global_accelerator_resource_arns(endpoint_group_arn: str) -> list[str]:
        """The endpoint group and its accelerator, the GA resources one Region touches.

        Endpoint-group actions authorize against the endpoint group's ARN and
        DescribeAccelerator against the accelerator's, which is the endpoint
        group ARN up to ``/listener/`` (the handler derives it the same way).
        """
        return [endpoint_group_arn, Fn.select(0, Fn.split("/listener/", endpoint_group_arn))]

    def _create_ga_registration_lambda(self) -> None:
        """Create the exact Gateway ALB discovery and endpoint-publication Lambda.

        Every partition uses this function to discover ``gco-system/gco-gateway``
        and publish its internal ALB hostname to the regional SSM registry.
        Commercial partitions additionally pass an endpoint-group ARN so the
        same exact ALB is registered with Global Accelerator.
        """
        project_name = self.config.get_project_name()

        # Create Lambda function for GA registration using external handler
        ga_registration_lambda = lambda_.Function(
            self,
            "GaRegistrationFunction",
            runtime=getattr(lambda_.Runtime, LAMBDA_PYTHON_RUNTIME),
            handler="handler.lambda_handler",
            code=lambda_source_code("lambda/ga-registration"),
            timeout=Duration.minutes(15),  # Max Lambda timeout; handler uses 14 min budget
            memory_size=256,
            vpc=self.vpc,
            vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS),
            environment={
                "CLUSTER_NAME": self.cluster.cluster_name,
                "REGION": self.deployment_region,
            },
            tracing=lambda_.Tracing.ACTIVE,
        )

        # Grant permissions
        ga_registration_lambda.add_to_role_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["eks:DescribeCluster"],
                resources=[self.cluster.cluster_arn],
            )
        )
        ga_registration_lambda.add_to_role_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=[
                    "elasticloadbalancing:DescribeLoadBalancers",
                    "elasticloadbalancing:DescribeTags",  # Required for tag-based ALB detection
                ],
                resources=["*"],
            )
        )
        # The endpoint registry is one parameter per Region, written on
        # registration and removed on cleanup; the handler never reads it.
        ga_registration_lambda.add_to_role_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["ssm:PutParameter", "ssm:DeleteParameter"],
                resources=[self._alb_hostname_parameter_arn()],
            )
        )

        # Retain the access entry so asynchronous convergence cannot start
        # until the endpoint publisher can read the exact Gateway object.
        ga_registration_role = cast(iam.IRole, ga_registration_lambda.role)
        self.ga_registration_access_entry = eks.AccessEntry(
            self,
            "GaRegistrationLambdaAccessEntry",
            cluster=self.cluster,  # type: ignore[arg-type]
            principal=ga_registration_role.role_arn,
            access_policies=[
                eks.AccessPolicy.from_access_policy_name(
                    "AmazonEKSClusterAdminPolicy", access_scope_type=eks.AccessScopeType.CLUSTER
                )
            ],
        )

        # Allow the Lambda (and only the Lambda) to reach the EKS API: its
        # CDK-created security group is the source, like the kubectl-applier
        # and Helm installer rules, not the whole VPC CIDR.
        self.cluster.cluster_security_group.add_ingress_rule(
            peer=ga_registration_lambda.connections.security_groups[0],
            connection=ec2.Port.tcp(443),
            description="Allow GA registration Lambda to access EKS API",
        )

        # Global Accelerator exists only in supported partitions. Resolve its
        # endpoint group lazily there; regional endpoint publication itself is
        # unconditional and needs no GA lookup.
        self.endpoint_group_arn: str | None = None
        if self.global_accelerator_enabled:
            global_region = self.config.get_global_region()
            self._grant_custom_resource_parameter_read(
                f"/{project_name}/endpoint-group-{self.deployment_region}-arn"
            )
            get_endpoint_group_arn = cr.AwsCustomResource(
                self,
                "GetEndpointGroupArn",
                on_create=cr.AwsSdkCall(
                    service="SSM",
                    action="getParameter",
                    parameters={
                        "Name": f"/{project_name}/endpoint-group-{self.deployment_region}-arn"
                    },
                    region=global_region,
                    physical_resource_id=cr.PhysicalResourceId.of(
                        f"{project_name}-get-endpoint-group-arn-{self.deployment_region}"
                    ),
                ),
                on_update=cr.AwsSdkCall(
                    service="SSM",
                    action="getParameter",
                    parameters={
                        "Name": f"/{project_name}/endpoint-group-{self.deployment_region}-arn"
                    },
                    region=global_region,
                ),
                role=self.aws_custom_resource_role,
            )
            get_endpoint_group_arn.node.add_dependency(self.aws_custom_resource_role)
            self.endpoint_group_arn = get_endpoint_group_arn.get_response_field("Parameter.Value")
            ga_registration_lambda.add_to_role_policy(
                iam.PolicyStatement(
                    effect=iam.Effect.ALLOW,
                    actions=[
                        "globalaccelerator:AddEndpoints",
                        "globalaccelerator:RemoveEndpoints",
                        "globalaccelerator:UpdateEndpointGroup",
                        "globalaccelerator:DescribeEndpointGroup",
                        # Registration and teardown both read the accelerator
                        # status to poll for DEPLOYED after an endpoint change.
                        "globalaccelerator:DescribeAccelerator",
                    ],
                    resources=self._global_accelerator_resource_arns(self.endpoint_group_arn),
                )
            )

        # Invoked directly by the convergence state machine's final task.
        self.ga_registration_lambda = ga_registration_lambda

        # cdk-nag: ELB Describe access and the tracing grant are the role's
        # only Resource:* statements.
        from gco.stacks.nag_suppressions import acknowledge_nag_findings

        acknowledge_nag_findings(
            ga_registration_lambda,
            [
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "The endpoint-publication Lambda needs "
                        "elasticloadbalancing:DescribeLoadBalancers and DescribeTags to "
                        "resolve the exact Gateway-owned ALB; neither supports "
                        "resource-level permissions. The other Resource:* actions are "
                        "the X-Ray writes CDK adds for active tracing. Global Accelerator "
                        "access is limited to this Region's endpoint group and its "
                        "accelerator, and SSM to this Region's endpoint-registry parameter."
                    ),
                    "appliesTo": ["Resource::*"],
                },
            ],
        )

        # Wire the delete-time teardown guard that deregisters this region's ALB
        # from Global Accelerator before its VPC subnets are deleted.
        self._create_ga_deregistration_resource()

    def _create_ga_deregistration_resource(self) -> None:
        """Create the unconditional endpoint-registry delete guard.

        On stack deletion the guard always removes this region's SSM hostname.
        When an endpoint group exists it first deregisters the ALB and waits for
        Global Accelerator to release its managed ENIs. The resource therefore
        exists in every partition even though the GA portion is optional.
        """
        project_name = self.config.get_project_name()

        # Dedicated Lambda built from the SAME asset as the registration Lambda
        # (it reuses the shared remove/wait helpers, entry point
        # handler.on_delete_event). Deliberately NOT in the VPC: it only calls
        # the public Global Accelerator API and must not create its own ENIs in
        # the VPC it is helping to tear down.
        ga_deregistration_lambda = lambda_.Function(
            self,
            "GaDeregistrationFunction",
            runtime=getattr(lambda_.Runtime, LAMBDA_PYTHON_RUNTIME),
            handler="handler.on_delete_event",
            code=lambda_source_code("lambda/ga-registration"),
            timeout=Duration.minutes(15),  # covers the GA redeploy wait budget
            memory_size=256,
            tracing=lambda_.Tracing.ACTIVE,
        )
        if self.endpoint_group_arn is not None:
            ga_deregistration_lambda.add_to_role_policy(
                iam.PolicyStatement(
                    effect=iam.Effect.ALLOW,
                    actions=[
                        "globalaccelerator:DescribeAccelerator",
                        "globalaccelerator:DescribeEndpointGroup",
                        "globalaccelerator:RemoveEndpoints",
                        "globalaccelerator:UpdateEndpointGroup",
                    ],
                    resources=self._global_accelerator_resource_arns(self.endpoint_group_arn),
                )
            )

        ga_deregistration_lambda.add_to_role_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["ssm:DeleteParameter"],
                resources=[self._alb_hostname_parameter_arn()],
            )
        )

        # Strict live validation retains the exact generation through the
        # provider's final delete invocation; its identity-fenced post-stack
        # cleanup removes it. Ordinary deployments retain DESTROY semantics.
        ga_deregistration_log_group = logs.LogGroup(
            self,
            "GaDeregistrationProviderLogGroup",
            retention=logs.RetentionDays.ONE_WEEK,
            removal_policy=self.provider_log_group_removal_policy,
        )
        ga_deregistration_provider = cr.Provider(
            self,
            "GaDeregistrationProvider",
            on_event_handler=ga_deregistration_lambda,
            log_group=ga_deregistration_log_group,
        )

        deregistration_properties: dict[str, Any] = {
            "Region": self.deployment_region,
            "RegistryRegion": self.config.get_global_region(),
            "ProjectName": project_name,
        }
        if self.endpoint_group_arn is not None:
            deregistration_properties["EndpointGroupArn"] = self.endpoint_group_arn

        ga_deregistration = CustomResource(
            self,
            "GaDeregistration",
            service_token=ga_deregistration_provider.service_token,
            properties=deregistration_properties,
        )

        # Teardown ordering: this deregistration must run BEFORE the VPC (and its
        # public subnets, where Global Accelerator pins its managed ENIs) is
        # deleted. Depending on the VPC means CloudFormation creates the VPC
        # first and — critically — deletes this custom resource first on
        # teardown, releasing the GA ENIs so the subnets can be removed cleanly.
        self.ga_deregistration_resource = ga_deregistration
        ga_deregistration.node.add_dependency(self.vpc)
        ga_deregistration.node.add_dependency(ga_deregistration_log_group)

        # cdk-nag: the tracing grant is the role's only Resource:* statement.
        from gco.stacks.nag_suppressions import acknowledge_nag_findings

        acknowledge_nag_findings(
            ga_deregistration_lambda,
            [
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "The only Resource:* actions are the X-Ray writes CDK adds for "
                        "active tracing. Where Global Accelerator is enabled, the delete "
                        "guard's Global Accelerator actions are limited to this Region's "
                        "endpoint group and its accelerator, and its SSM delete to this "
                        "Region's endpoint-registry parameter."
                    ),
                    "appliesTo": ["Resource::*"],
                },
            ],
        )
