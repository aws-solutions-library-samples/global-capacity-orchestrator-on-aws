"""
Regional API Gateway bridge for authenticated access to private regional ALBs.

Every deployment creates this regional bridge so the centralized aggregator has
a reachable, IAM-authenticated path into each regional VPC. Region-pinned CLI
and SDK calls use the same bridge; outside the commercial ``aws`` partition,
where Global Accelerator is omitted, it is the supported workload ingress.

Architecture:
    Aggregator → Regional API Gateway → buffered VPC Lambda → Internal ALB → EKS pods
    Region-pinned caller ─────────────────────────────────┤
                                        └→ streaming VPC Lambda → inference proxy

Security:
    - API Gateway uses AWS-managed TLS and IAM authentication (SigV4)
    - The resource policy names only the aggregator role, for its routes
    - Any other caller in the account needs an identity-based policy that
      allows ``execute-api:Invoke`` on the bridge; callers in other accounts
      are refused
    - Lambda runs inside the VPC with access to the internal ALB
    - Lambda verifies the deployment-local ALB certificate with explicit SNI
    - Lambda adds a short-lived per-request HMAC envelope to the ALB request
    - No public exposure of the ALB or EKS API

Configuration:
    ``api_gateway.regional_api_enabled`` no longer changes this stack. It used
    to add a resource-policy statement admitting every principal of the
    account (always outside ``aws``), which let principals without any
    ``execute-api:Invoke`` permission call the bridge.
"""

from typing import Any

from aws_cdk import (
    CfnOutput,
    Duration,
    RemovalPolicy,
    Stack,
)
from aws_cdk import aws_apigateway as apigateway
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from constructs import Construct

from gco.api_gateway_tls import DEFAULT_TLS_SECURITY_POLICY
from gco.config.config_loader import ConfigLoader
from gco.stacks.api_ip_address_type import DEFAULT_IP_ADDRESS_TYPE, api_ip_address_type
from gco.stacks.api_security_policy import apply_tls_security_policy
from gco.stacks.constants import (
    AGGREGATOR_REGIONAL_API_ROUTES,
    DEFAULT_MAX_REQUEST_BODY_BYTES,
    LAMBDA_NODEJS_RUNTIME,
    LAMBDA_OPENSSL_CONF,
    LAMBDA_PYTHON_RUNTIME,
    api_gateway_auth_secret_name,
    backend_tls_root_ca_parameter_name,
    backend_tls_server_name,
    validated_request_body_limit,
)
from gco.stacks.lambda_assets import lambda_source_code
from gco.stacks.log_retention import retain_execution_log_group

# <pyflowchart-code-diagram> BEGIN - auto-inserted, do not edit
# Flowchart(s) generated from this file:
#   * ``GCORegionalApiGatewayStack.__init__`` -> ``diagrams/code_diagrams/gco/stacks/regional_api_gateway_stack.GCORegionalApiGatewayStack___init__.html``
#     (PNG: ``diagrams/code_diagrams/gco/stacks/regional_api_gateway_stack.GCORegionalApiGatewayStack___init__.png``)
# After changing one of these functions, run ``python diagrams/generate.py --code-only``.
# <pyflowchart-code-diagram> END


class GCORegionalApiGatewayStack(Stack):
    """Regional aggregation bridge, also used for region-pinned calls.

    The VPC Lambda gives the global aggregator a reachable path to one internal
    regional ALB. Other principals of the account call the bridge directly for
    region-pinned operations when their identity-based policy allows
    ``execute-api:Invoke`` on it.

    Attributes:
        api: Regional REST API with IAM authentication.
        proxy_lambda: Buffered VPC Lambda for ``/api/v1/*`` requests.
        inference_proxy_lambda: Response-streaming VPC Lambda for ``/inference/*``.
    """

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        config: ConfigLoader,
        region: str,
        vpc: ec2.IVpc,
        auth_secret_arn: str,
        aggregator_role_arn: str,
        alb_dns_name: str | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        self.config = config
        self.deployment_region = region
        self.vpc = vpc
        self.alb_dns_name = alb_dns_name
        self.auth_secret_arn = auth_secret_arn
        self.aggregator_role_arn = aggregator_role_arn

        # Keep control-plane calls on the established buffered Python proxy and
        # give inference a separate Node.js response-streaming runtime.
        self.proxy_lambda = self._create_vpc_proxy_lambda()
        self.inference_proxy_lambda = self._create_inference_proxy_lambda()

        # Create regional API Gateway
        self.api = self._create_api_gateway()

        # Export outputs
        self._create_outputs()

        # Apply cdk-nag suppressions
        self._apply_nag_suppressions()

    def _apply_nag_suppressions(self) -> None:
        """Apply cdk-nag suppressions for this stack."""
        from gco.stacks.nag_suppressions import apply_all_suppressions

        apply_all_suppressions(
            self,
            stack_type="regional_api_gateway",
            global_region=self.config.get_global_region(),
            project_name=self.config.get_project_name(),
        )

    def _auth_secret_read_resource(self) -> str:
        """IAM resource for reading the backend HMAC auth secret.

        Built from the secret's name, the API Gateway Region, and this
        account, never from ``self.auth_secret_arn``. That argument is a
        cross-stack reference: an ARN built from the secret's name, without the
        random suffix, when this stack is in another Region from the API
        Gateway stack, but a native export
        (``<project>-api-gateway:ExportsOutputRef...``) when it shares that
        Region. A grant built on the export failed ``cdk synth`` there (PR #461;
        issue #125 was the same failure on the regional stack's roles).

        The Region must be the API Gateway's, not the global one: the API
        Gateway stack creates the secret, and ``deployment_regions`` lets the
        two differ, in which case a grant in the global Region denies every
        read. ``-??????`` matches the six random characters Secrets Manager
        appends to the name in the ARN, and no other secret. IAM evaluates the
        request against that full ARN even though, outside the API Gateway
        Region, the Lambdas name the secret by the suffix-less ARN they get in
        ``SECRET_ARN``.
        """
        return (
            f"arn:{self.partition}:secretsmanager:{self.config.get_api_gateway_region()}:"
            f"{self.account}:secret:"
            f"{api_gateway_auth_secret_name(self.config.get_project_name())}-??????"
        )

    def _create_vpc_proxy_lambda(self) -> lambda_.Function:
        """Create VPC Lambda that proxies requests to internal ALB."""
        project_name = self.config.get_project_name()
        backend_tls_config = self.config.get_backend_tls_config()
        root_ca_parameter_name = backend_tls_root_ca_parameter_name(project_name)

        # Create security group for Lambda
        lambda_sg = ec2.SecurityGroup(
            self,
            "ProxyLambdaSg",
            vpc=self.vpc,
            description="Security group for regional API proxy Lambdas",
            allow_all_outbound=True,
        )
        self._proxy_lambda_security_group = lambda_sg

        # Create IAM role for Lambda
        # role_name intentionally omitted - let CDK generate unique name
        lambda_role = iam.Role(
            self,
            "ProxyLambdaRole",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name(
                    "service-role/AWSLambdaVPCAccessExecutionRole"
                )
            ],
        )

        # Grant read access to the auth secret, scoped to its deterministic ARN
        # in the API Gateway Region (see ``_auth_secret_read_resource``).
        lambda_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=[
                    "secretsmanager:GetSecretValue",
                    "secretsmanager:DescribeSecret",
                ],
                resources=[self._auth_secret_read_resource()],
            )
        )

        # The Ingress-created ALB does not exist during CDK synthesis. Resolve
        # its current hostname from the project-scoped SSM registry at request
        # time, then verify that the hostname belongs to this account, region,
        # EKS cluster, and platform Ingress before forwarding any request.
        registry_region = self.config.get_global_region()
        registry_parameter_arn = (
            f"arn:{self.partition}:ssm:{registry_region}:{self.account}:"
            f"parameter/{project_name}/alb-hostname-{self.deployment_region}"
        )
        root_ca_parameter_arn = (
            f"arn:{self.partition}:ssm:{registry_region}:{self.account}:"
            f"parameter/{root_ca_parameter_name.lstrip('/')}"
        )
        lambda_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["ssm:GetParameter"],
                resources=[registry_parameter_arn, root_ca_parameter_arn],
            )
        )
        lambda_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=[
                    "elasticloadbalancing:DescribeLoadBalancers",
                    "elasticloadbalancing:DescribeTags",
                ],
                resources=["*"],
            )
        )

        from gco.stacks.nag_suppressions import acknowledge_nag_findings

        acknowledge_nag_findings(
            lambda_role,
            [
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "ELB DescribeLoadBalancers and DescribeTags do not support "
                        "resource-level scoping. They are read-only and are used only "
                        "to verify that the SSM-registered hostname belongs to this "
                        "account's exact regional GCO cluster and platform Ingress."
                    ),
                    "appliesTo": ["Resource::*"],
                }
            ],
        )

        # Create log group
        # log_group_name intentionally omitted - let CDK generate unique name
        log_group = logs.LogGroup(
            self,
            "ProxyLambdaLogGroup",
            retention=logs.RetentionDays.ONE_WEEK,
            removal_policy=RemovalPolicy.DESTROY,
        )

        # A literal endpoint remains available for isolated stack synthesis and
        # compatibility callers. Production app wiring omits it so replacements
        # are discovered from SSM without requiring an ALB at deploy time.
        environment = {
            "OPENSSL_CONF": LAMBDA_OPENSSL_CONF,
            "SECRET_ARN": self.auth_secret_arn,
            "REGISTRY_REGION": registry_region,
            "TARGET_REGION": self.deployment_region,
            "PROJECT_NAME": project_name,
            "AWS_ACCOUNT_ID": self.account,
            "AWS_URL_SUFFIX": self.url_suffix,
            "BACKEND_TLS_SERVER_NAME": backend_tls_server_name(project_name),
            "BACKEND_TLS_ROOT_CA_PARAMETER": root_ca_parameter_name,
            "BACKEND_TLS_ROOT_CA_REGION": registry_region,
            "BACKEND_TLS_CA_CACHE_TTL_SECONDS": str(backend_tls_config["trust_cache_ttl_seconds"]),
            "BACKEND_TLS_CA_MAX_STALE_SECONDS": str(
                backend_tls_config["trust_cache_max_stale_seconds"]
            ),
        }
        if self.alb_dns_name:
            environment["ALB_ENDPOINT"] = self.alb_dns_name

        # Create Lambda function in VPC
        proxy_lambda = lambda_.Function(
            self,
            "RegionalProxyFunction",
            function_name=f"{project_name}-regional-proxy-{self.deployment_region}",
            runtime=getattr(lambda_.Runtime, LAMBDA_PYTHON_RUNTIME),
            handler="handler.lambda_handler",
            code=lambda_source_code("lambda/regional-api-proxy"),
            timeout=Duration.seconds(29),
            memory_size=256,
            role=lambda_role,
            vpc=self.vpc,
            vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS),
            security_groups=[lambda_sg],
            environment=environment,
            log_group=log_group,
            description=f"Regional API proxy for {self.deployment_region} (VPC Lambda)",
            tracing=lambda_.Tracing.ACTIVE,
        )

        return proxy_lambda

    def _create_inference_proxy_lambda(self) -> lambda_.Function:
        """Create the VPC Lambda that streams inference responses from the ALB."""
        project_name = self.config.get_project_name()
        backend_tls_config = self.config.get_backend_tls_config()
        max_request_body_bytes = validated_request_body_limit(
            self.config.get_manifest_processor_config().get(
                "max_request_body_bytes", DEFAULT_MAX_REQUEST_BODY_BYTES
            )
        )
        registry_region = self.config.get_global_region()
        root_ca_parameter_name = backend_tls_root_ca_parameter_name(project_name)
        registry_parameter_arn = (
            f"arn:{self.partition}:ssm:{registry_region}:{self.account}:"
            f"parameter/{project_name}/alb-hostname-{self.deployment_region}"
        )
        root_ca_parameter_arn = (
            f"arn:{self.partition}:ssm:{registry_region}:{self.account}:"
            f"parameter/{root_ca_parameter_name.lstrip('/')}"
        )

        role = iam.Role(
            self,
            "InferenceStreamingProxyRole",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name(
                    "service-role/AWSLambdaVPCAccessExecutionRole"
                )
            ],
        )
        # The HMAC secret lives in the API Gateway Region, not the global one
        # ``registry_region`` names (see ``_auth_secret_read_resource``).
        role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=[
                    "secretsmanager:GetSecretValue",
                    "secretsmanager:DescribeSecret",
                ],
                resources=[self._auth_secret_read_resource()],
            )
        )
        role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["ssm:GetParameter"],
                resources=[registry_parameter_arn, root_ca_parameter_arn],
            )
        )
        role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=[
                    "elasticloadbalancing:DescribeLoadBalancers",
                    "elasticloadbalancing:DescribeTags",
                ],
                resources=["*"],
            )
        )

        from gco.stacks.nag_suppressions import acknowledge_nag_findings

        acknowledge_nag_findings(
            role,
            [
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "ELB ownership verification and the Lambda VPC/X-Ray APIs do not "
                        "support resource-level scoping. Secret and SSM reads remain "
                        "scoped to this deployment's exact resources."
                    ),
                    "appliesTo": ["Resource::*"],
                }
            ],
        )

        log_group = logs.LogGroup(
            self,
            "InferenceStreamingProxyLogGroup",
            retention=logs.RetentionDays.ONE_WEEK,
            removal_policy=RemovalPolicy.DESTROY,
        )
        return lambda_.Function(
            self,
            "InferenceStreamingProxyFunction",
            function_name=(f"{project_name}-regional-inference-proxy-{self.deployment_region}"),
            runtime=getattr(lambda_.Runtime, LAMBDA_NODEJS_RUNTIME),
            handler="index.handler",
            code=lambda_.Code.from_asset("lambda/inference-streaming-proxy-build"),
            timeout=Duration.minutes(15),
            memory_size=256,
            role=role,
            vpc=self.vpc,
            vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS),
            security_groups=[self._proxy_lambda_security_group],
            environment={
                "ROUTING_MODE": "regional",
                "MAX_REQUEST_BODY_BYTES": str(max_request_body_bytes),
                "SECRET_ARN": self.auth_secret_arn,
                "REGISTRY_REGION": registry_region,
                "TARGET_REGION": self.deployment_region,
                "PROJECT_NAME": project_name,
                "AWS_ACCOUNT_ID": self.account,
                "AWS_URL_SUFFIX": self.url_suffix,
                "BACKEND_TLS_SERVER_NAME": backend_tls_server_name(project_name),
                "BACKEND_TLS_ROOT_CA_PARAMETER": root_ca_parameter_name,
                "BACKEND_TLS_ROOT_CA_REGION": registry_region,
                "BACKEND_TLS_CA_CACHE_TTL_SECONDS": str(
                    backend_tls_config["trust_cache_ttl_seconds"]
                ),
                "BACKEND_TLS_CA_MAX_STALE_SECONDS": str(
                    backend_tls_config["trust_cache_max_stale_seconds"]
                ),
            },
            log_group=log_group,
            description=(
                f"Regional inference response-streaming proxy for {self.deployment_region}"
            ),
            tracing=lambda_.Tracing.ACTIVE,
        )

    def _create_api_gateway(self) -> apigateway.RestApi:
        """Create regional API Gateway with IAM authentication."""
        project_name = self.config.get_project_name()

        # Create CloudWatch log group
        # log_group_name intentionally omitted - let CDK generate unique name
        api_log_group = logs.LogGroup(
            self,
            "ApiGatewayLogs",
            retention=logs.RetentionDays.ONE_MONTH,
            removal_policy=RemovalPolicy.DESTROY,
        )

        api_config = self.config.get_api_gateway_config()
        configured_log_level = str(api_config["log_level"]).upper()
        logging_levels = {
            "OFF": apigateway.MethodLoggingLevel.OFF,
            "ERROR": apigateway.MethodLoggingLevel.ERROR,
            "INFO": apigateway.MethodLoggingLevel.INFO,
        }
        if configured_log_level not in logging_levels:
            raise ValueError(
                "api_gateway.log_level must be one of OFF, ERROR, or INFO; "
                f"got {configured_log_level!r}"
            )

        # Create regional REST API
        ip_address_type = str(api_config.get("ip_address_type", DEFAULT_IP_ADDRESS_TYPE))
        stage_name = "prod"
        api = apigateway.RestApi(
            self,
            "RegionalApi",
            rest_api_name=f"{project_name}-regional-api-{self.deployment_region}",
            description=f"Direct regional API for {project_name} in {self.deployment_region}",
            endpoint_configuration=apigateway.EndpointConfiguration(
                types=[apigateway.EndpointType.REGIONAL],
                ip_address_type=api_ip_address_type(ip_address_type),
            ),
            deploy=True,
            deploy_options=apigateway.StageOptions(
                stage_name=stage_name,
                throttling_rate_limit=api_config["throttle_rate_limit"],
                throttling_burst_limit=api_config["throttle_burst_limit"],
                logging_level=logging_levels[configured_log_level],
                # Never put inference prompts/responses (or other API bodies)
                # into execution logs. Standard access logs and metrics remain.
                data_trace_enabled=False,
                metrics_enabled=api_config["metrics_enabled"],
                tracing_enabled=api_config["tracing_enabled"],
                access_log_destination=apigateway.LogGroupLogDestination(api_log_group),
                access_log_format=apigateway.AccessLogFormat.json_with_standard_fields(
                    caller=True,
                    http_method=True,
                    ip=True,
                    protocol=True,
                    request_time=True,
                    resource_path=True,
                    response_length=True,
                    status=True,
                    user=True,
                ),
            ),
            cloud_watch_role=True,
            # CDK otherwise retains the generated API Gateway account role.
            cloud_watch_role_removal_policy=RemovalPolicy.DESTROY,
        )
        retain_execution_log_group(api, stage_name)
        apply_tls_security_policy(
            api,
            setting=str(api_config.get("tls_security_policy", DEFAULT_TLS_SECURITY_POLICY)),
            region=self.deployment_region,
            edge_optimized=False,
        )

        # The resource policy names only the aggregator execution role, for
        # exactly the routes it fans out to. Every other caller in the account
        # is authorized by its identity-based policy alone: for an
        # IAM-authorized method and a same-account caller, API Gateway allows
        # the request when that policy allows execute-api:Invoke and nothing
        # denies it. No statement admits the account as a whole, so a
        # principal without that permission cannot call the bridge, and
        # callers in other accounts are refused.
        api.add_to_resource_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                principals=[iam.ArnPrincipal(self.aggregator_role_arn)],
                actions=["execute-api:Invoke"],
                resources=[
                    f"execute-api:/*/{method}/{path}"
                    for method, path in AGGREGATOR_REGIONAL_API_ROUTES
                ],
            )
        )

        # Keep control-plane integration semantics unchanged. Inference uses
        # InvokeWithResponseStream and may remain open for API Gateway's full
        # 15-minute streaming integration window; request bodies are buffered.
        control_plane_integration = apigateway.LambdaIntegration(
            self.proxy_lambda, proxy=True, timeout=Duration.seconds(29)
        )
        inference_integration = apigateway.LambdaIntegration(
            self.inference_proxy_lambda,
            proxy=True,
            timeout=Duration.minutes(15),
            response_transfer_mode=apigateway.ResponseTransferMode.STREAM,
        )

        # API Gateway greedy resources do not cross a root segment, so
        # /api/v1/{proxy+} cannot match /inference/{endpoint}/....
        api_resource = api.root.add_resource("api")
        v1_resource = api_resource.add_resource("v1")
        api_proxy_resource = v1_resource.add_resource("{proxy+}")
        inference_resource = api.root.add_resource("inference")
        inference_proxy_resource = inference_resource.add_resource("{proxy+}")

        for method in ["GET", "HEAD", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"]:
            api_proxy_resource.add_method(
                method,
                control_plane_integration,
                authorization_type=apigateway.AuthorizationType.IAM,
                method_responses=[
                    apigateway.MethodResponse(status_code="200"),
                    apigateway.MethodResponse(status_code="400"),
                    apigateway.MethodResponse(status_code="403"),
                    apigateway.MethodResponse(status_code="500"),
                ],
            )

        for method in ["GET", "HEAD", "POST"]:
            inference_proxy_resource.add_method(
                method,
                inference_integration,
                authorization_type=apigateway.AuthorizationType.IAM,
                method_responses=[
                    apigateway.MethodResponse(status_code="200"),
                    apigateway.MethodResponse(status_code="400"),
                    apigateway.MethodResponse(status_code="404"),
                    apigateway.MethodResponse(status_code="500"),
                    apigateway.MethodResponse(status_code="502"),
                ],
            )

        from gco.stacks.nag_suppressions import acknowledge_nag_findings

        acknowledge_nag_findings(
            api.deployment_stage,
            [
                {
                    "id": "AwsSolutions-APIG3",
                    "reason": (
                        "This regional bridge is not a general public API: every method "
                        "requires SigV4, its resource policy names only the exact "
                        "aggregator role, and every other caller needs an identity-based "
                        "execute-api:Invoke permission in this account. A separate WAF "
                        "would duplicate those identity controls."
                    ),
                },
                {
                    "id": "NIST.800.53.R5-APIGWAssociatedWithWAF",
                    "reason": (
                        "Every method of the regional bridge requires SigV4 and an "
                        "execute-api:Invoke permission granted in this account; API Gateway "
                        "rejects other requests before the integration runs."
                    ),
                },
                {
                    "id": "PCI.DSS.321-APIGWAssociatedWithWAF",
                    "reason": (
                        "Every method of the regional bridge requires SigV4 and an "
                        "execute-api:Invoke permission granted in this account; it carries "
                        "no payment-card-specific public surface."
                    ),
                },
            ],
        )

        return api

    def _create_outputs(self) -> None:
        """Export regional API Gateway endpoint."""
        project_name = self.config.get_project_name()

        CfnOutput(
            self,
            "RegionalApiEndpoint",
            value=self.api.url,
            description=f"Regional API Gateway endpoint for {self.deployment_region}",
            export_name=f"{project_name}-regional-api-endpoint-{self.deployment_region}",
        )
