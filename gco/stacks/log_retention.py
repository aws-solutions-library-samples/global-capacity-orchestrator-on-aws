"""Retention for the CloudWatch log groups AWS services create for GCO's resources.

Lambda, EKS, API Gateway, the CloudWatch Observability add-on and SageMaker
HyperPod each create a log group for a resource GCO deploys, outside
CloudFormation and with no retention policy, so CloudWatch would keep its
events forever. :func:`retain_log_group` gives one such group the cdk.json
``cloudwatch_logs.retention_days`` (:mod:`gco.cloudwatch_logs_config`) through
``aws_logs.LogRetention``: a custom resource that creates the group when it
does not exist yet and puts the retention policy on it. Unlike a
``logs.LogGroup`` of the same name it does not fail on a group that already
exists, which every deployment made before this setting has. With
``RemovalPolicy.DESTROY`` it deletes the group when its stack is deleted.

CDK backs every ``LogRetention`` of a stack with one Lambda function at the
stack's top level (:data:`LOG_RETENTION_PROVIDER_ID`), whose role aws-cdk-lib
grants ``logs:PutRetentionPolicy`` and ``logs:DeleteRetentionPolicy`` on
``*``. For a group deleted with the stack, :func:`retain_log_group` grants
``logs:DeleteLogGroup`` on that group alone, in a policy only that group's
``LogRetention`` depends on, and it acknowledges the cdk-nag findings of both
grants. The function sets a one-day retention on its own log group whenever it
creates a ``LogRetention``, so that group needs no ``LogRetention`` of its own
(see ``LambdaLogRetentionAspect`` in ``app.py``).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import cast

from aws_cdk import ArnFormat, CfnResource, Fn, RemovalPolicy, Stack
from aws_cdk import aws_apigateway as apigateway
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from constructs import Construct, IConstruct

from gco.cloudwatch_logs_config import (
    CLOUDWATCH_LOGS_CONTEXT_KEY,
    validate_cloudwatch_logs_config,
)
from gco.stacks.nag_suppressions import (
    NagSuppression,
    acknowledge_nag_findings,
    flatten_cfn_reference,
)

#: The construct id CDK gives the one function behind every ``LogRetention``
#: of a stack (``aws-logs/lib/log-retention.js`` in aws-cdk-lib).
LOG_RETENTION_PROVIDER_ID = "LogRetentionaae0aa3c5b4d4f87b02d85b201efdd8a"

#: ``aws_logs.RetentionDays`` by number of days, for every period
#: :data:`gco.cloudwatch_logs_config.CLOUDWATCH_LOGS_RETENTION_DAYS` allows.
RETENTION_DAYS: dict[int, logs.RetentionDays] = {
    1: logs.RetentionDays.ONE_DAY,
    3: logs.RetentionDays.THREE_DAYS,
    5: logs.RetentionDays.FIVE_DAYS,
    7: logs.RetentionDays.ONE_WEEK,
    14: logs.RetentionDays.TWO_WEEKS,
    30: logs.RetentionDays.ONE_MONTH,
    60: logs.RetentionDays.TWO_MONTHS,
    90: logs.RetentionDays.THREE_MONTHS,
    120: logs.RetentionDays.FOUR_MONTHS,
    150: logs.RetentionDays.FIVE_MONTHS,
    180: logs.RetentionDays.SIX_MONTHS,
    365: logs.RetentionDays.ONE_YEAR,
    400: logs.RetentionDays.THIRTEEN_MONTHS,
    545: logs.RetentionDays.EIGHTEEN_MONTHS,
    731: logs.RetentionDays.TWO_YEARS,
    1096: logs.RetentionDays.THREE_YEARS,
    1827: logs.RetentionDays.FIVE_YEARS,
    2192: logs.RetentionDays.SIX_YEARS,
    2557: logs.RetentionDays.SEVEN_YEARS,
    2922: logs.RetentionDays.EIGHT_YEARS,
    3288: logs.RetentionDays.NINE_YEARS,
    3653: logs.RetentionDays.TEN_YEARS,
}

#: The groups the CloudWatch Observability add-on writes for a cluster:
#: Fluent Bit's ``application``, ``dataplane`` and ``host``, and the
#: CloudWatch agent's ``performance``.
CONTAINER_INSIGHTS_LOG_GROUP_SUFFIXES: tuple[str, ...] = (
    "application",
    "dataplane",
    "host",
    "performance",
)

_RETENTION_POLICY_REASON = (
    "CDK's LogRetention function puts the retention policy on the log groups the "
    "stack's LogRetention resources name and on its own log group. aws-cdk-lib grants "
    "logs:PutRetentionPolicy and logs:DeleteRetentionPolicy on '*' because naming its "
    "own group would make the function depend on itself."
)
_DELETE_LOG_GROUP_REASON = (
    "CDK's LogRetention function deletes this log group when the stack is deleted, and "
    "the grant names only this group. The trailing ':*' is the log-group ARN form "
    "CloudFormation returns and aws-cdk-lib grants; log group names cannot contain ':', "
    "so it matches no other group."
)


def cloudwatch_logs_retention_days(scope: IConstruct) -> int:
    """``cloudwatch_logs.retention_days`` from ``scope``'s CDK context, 30 when absent.

    Raises:
        gco.cloudwatch_logs_config.CloudWatchLogsConfigError: If the block is
            malformed. ``ConfigLoader`` reports the same error first in a
            ``cdk synth``.
    """
    config = validate_cloudwatch_logs_config(
        scope.node.try_get_context(CLOUDWATCH_LOGS_CONTEXT_KEY)
    )
    return config["retention_days"]


def retain_log_group(
    scope: Construct,
    construct_id: str,
    *,
    log_group_name: str,
    retention_days: int,
    removal_policy: RemovalPolicy = RemovalPolicy.DESTROY,
) -> logs.LogRetention:
    """Give the log group ``log_group_name`` a retention of ``retention_days``.

    Creates a ``LogRetention`` under ``scope``, which creates the group when
    it does not exist and, with ``RemovalPolicy.DESTROY`` (the default),
    deletes it with the stack, and acknowledges the cdk-nag findings of the
    grants it needs.

    Args:
        scope: The construct the ``LogRetention`` is created under.
        construct_id: Its construct id, unique under ``scope``.
        log_group_name: The group's name, which may hold tokens.
        retention_days: One of the periods in :data:`RETENTION_DAYS`.
        removal_policy: ``RETAIN`` keeps the group when the stack is deleted.
    """
    stack = Stack.of(scope)
    first_in_stack = stack.node.try_find_child(LOG_RETENTION_PROVIDER_ID) is None
    destroy = removal_policy == RemovalPolicy.DESTROY
    retention = logs.LogRetention(
        scope,
        construct_id,
        log_group_name=log_group_name,
        retention=RETENTION_DAYS[retention_days],
        # DESTROY is set on the resource below rather than here: the
        # construct would grant the deletion in the role policy the
        # provider function depends on (see _grant_log_group_deletion).
        removal_policy=None if destroy else removal_policy,
    )
    provider = stack.node.find_child(LOG_RETENTION_PROVIDER_ID)
    if first_in_stack:
        acknowledge_nag_findings(
            provider,
            [
                NagSuppression(
                    id="AwsSolutions-IAM5",
                    reason=_RETENTION_POLICY_REASON,
                    applies_to=["Resource::*"],
                )
            ],
        )
    if destroy:
        log_retention_resource(retention).add_property_override("RemovalPolicy", "destroy")
        _grant_log_group_deletion(retention, provider, log_group_name)
    return retention


def _grant_log_group_deletion(
    retention: logs.LogRetention, provider: IConstruct, log_group_name: str
) -> None:
    """Let the LogRetention function delete ``log_group_name``, in a policy of its own.

    Given ``RemovalPolicy.DESTROY``, ``LogRetention`` would add this grant to
    the default policy of the function's role, which the function depends on.
    With every group's grant there, the function would depend on each resource
    a group's name refers to, such as every Lambda function a default group is
    named after. The EKS cluster depends on its control-plane group's
    ``LogRetention``, and so on the function, while several of those Lambda
    functions depend on the cluster: a circular dependency CloudFormation
    rejects. Only ``retention`` depends on this policy, so CloudFormation
    deletes the policy after the group, and the function depends on nothing
    a group's name refers to.
    """
    stack = Stack.of(retention)
    arn = stack.format_arn(
        service="logs",
        resource="log-group",
        resource_name=f"{log_group_name}:*",
        arn_format=ArnFormat.COLON_RESOURCE_NAME,
    )
    policy = iam.Policy(
        retention,
        "DeleteLogGroupPolicy",
        roles=[cast(iam.IRole, provider.node.find_child("ServiceRole"))],
        statements=[iam.PolicyStatement(actions=["logs:DeleteLogGroup"], resources=[arn])],
    )
    log_retention_resource(retention).add_resource_dependency(
        cast(CfnResource, policy.node.default_child)
    )
    acknowledge_nag_findings(
        policy,
        [
            NagSuppression(
                id="AwsSolutions-IAM5",
                reason=_DELETE_LOG_GROUP_REASON,
                applies_to=[f"Resource::{flatten_cfn_reference(stack.resolve(arn))}"],
            )
        ],
    )


def log_retention_resource(retention: logs.LogRetention) -> CfnResource:
    """The ``Custom::LogRetention`` resource of ``retention``, to order other resources by."""
    return cast(CfnResource, retention.node.default_child)


def is_log_retention_provider(function: CfnResource) -> bool:
    """Whether ``function`` is the LogRetention function of its stack."""
    stack_path: str = Stack.of(function).node.path
    path: str = function.node.path
    return path == f"{stack_path}/{LOG_RETENTION_PROVIDER_ID}/Resource"


def names_its_log_group(function: CfnResource) -> bool:
    """Whether the ``AWS::Lambda::Function`` ``function`` sets ``LoggingConfig.LogGroup``.

    A function that does logs there, and Lambda creates no
    ``/aws/lambda/<function>`` group for it. ``function`` is an
    ``aws_lambda.CfnFunction`` or, for the functions aws-cdk-lib builds for
    its custom resources, a plain ``CfnResource``.
    """
    if isinstance(function, lambda_.CfnFunction):
        config = function.logging_config
        return (
            isinstance(config, lambda_.CfnFunction.LoggingConfigProperty)
            and config.log_group is not None
        )
    config = function._cfn_properties.get("LoggingConfig")
    return isinstance(config, Mapping) and config.get("LogGroup") is not None


def lambda_log_group_name(function: CfnResource) -> str:
    """``/aws/lambda/<function name>``, the group Lambda writes a function's logs to."""
    return f"/aws/lambda/{function.ref}"


def eks_control_plane_log_group_name(cluster_name: str) -> str:
    """The group EKS writes a cluster's control-plane logs to."""
    return f"/aws/eks/{cluster_name}/cluster"


def container_insights_log_group_name(cluster_name: str, suffix: str) -> str:
    """One of the :data:`CONTAINER_INSIGHTS_LOG_GROUP_SUFFIXES` groups of a cluster."""
    return f"/aws/containerinsights/{cluster_name}/{suffix}"


def api_gateway_execution_log_group_name(rest_api_id: str, stage_name: str) -> str:
    """The group API Gateway writes a REST API stage's execution logs to."""
    return f"API-Gateway-Execution-Logs_{rest_api_id}/{stage_name}"


def retain_execution_log_group(api: apigateway.RestApi, stage_name: str) -> logs.LogRetention:
    """Give the execution-log group of ``api``'s stage ``stage_name`` the cdk.json retention.

    API Gateway creates ``API-Gateway-Execution-Logs_<api id>/<stage>`` on
    the first request it logs, with no retention. The ``LogRetention`` is
    created first, so API Gateway writes into the group it made, and the stage
    depends on it, so CloudFormation deletes the group only after the stage,
    when no request can be logged any more. ``stage_name`` is the literal the
    stage was created with: the stage's own name attribute would make the
    ``LogRetention`` depend on the stage.
    """
    retention = retain_log_group(
        api,
        "ExecutionLogRetention",
        log_group_name=api_gateway_execution_log_group_name(api.rest_api_id, stage_name),
        retention_days=cloudwatch_logs_retention_days(api),
    )
    cast(CfnResource, api.deployment_stage.node.default_child).add_resource_dependency(
        log_retention_resource(retention)
    )
    return retention


def hyperpod_log_group_name(cluster_name: str, cluster_arn: str) -> str:
    """The group SageMaker HyperPod writes a cluster's node logs to.

    ``/aws/sagemaker/Clusters/<cluster name>/<cluster id>``; the id is the last
    path segment of the cluster's ARN (``arn:<partition>:sagemaker:<region>:
    <account>:cluster/<cluster id>``).
    """
    cluster_id = Fn.select(1, Fn.split("/", cluster_arn))
    return f"/aws/sagemaker/Clusters/{cluster_name}/{cluster_id}"
