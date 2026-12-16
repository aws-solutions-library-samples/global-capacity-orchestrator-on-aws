#!/usr/bin/env python3
"""
GCO (Global Capacity Orchestrator on AWS) - Multi-Region EKS Auto Mode Platform for AI/ML Workloads

This is the main CDK application entry point that orchestrates the deployment of:
- Global Stack: partition-wide state plus AWS Global Accelerator in the commercial `aws` partition
- API Gateway Stack: Centralized IAM-authenticated entry point
- Regional Stacks: EKS clusters, internal ALBs, and services per region
- Regional API Bridges: SigV4 entry points with VPC Lambdas for aggregation and direct access (optional in `aws`, required elsewhere)
- Monitoring Stack: Cross-region CloudWatch dashboards and alarms
- Optional Analytics Stack: SageMaker Studio and EMR Serverless

Architecture:
    Commercial `aws`: User → API Gateway (IAM Auth) → Global Accelerator → Internal Regional ALB → EKS Services
    Other partitions: User → Regional API Gateway (IAM Auth) → VPC Lambda → Internal Regional ALB → EKS Services
    Aggregator → Regional API Gateway (SigV4) → VPC Lambda → Internal Regional ALB

Usage:
    cdk deploy --all                    # Deploy all stacks
    cdk deploy gco-us-east-1            # Deploy single region
    cdk destroy --all                   # Cleanup all resources
"""

import json
import os
from pathlib import Path

import aws_cdk as cdk
import jsii
from constructs import IConstruct, IValidation

from cli.stacks import cdk_asset_consumer, normalize_staged_asset_modes
from gco.config.config_loader import ConfigLoader
from gco.partitions import describe_gap
from gco.stacks.analytics_stack import GCOAnalyticsStack
from gco.stacks.api_gateway_global_stack import AnalyticsApiConfig, GCOApiGatewayGlobalStack
from gco.stacks.global_stack import GCOGlobalStack
from gco.stacks.log_retention import (
    is_log_retention_provider,
    lambda_log_group_name,
    names_its_log_group,
    retain_log_group,
)
from gco.stacks.monitoring_stack import GCOMonitoringStack
from gco.stacks.nag_suppressions import (
    NagSuppression,
    acknowledge_nag_findings,
    nag_validation_plugins,
)
from gco.stacks.regional_api_gateway_stack import GCORegionalApiGatewayStack
from gco.stacks.regional_persistent_stack import (
    GCORegionalPersistentStack,
    regional_persistent_stack_name,
)
from gco.stacks.regional_stack import GCORegionalStack

# <pyflowchart-code-diagram> BEGIN - auto-inserted, do not edit
# Flowchart(s) generated from this file:
#   * ``main`` -> ``diagrams/code_diagrams/app.main.html``
#     (PNG: ``diagrams/code_diagrams/app.main.png``)
# After changing one of these functions, run ``python diagrams/generate.py --code-only``.
# <pyflowchart-code-diagram> END


# AWS Solutions guidance identifier. Only the GCO *global* stack description is
# prefixed with this string, so a single deployment is attributable to the
# published guidance (SO9707) through one stack.
SOLUTION_ID = "SO9707"
SOLUTION_DESCRIPTION_PREFIX = (
    f"({SOLUTION_ID}) - Guidance for EKS AutoMode Clusters with Global Capacity Orchestrator on AWS"
)


@jsii.implements(cdk.IAspect)
class LambdaTracingAspect:
    """CDK Aspect that sets the X-Ray tracing mode of every Lambda function.

    This catches CDK Provider Framework Lambdas that we don't create directly,
    ensuring every Lambda in the stack has tracing=ACTIVE.

    In a partition where Lambda has no X-Ray integration (the ``lambda_xray``
    gap of ``gco/partitions.py``), ``passthrough_reason`` says why, and every
    function gets PassThrough instead, those GCO creates with
    ``Tracing.ACTIVE`` included, together with an acknowledgment of the
    Serverless pack's LambdaTracing rule that gives the reason.
    """

    def __init__(self, passthrough_reason: str | None = None) -> None:
        self.passthrough_reason = passthrough_reason

    def visit(self, node: IConstruct) -> None:
        if not isinstance(node, cdk.aws_lambda.CfnFunction):
            return
        if self.passthrough_reason is None:
            node.tracing_config = cdk.aws_lambda.CfnFunction.TracingConfigProperty(mode="Active")
            return
        node.tracing_config = cdk.aws_lambda.CfnFunction.TracingConfigProperty(mode="PassThrough")
        acknowledge_nag_findings(
            node,
            [
                NagSuppression(
                    id="Serverless-LambdaTracing",
                    reason=f"{self.passthrough_reason}, so the function runs with PassThrough "
                    "tracing (gco/partitions.py, lambda_xray).",
                )
            ],
        )


@jsii.implements(cdk.IAspect)
class LambdaLogRetentionAspect:
    """CDK Aspect that gives every Lambda function's default log group a retention.

    Lambda writes a function's logs to ``/aws/lambda/<function name>`` unless
    the function sets ``LoggingConfig.LogGroup``, and it creates that group
    with no retention policy, so CloudWatch would keep the events forever.
    The aspect adds one ``LogRetention`` (``gco/stacks/log_retention.py``) for
    that group under each such ``AWS::Lambda::Function``, named by the
    function's ``Ref``, with the cdk.json ``cloudwatch_logs.retention_days``,
    which deletes the group with the stack. That covers the functions GCO does
    not create directly: CDK's custom-resource handlers and providers (S3
    auto-delete, the default security group restriction, the
    ``AwsCustomResource`` singletons, the bucket-notification handler, and,
    through :class:`LateLambdaLogRetention`, the cross-Region export reader
    and writer) are ``aws_lambda.CfnFunction`` resources or plain
    ``CfnResource`` resources of that type, and both are visited.

    The stack's LogRetention function, which the first ``LogRetention``
    creates, is the one function left out. It sets a one-day retention on its
    own log group each time it creates a ``LogRetention``, and a
    ``LogRetention`` for that group could not delete it with the stack: the
    grant would name the function's own name in the role policy the function
    depends on, a circular dependency. Visiting a function twice (a second
    instance of the aspect) adds nothing, and the ``LogRetention`` resources
    are not functions, so the aspect never visits its own additions.
    """

    #: The construct id of the ``LogRetention`` under each function.
    CONSTRUCT_ID = "LogRetention"

    def __init__(self, retention_days: int) -> None:
        self.retention_days = retention_days

    def visit(self, node: IConstruct) -> None:
        if not (
            isinstance(node, cdk.CfnResource)
            and node.cfn_resource_type == "AWS::Lambda::Function"
            and node.node.try_find_child(self.CONSTRUCT_ID) is None
            and not is_log_retention_provider(node)
            and not names_its_log_group(node)
        ):
            return
        retain_log_group(
            node,
            self.CONSTRUCT_ID,
            log_group_name=lambda_log_group_name(node),
            retention_days=self.retention_days,
        )


@jsii.implements(IValidation)
class LateLambdaLogRetention:
    """Applies a ``LambdaLogRetentionAspect`` to the functions CDK adds after Aspects run.

    CDK creates the functions behind cross-Region references (the
    ``Custom::CrossRegionExportWriter`` in each producing stack and the
    ``Custom::CrossRegionExportReader`` in the consuming one) while it
    resolves references, which it does after every Aspect has run, so no
    Aspect sees them. CDK validates the construct tree after that step and
    before it renders the templates; this validation reports no error and
    visits every construct with the aspect once more. The aspect skips the
    functions it already covered, so only those late functions gain a
    ``LogRetention``.
    """

    def __init__(self, root: IConstruct, aspect: LambdaLogRetentionAspect) -> None:
        self.root = root
        self.aspect = aspect

    def validate(self) -> list[str]:
        for node in self.root.node.find_all():
            self.aspect.visit(node)
        return []


@jsii.implements(cdk.IAspect)
class LambdaPermissionOrderAspect:
    """CDK Aspect that has CloudFormation change one function's permissions one at a time.

    API Gateway's ``LambdaIntegration`` adds two ``AWS::Lambda::Permission``
    resources for each method (the stage's and the console test invoke's), so
    the regional API bridge's control-plane function carries 14 and the API
    Gateway stack's functions 26 between them. CloudFormation creates and
    deletes resources that do not depend on each other in parallel, and
    Lambda refuses a second concurrent change to one function's resource
    policy with ``ResourceConflictException`` ("The function could not be
    updated due to a concurrent update operation"). From December 2026 that
    failed the first delete of every regional API stack: ``gco upgrade`` and
    ``gco stacks destroy-all`` had to try again.

    The aspect makes each permission of a function depend on the one before it
    in the same stack, in construct order, so CloudFormation creates them, and
    deletes them in reverse, one after another. Only ``DependsOn`` changes:
    every permission keeps its logical ID and properties, so an in-place
    deploy updates none of them.
    """

    def __init__(self) -> None:
        self._previous: dict[tuple[str, str], cdk.aws_lambda.CfnPermission] = {}

    def visit(self, node: IConstruct) -> None:
        if not isinstance(node, cdk.aws_lambda.CfnPermission):
            return
        stack = cdk.Stack.of(node)
        function = json.dumps(stack.resolve(node.function_name), sort_keys=True)
        key = (stack.node.path, function)
        previous = self._previous.get(key)
        if previous is not None:
            node.node.add_dependency(previous)
        self._previous[key] = node


def add_app_aspects(app: cdk.App, config: ConfigLoader) -> None:
    """Register the app's Aspects: X-Ray tracing and log retention for every
    Lambda function, and one-at-a-time changes to each function's permissions.

    ``main()`` and the test suites' full-app builder share this, so every
    synthesis they run carries the same tracing settings, the same
    ``LogRetention`` resources and the same permission order.
    """
    lambda_xray = config.partition_gap("lambda_xray")
    cdk.Aspects.of(app).add(
        LambdaTracingAspect(
            None
            if lambda_xray is None
            else describe_gap(lambda_xray, config.get_deployment_partition())
        )
    )
    log_retention = LambdaLogRetentionAspect(config.get_cloudwatch_logs_config()["retention_days"])
    cdk.Aspects.of(app).add(log_retention)
    app.node.add_validation(LateLambdaLogRetention(app, log_retention))
    cdk.Aspects.of(app).add(LambdaPermissionOrderAspect())


@cdk_asset_consumer(Path(__file__).resolve().parent)
def main() -> None:
    """
    Main application entry point.

    Creates and configures all CDK stacks with proper dependencies:
    1. Global stack (shared state plus optional Global Accelerator) - must be created first
    2. API Gateway stack - uses Global Accelerator DNS only when available
    3. Regional stacks - depend on both global stacks
    4. Regional API bridges - depend on their matching regional stack
       (direct caller access is optional in `aws` and required elsewhere)
    5. Monitoring stack - depends on all regional stacks
    6. Optional analytics stack - feeds Studio routes into the API Gateway stack
    7. Optional per-Region persistent buckets - control-plane stacks the
       regional stacks depend on, which gco upgrade leaves standing
    """
    app = cdk.App()

    # Enable cdk-nag compliance rule packs. These validate the synthesized
    # CloudFormation templates against security best practices. Any violations
    # that aren't explicitly acknowledged (see nag_suppressions.py) are written
    # to the cloud assembly's policy-validation report.
    # Note: These are rule packs, not certifications — passing cdk-nag does not
    # make the deployment automatically compliant with these frameworks.

    # Register the five rule packs (AWS Solutions, HIPAA, NIST 800-53 R5,
    # PCI DSS 3.2.1, Serverless) as CDK policy-validation plugins. Each pack
    # reads the acknowledgment metadata written by ``acknowledge_nag_findings``
    # natively, so the packs run directly.
    cdk.Validations.of(app).add_plugins(*nag_validation_plugins(app, verbose=True))

    # Load configuration from cdk.json
    config = ConfigLoader(app)

    # The X-Ray tracing and log retention aspects must run before the nag
    # packs *see* the templates. In cdk-nag v3 the packs are
    # IPolicyValidationPlugins that validate the synthesized templates AFTER
    # every Aspect has run, so tracing=Active is already set, and every
    # LogRetention exists, by the time the packs check them.
    add_app_aspects(app, config)

    # Get configuration values
    project_name = config.get_project_name()
    deployment_regions = config.get_deployment_regions()
    tags = config.get_tags()

    # Extract region configurations
    global_region = deployment_regions["global"]
    api_gateway_region = deployment_regions["api_gateway"]
    monitoring_region = deployment_regions["monitoring"]
    regional_regions = deployment_regions["regional"]
    api_gateway_config = config.get_api_gateway_config()
    manifest_processor_config = config.get_manifest_processor_config()

    # Apply common tags to all stacks
    for key, value in tags.items():
        cdk.Tags.of(app).add(key, value)

    # Resolve the target AWS account for every stack. Deploying (or even
    # synthesizing against real infrastructure) requires valid credentials, so
    # the CDK CLI populates CDK_DEFAULT_ACCOUNT from the active identity. Pairing
    # it with each stack's region makes the stacks *environment-specific*, which
    # is what lets CDK's availability-zones context provider look up the real AZ
    # list for the account+region. The regional VPC relies on that lookup to
    # place a subnet in every AZ (regional_stack.py uses max_azs=99). When the
    # variable is unset — e.g. an environment-agnostic ``cdk synth`` in CI — this
    # is None and stacks stay agnostic exactly as before.
    account = os.environ.get("CDK_DEFAULT_ACCOUNT")

    # Create global resources. Global Accelerator itself is included only in
    # the commercial ``aws`` partition; the shared data plane remains
    # available everywhere through regional IAM-authenticated API bridges.
    global_stack = GCOGlobalStack(
        app,
        f"{project_name}-global",
        config=config,
        env=cdk.Environment(account=account, region=global_region),
        description=f"{SOLUTION_DESCRIPTION_PREFIX} - Shared global resources for GCO (Global Capacity Orchestrator on AWS)",
    )

    # Create global API Gateway stack (authenticated entry point)
    api_gateway_stack = GCOApiGatewayGlobalStack(
        app,
        f"{project_name}-api-gateway",
        global_accelerator_dns=global_stack.get_accelerator_dns_name(),
        project_name=project_name,
        api_gateway_config=api_gateway_config,
        registry_region=global_region,
        certificate_regions=regional_regions,
        backend_tls_config=config.get_backend_tls_config(),
        max_request_body_bytes=manifest_processor_config.get("max_request_body_bytes", 1_048_576),
        monitoring_region=monitoring_region,
        env=cdk.Environment(account=account, region=api_gateway_region),
        description="Global API Gateway with IAM authentication",
    )
    api_gateway_stack.add_stack_dependency(global_stack)

    # Create regional stacks for each configured region
    persistent_bucket_enabled = config.get_regional_persistent_bucket_config()["enabled"]
    regional_stacks = []
    for region in regional_regions:
        regional_stack = GCORegionalStack(
            app,
            f"{project_name}-{region}",
            config=config,
            region=region,
            auth_secret_arn=api_gateway_stack.secret.secret_arn,
            env=cdk.Environment(account=account, region=region),
            description=f"Regional resources for {region} - EKS cluster, ALB, and services",
        )

        # Add dependencies
        regional_stack.add_stack_dependency(global_stack)
        regional_stack.add_stack_dependency(api_gateway_stack)
        regional_stacks.append(regional_stack)

        # The Region's persistent bucket is its own control-plane stack, so a
        # gco upgrade, which destroys the regional stack, leaves it standing.
        # The regional stack reads its identity from SSM at deploy time.
        if persistent_bucket_enabled:
            persistent_stack = GCORegionalPersistentStack(
                app,
                regional_persistent_stack_name(project_name, region),
                config=config,
                region=region,
                env=cdk.Environment(account=account, region=region),
                description=f"Persistent bucket for {region} that survives gco upgrade",
            )
            regional_stack.add_stack_dependency(persistent_stack)

        # Every region gets an IAM-authenticated API bridge so the centralized
        # aggregator can reach the private ALB through a VPC-attached Lambda.
        # Region-pinned calls use the same bridge (the workload ingress outside
        # ``aws``); callers other than the aggregator need their own
        # identity-based execute-api:Invoke permission.
        regional_api_stack = GCORegionalApiGatewayStack(
            app,
            f"{project_name}-regional-api-{region}",
            config=config,
            region=region,
            vpc=regional_stack.vpc,
            auth_secret_arn=api_gateway_stack.secret.secret_arn,
            aggregator_role_arn=api_gateway_stack.aggregator_role.role_arn,
            env=cdk.Environment(account=account, region=region),
            description=f"Regional aggregation and workload bridge for {region}",
        )
        regional_api_stack.add_stack_dependency(regional_stack)

    # Create monitoring stack
    monitoring_stack = GCOMonitoringStack(
        app,
        f"{project_name}-monitoring",
        config=config,
        global_stack=global_stack,
        regional_stacks=regional_stacks,
        api_gateway_stack=api_gateway_stack,
        env=cdk.Environment(account=account, region=monitoring_region),
        description="Cross-region monitoring and observability for GCO (Global Capacity Orchestrator on AWS)",
    )

    # Add dependencies on all regional stacks
    for regional_stack in regional_stacks:
        monitoring_stack.add_stack_dependency(regional_stack)

    # Optionally instantiate the analytics stack when explicitly enabled via
    # cdk.json. The stack lives in the API gateway region so the
    # presigned-URL Lambda can be wired into the existing /studio/* API
    # Gateway routes without a cross-region hop.
    # When the toggle is off, the stack is skipped entirely so cdk synth
    # emits no SageMaker, EMR Serverless, or Cognito resources.
    if config.get_analytics_enabled():
        # Note: we intentionally do NOT pass ``api_gateway_secret_arn``
        # here. That kwarg is reserved for future auth wiring and is not
        # consumed by any CloudFormation resource. Passing the secret
        # ARN (a cross-stack token) would force an implicit
        # ``analytics_stack → api_gateway_stack`` dependency, which
        # would deadlock against the reverse dependency we add below
        # (api_gateway_stack needs the presigned-URL Lambda ARN).
        analytics_stack = GCOAnalyticsStack(
            app,
            f"{project_name}-analytics",
            config=config,
            env=cdk.Environment(account=account, region=api_gateway_region),
            description="Optional ML and analytics environment (SageMaker Studio, EMR Serverless, Cognito)",
        )
        analytics_stack.add_stack_dependency(global_stack)

        # Wire the analytics stack's presigned-URL Lambda into the API
        # Gateway stack via a mutator. The API gateway stack was already
        # created above (before the analytics stack) because every
        # regional stack declares a dependency on it; re-ordering the
        # two globals would ripple through the entire stack graph. The
        # mutator lets us defer the /studio/* wiring until both stacks
        # exist without changing the existing dependency chain.
        #
        # ``api_gateway_stack.add_stack_dependency(analytics_stack)`` ensures
        # the analytics stack (and its Lambda) finish deploying before
        # CloudFormation updates the API gateway stack — the Lambda
        # ARN is now a cross-stack reference on the API gateway side.
        analytics_api_config = AnalyticsApiConfig(
            user_pool_arn=analytics_stack.cognito_pool.user_pool_arn,
            presigned_url_lambda=analytics_stack.presigned_url_lambda,
        )
        api_gateway_stack.set_analytics_config(analytics_api_config)
        api_gateway_stack.add_stack_dependency(analytics_stack)

    assembly = app.synth()

    # The CDK CLI zips, builds and uploads the staged asset copies once this
    # process exits. CDK creates their directories under this process's umask
    # and reuses an existing copy as it is, so give every copy the assembly
    # publishes git's modes here, whichever shell ran the synth.
    normalize_staged_asset_modes(assembly.directory)


if __name__ == "__main__":
    main()
