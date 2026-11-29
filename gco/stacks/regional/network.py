"""VPC Flow Logs and the VPC endpoints of the regional stack.

``GCORegionalStack.__init__`` creates the VPC itself; this mixin adds the flow
log (CloudWatch Logs, 30-day retention) and the gateway and interface
endpoints ``cdk.json`` ``vpc_endpoints`` selects.
"""

from __future__ import annotations

from aws_cdk import RemovalPolicy
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_iam as iam
from aws_cdk import aws_logs as logs

from gco.stacks.regional.base import RegionalStackBase

#: cdk.json ``vpc_endpoints`` service keys → CDK endpoint services. The key
#: sets are pinned to ``ConfigLoader``'s validation lists by
#: ``tests/test_regional_stack.py`` so a name the loader accepts always maps.
_GATEWAY_ENDPOINT_SERVICES: dict[str, ec2.GatewayVpcEndpointAwsService] = {
    "s3": ec2.GatewayVpcEndpointAwsService.S3,
    "dynamodb": ec2.GatewayVpcEndpointAwsService.DYNAMODB,
}


_INTERFACE_ENDPOINT_SERVICES: dict[str, ec2.InterfaceVpcEndpointAwsService] = {
    "sts": ec2.InterfaceVpcEndpointAwsService.STS,
    "ecr.api": ec2.InterfaceVpcEndpointAwsService.ECR,
    "ecr.dkr": ec2.InterfaceVpcEndpointAwsService.ECR_DOCKER,
    "logs": ec2.InterfaceVpcEndpointAwsService.CLOUDWATCH_LOGS,
    "monitoring": ec2.InterfaceVpcEndpointAwsService.CLOUDWATCH_MONITORING,
    "sqs": ec2.InterfaceVpcEndpointAwsService.SQS,
    "ssm": ec2.InterfaceVpcEndpointAwsService.SSM,
    "secretsmanager": ec2.InterfaceVpcEndpointAwsService.SECRETS_MANAGER,
    "kms": ec2.InterfaceVpcEndpointAwsService.KMS,
    "eks": ec2.InterfaceVpcEndpointAwsService.EKS,
    "elasticfilesystem": ec2.InterfaceVpcEndpointAwsService.ELASTIC_FILESYSTEM,
    "bedrock-runtime": ec2.InterfaceVpcEndpointAwsService.BEDROCK_RUNTIME,
    # com.amazonaws.<region>.xray: the traced API services' OTLP span export.
    "xray": ec2.InterfaceVpcEndpointAwsService.XRAY,
}


class NetworkMixin(RegionalStackBase):
    """VPC Flow Logs and the ``vpc_endpoints`` gateway and interface endpoints."""

    def _create_vpc_flow_logs(self) -> None:
        """Create VPC Flow Logs for network traffic monitoring.

        Flow logs capture information about IP traffic going to and from
        network interfaces in the VPC. This is required for security
        monitoring and compliance (HIPAA, SOC2, etc.).
        """
        # Create CloudWatch Log Group for flow logs
        flow_log_group = logs.LogGroup(
            self,
            "VpcFlowLogGroup",
            # log_group_name intentionally omitted - let CDK generate unique name
            retention=logs.RetentionDays.ONE_MONTH,
            removal_policy=RemovalPolicy.DESTROY,
        )

        # Create IAM role for VPC Flow Logs
        flow_log_role = iam.Role(
            self,
            "VpcFlowLogRole",
            assumed_by=iam.ServicePrincipal("vpc-flow-logs.amazonaws.com"),
        )

        flow_log_role.add_to_policy(
            iam.PolicyStatement(
                actions=[
                    "logs:CreateLogStream",
                    "logs:PutLogEvents",
                    "logs:DescribeLogGroups",
                    "logs:DescribeLogStreams",
                ],
                resources=[flow_log_group.log_group_arn, f"{flow_log_group.log_group_arn}:*"],
            )
        )

        # Create VPC Flow Log
        ec2.FlowLog(
            self,
            "VpcFlowLog",
            resource_type=ec2.FlowLogResourceType.from_vpc(self.vpc),
            destination=ec2.FlowLogDestination.to_cloud_watch_logs(flow_log_group, flow_log_role),
            traffic_type=ec2.FlowLogTrafficType.ALL,
        )

    def _create_vpc_endpoints(self) -> None:
        """Create the VPC endpoints selected by ``cdk.json`` ``vpc_endpoints``.

        Gateway endpoints (S3, DynamoDB) are free route-table entries: with
        them, the platform's largest data path — model and dataset pulls,
        checkpoints, MLflow artifacts, cost reports — stops flowing through the
        NAT gateways' per-GB metering and never leaves the VPC. Interface
        endpoints are PrivateLink ENIs billed per AZ-hour, so they are opt-in;
        CDK gives each one a security group admitting HTTPS from the VPC CIDR
        and private DNS, so callers keep using the public service hostnames.

        NetworkPolicy egress is unaffected either way: S3 traffic still
        resolves to public S3 addresses that the route table steers into the
        endpoint, which is why 03-network-policies.yaml allows HTTPS by port
        rather than by destination.
        """
        selection = self.config.get_vpc_endpoints_config()
        self.vpc_gateway_endpoints: dict[str, ec2.GatewayVpcEndpoint] = {}
        self.vpc_interface_endpoints: dict[str, ec2.InterfaceVpcEndpoint] = {}
        for service in selection["gateway"]:
            self.vpc_gateway_endpoints[service] = self.vpc.add_gateway_endpoint(
                f"VpcEndpoint-{service}",
                service=_GATEWAY_ENDPOINT_SERVICES[service],
            )
        for service in selection["interface"]:
            self.vpc_interface_endpoints[service] = self.vpc.add_interface_endpoint(
                f"VpcEndpoint-{service.replace('.', '-')}",
                service=_INTERFACE_ENDPOINT_SERVICES[service],
                subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS),
            )
