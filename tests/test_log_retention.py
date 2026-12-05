"""Retention for the CloudWatch log groups AWS services create for GCO's
resources (`gco/stacks/log_retention.py`). `retain_log_group` adds one
`Custom::LogRetention` with the configured period; with the default
`RemovalPolicy.DESTROY` the resource carries `RemovalPolicy: destroy` and
depends on a policy of its own that grants `logs:DeleteLogGroup` on exactly its
group, so the stack's LogRetention function depends on nothing a group's name
refers to (a resource that depends on its group's `LogRetention` while the
named function depends on that resource synthesizes without a circular
dependency, which the shared default policy made); `RETAIN` keeps the group and
grants nothing. The cdk-nag findings of both grants are acknowledged exactly:
a synth with the five rule packs reports nothing. `cloudwatch_logs_retention_days`
reads the context (30 when absent), `RETENTION_DAYS` maps every allowed period,
`names_its_log_group` tells `aws_lambda.CfnFunction` and plain `CfnResource`
functions with a `LoggingConfig.LogGroup` from those without, and the group
names follow Lambda, EKS, Container Insights, API Gateway and HyperPod.
`flatten_cfn_reference` renders values the way cdk-nag prints them.

In the stacks: the regional stack's EKS cluster depends on the `LogRetention`
of its control-plane group and the CloudWatch Observability add-on on the four
Container Insights groups', each REST API stage (global and regional) on its
execution-log group's, all with the context's retention; and every group a
regional stack's `LogRetention` names is one the teardown cleanup
(`cli/stacks/cleanup_logs.py`) and the live release harness
(`scripts/live_release_validation/ownership/log_groups.py`) derive from the
stack's own resources.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock

import aws_cdk as cdk
import pytest
from aws_cdk import RemovalPolicy, assertions
from aws_cdk import aws_apigateway as apigateway
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs

from cli.stacks.cleanup_logs import LogGroupCleanupMixin
from gco.cloudwatch_logs_config import CLOUDWATCH_LOGS_RETENTION_DAYS, CloudWatchLogsConfigError
from gco.stacks import log_retention as lr
from gco.stacks.nag_suppressions import (
    add_iam_suppressions,
    add_lambda_suppressions,
    flatten_cfn_reference,
    nag_validation_plugins,
)
from scripts.live_release_validation.ownership.log_groups import _derived_log_group_names

_REGION = "us-east-1"
_ACK_KEY = cdk.Validations.ACKNOWLEDGED_RULES_METADATA_KEY


def _stack(context: dict[str, Any] | None = None, **app_kwargs: Any) -> cdk.Stack:
    app = cdk.App(context=context or {}, **app_kwargs)
    return cdk.Stack(app, "s", env=cdk.Environment(region=_REGION))


def _resources(stack: cdk.Stack) -> dict[str, dict[str, Any]]:
    resources: dict[str, dict[str, Any]] = assertions.Template.from_stack(stack).to_json()[
        "Resources"
    ]
    return resources


def _of_type(resources: dict[str, dict[str, Any]], type_name: str) -> dict[str, dict[str, Any]]:
    return {key: value for key, value in resources.items() if value["Type"] == type_name}


def _depends_on(resource: dict[str, Any]) -> set[str]:
    depends_on = resource.get("DependsOn", [])
    return {depends_on} if isinstance(depends_on, str) else set(depends_on)


def _acknowledged(construct: Any) -> set[str]:
    return {
        rule for entry in construct.node.metadata if entry.type == _ACK_KEY for rule in entry.data
    }


def _function(stack: cdk.Stack, construct_id: str, **properties: Any) -> lambda_.CfnFunction:
    return lambda_.CfnFunction(
        stack,
        construct_id,
        code=lambda_.CfnFunction.CodeProperty(zip_file="def handler(event, context): pass"),
        role="arn:aws:iam::123456789012:role/r",
        handler="index.handler",
        runtime=lambda_.Runtime.PYTHON_3_13.name,
        **properties,
    )


def _validation_violations(outdir: Path) -> list[str]:
    """Every rule the cloud assembly's validation report names (rule packs and CDK's own)."""
    report = outdir / "validation-report.json"
    if not report.exists():
        return []
    data = json.loads(report.read_text(encoding="utf-8"))
    return [
        f"{plugin.get('pluginName')}: {violation.get('ruleName')}"
        for plugin in data.get("pluginReports", [])
        for violation in plugin.get("violations", [])
    ]


class TestRetainLogGroup:
    def test_destroy_deletes_the_group_through_a_policy_of_its_own(self) -> None:
        stack = _stack()
        lr.retain_log_group(stack, "Logs", log_group_name="/aws/eks/c/cluster", retention_days=90)
        resources = _resources(stack)

        [(retention_id, retention)] = _of_type(resources, "Custom::LogRetention").items()
        props = retention["Properties"]
        assert props["LogGroupName"] == "/aws/eks/c/cluster"
        assert props["RetentionInDays"] == 90
        assert props["RemovalPolicy"] == "destroy"
        [policy_id] = _depends_on(retention)
        policy = resources[policy_id]
        assert policy["Type"] == "AWS::IAM::Policy"
        assert policy["Properties"]["PolicyDocument"]["Statement"] == [
            {
                "Action": "logs:DeleteLogGroup",
                "Effect": "Allow",
                "Resource": {
                    "Fn::Join": [
                        "",
                        [
                            "arn:",
                            {"Ref": "AWS::Partition"},
                            f":logs:{_REGION}:",
                            {"Ref": "AWS::AccountId"},
                            ":log-group:/aws/eks/c/cluster:*",
                        ],
                    ]
                },
            }
        ]
        [(role_id, _role)] = _of_type(resources, "AWS::IAM::Role").items()
        assert policy["Properties"]["Roles"] == [{"Ref": role_id}]
        # The function behind every LogRetention depends on its role and its
        # default policy, which grants retention changes and nothing else.
        [(function_id, function)] = _of_type(resources, "AWS::Lambda::Function").items()
        assert function_id.startswith(lr.LOG_RETENTION_PROVIDER_ID)
        assert retention["Properties"]["ServiceToken"] == {"Fn::GetAtt": [function_id, "Arn"]}
        [default_policy_id] = _depends_on(function) - {role_id}
        assert resources[default_policy_id]["Properties"]["PolicyDocument"]["Statement"] == [
            {
                "Action": ["logs:PutRetentionPolicy", "logs:DeleteRetentionPolicy"],
                "Effect": "Allow",
                "Resource": "*",
            }
        ]
        assert retention_id not in _depends_on(function)

    def test_retain_keeps_the_group_and_grants_nothing(self) -> None:
        stack = _stack()
        lr.retain_log_group(
            stack,
            "Logs",
            log_group_name="/aws/eks/c/cluster",
            retention_days=7,
            removal_policy=RemovalPolicy.RETAIN,
        )
        resources = _resources(stack)
        [retention] = _of_type(resources, "Custom::LogRetention").values()
        assert retention["Properties"]["RemovalPolicy"] == "retain"
        assert retention["Properties"]["RetentionInDays"] == 7
        assert "DependsOn" not in retention
        statements = [
            statement
            for policy in _of_type(resources, "AWS::IAM::Policy").values()
            for statement in policy["Properties"]["PolicyDocument"]["Statement"]
        ]
        assert not [s for s in statements if "logs:DeleteLogGroup" in json.dumps(s)]

    def test_one_function_serves_every_log_retention_of_a_stack(self) -> None:
        stack = _stack()
        for name in ("a", "b"):
            lr.retain_log_group(stack, name, log_group_name=f"/x/{name}", retention_days=30)
        resources = _resources(stack)
        assert len(_of_type(resources, "Custom::LogRetention")) == 2
        assert len(_of_type(resources, "AWS::Lambda::Function")) == 1
        assert len(_of_type(resources, "AWS::IAM::Policy")) == 3  # default + one per group
        provider = stack.node.find_child(lr.LOG_RETENTION_PROVIDER_ID)
        assert [
            rule
            for entry in provider.node.metadata
            if entry.type == _ACK_KEY
            for rule in entry.data
        ] == ["AwsSolutions-IAM5[Resource::*]"]

    def test_each_grant_is_acknowledged_exactly_where_it_is(self) -> None:
        stack = _stack()
        lr.retain_log_group(stack, "Logs", log_group_name="/aws/eks/c/cluster", retention_days=30)
        policy = stack.node.find_child("Logs").node.find_child("DeleteLogGroupPolicy")
        assert _acknowledged(policy) == {
            "AwsSolutions-IAM5[Resource::arn:<AWS::Partition>:logs:us-east-1:"
            "<AWS::AccountId>:log-group:/aws/eks/c/cluster:*]"
        }

    def test_the_rule_packs_report_nothing_for_any_kind_of_group_name(self, tmp_path: Path) -> None:
        """Literal, Ref-named and HyperPod-style (Fn::Select) groups, deleted or kept.

        The stack gets the two stack-wide acknowledgments every GCO stack
        has (managed Lambda policies, inline policies); everything else must
        be acknowledged by ``retain_log_group`` itself.
        """
        app = cdk.App(outdir=str(tmp_path))
        cdk.Validations.of(app).add_plugins(*nag_validation_plugins(app, verbose=False))
        stack = cdk.Stack(app, "s", env=cdk.Environment(account="123456789012", region=_REGION))
        add_lambda_suppressions(stack)
        add_iam_suppressions(stack)
        # A resource no rule pack checks, for its Ref.
        handle = cdk.CfnResource(stack, "Handle", type="AWS::CloudFormation::WaitConditionHandle")
        names = {
            "Literal": "/aws/eks/c/cluster",
            "Ref": f"/aws/lambda/{handle.ref}",
            "Selected": lr.hyperpod_log_group_name("hp", handle.ref),
        }
        for construct_id, name in names.items():
            lr.retain_log_group(stack, construct_id, log_group_name=name, retention_days=30)
        lr.retain_log_group(
            stack,
            "Kept",
            log_group_name="/kept",
            retention_days=30,
            removal_policy=RemovalPolicy.RETAIN,
        )
        app.synth()
        assert _validation_violations(tmp_path) == []

    def test_a_resource_that_waits_for_its_group_does_not_close_a_cycle(
        self, tmp_path: Path
    ) -> None:
        """The EKS shape: the cluster depends on its group, a function on the cluster.

        A function whose default group has a ``LogRetention`` depends on a
        resource that itself depends on another ``LogRetention``. With every
        deletion grant in the LogRetention function's default policy, the
        function behind both would depend on the named function: a circular
        dependency CloudFormation rejects (CDK's own validation reports it as
        F3004).
        """
        app = cdk.App(outdir=str(tmp_path))
        stack = cdk.Stack(app, "s", env=cdk.Environment(region=_REGION))
        cluster = cdk.CfnResource(stack, "Cluster", type="AWS::CloudFormation::WaitConditionHandle")
        early = lr.retain_log_group(
            stack, "ClusterLogs", log_group_name="/aws/eks/c/cluster", retention_days=30
        )
        cluster.add_resource_dependency(lr.log_retention_resource(early))
        function = _function(stack, "Fn")
        function.add_resource_dependency(cluster)
        lr.retain_log_group(
            stack,
            "FnLogs",
            log_group_name=lr.lambda_log_group_name(function),
            retention_days=30,
        )
        app.synth()
        assert _validation_violations(tmp_path) == []

    @pytest.mark.parametrize("days", CLOUDWATCH_LOGS_RETENTION_DAYS)
    def test_every_allowed_period_is_the_retention_cloudwatch_gets(self, days: int) -> None:
        stack = _stack()
        lr.retain_log_group(stack, "Logs", log_group_name="/x", retention_days=days)
        [retention] = _of_type(_resources(stack), "Custom::LogRetention").values()
        assert retention["Properties"]["RetentionInDays"] == days

    def test_the_mapping_covers_exactly_the_allowed_periods(self) -> None:
        assert tuple(lr.RETENTION_DAYS) == CLOUDWATCH_LOGS_RETENTION_DAYS
        assert logs.RetentionDays.INFINITE not in lr.RETENTION_DAYS.values()


class TestContext:
    def test_absent_block_is_thirty_days(self) -> None:
        assert lr.cloudwatch_logs_retention_days(_stack()) == 30

    def test_the_configured_period_is_read(self) -> None:
        stack = _stack({"cloudwatch_logs": {"retention_days": 400}})
        assert lr.cloudwatch_logs_retention_days(stack) == 400

    def test_an_invalid_period_is_refused(self) -> None:
        with pytest.raises(CloudWatchLogsConfigError, match="retention_days"):
            lr.cloudwatch_logs_retention_days(_stack({"cloudwatch_logs": {"retention_days": 2}}))


class TestFunctions:
    def test_a_function_without_logging_config_logs_to_its_default_group(self) -> None:
        assert not lr.names_its_log_group(_function(_stack(), "Fn"))

    def test_a_log_format_alone_keeps_the_default_group(self) -> None:
        function = _function(
            _stack(),
            "Fn",
            logging_config=lambda_.CfnFunction.LoggingConfigProperty(log_format="JSON"),
        )
        assert not lr.names_its_log_group(function)

    def test_a_named_log_group_is_recognised(self) -> None:
        function = _function(
            _stack(), "Fn", logging_config=lambda_.CfnFunction.LoggingConfigProperty(log_group="g")
        )
        assert lr.names_its_log_group(function)

    def test_an_l2_function_with_a_log_group_is_recognised(self) -> None:
        stack = _stack()
        function = lambda_.Function(
            stack,
            "Fn",
            code=lambda_.Code.from_inline("def handler(event, context): pass"),
            handler="index.handler",
            runtime=lambda_.Runtime.PYTHON_3_13,
            log_group=logs.LogGroup(stack, "Group"),
        )
        assert lr.names_its_log_group(cast(cdk.CfnResource, function.node.default_child))

    @pytest.mark.parametrize(
        ("properties", "named"),
        [
            ({"Role": "r"}, False),
            ({"Role": "r", "LoggingConfig": {"LogFormat": "JSON"}}, False),
            ({"Role": "r", "LoggingConfig": {"LogGroup": "g"}}, True),
        ],
    )
    def test_plain_cfn_resource_functions_are_read_too(
        self, properties: dict[str, Any], named: bool
    ) -> None:
        """aws-cdk-lib builds its custom-resource handlers as plain CfnResources."""
        function = cdk.CfnResource(
            _stack(), "Fn", type="AWS::Lambda::Function", properties=properties
        )
        assert lr.names_its_log_group(function) is named

    def test_only_the_stacks_log_retention_function_is_the_provider(self) -> None:
        stack = _stack()
        function = _function(stack, "Fn")
        lr.retain_log_group(
            stack, "Logs", log_group_name=lr.lambda_log_group_name(function), retention_days=30
        )
        provider = stack.node.find_child(lr.LOG_RETENTION_PROVIDER_ID).node.default_child
        assert lr.is_log_retention_provider(cast(cdk.CfnResource, provider))
        assert not lr.is_log_retention_provider(function)


class TestNames:
    def test_lambda_default_group_is_named_after_the_function(self) -> None:
        stack = _stack()
        function = _function(stack, "Fn")
        assert stack.resolve(lr.lambda_log_group_name(function)) == {
            "Fn::Join": ["", ["/aws/lambda/", {"Ref": "Fn"}]]
        }

    def test_service_group_names(self) -> None:
        assert lr.eks_control_plane_log_group_name("gco-us-east-1") == (
            "/aws/eks/gco-us-east-1/cluster"
        )
        assert [
            lr.container_insights_log_group_name("gco-us-east-1", suffix)
            for suffix in lr.CONTAINER_INSIGHTS_LOG_GROUP_SUFFIXES
        ] == [
            "/aws/containerinsights/gco-us-east-1/application",
            "/aws/containerinsights/gco-us-east-1/dataplane",
            "/aws/containerinsights/gco-us-east-1/host",
            "/aws/containerinsights/gco-us-east-1/performance",
        ]
        assert lr.api_gateway_execution_log_group_name("abc123", "prod") == (
            "API-Gateway-Execution-Logs_abc123/prod"
        )

    def test_hyperpod_group_carries_the_cluster_id_from_the_arn(self) -> None:
        arn = "arn:aws:sagemaker:us-east-1:123456789012:cluster/k3x9z1"
        assert lr.hyperpod_log_group_name("gco-hyperpod", arn) == (
            "/aws/sagemaker/Clusters/gco-hyperpod/k3x9z1"
        )

    def test_hyperpod_group_of_a_cluster_arn_token_selects_its_last_segment(self) -> None:
        stack = _stack()
        cluster = cdk.CfnResource(stack, "Cluster", type="AWS::SageMaker::Cluster")
        name = lr.hyperpod_log_group_name("gco-hyperpod", cluster.get_att("ClusterArn").to_string())
        assert stack.resolve(name) == {
            "Fn::Join": [
                "",
                [
                    "/aws/sagemaker/Clusters/gco-hyperpod/",
                    {
                        "Fn::Select": [
                            1,
                            {"Fn::Split": ["/", {"Fn::GetAtt": ["Cluster", "ClusterArn"]}]},
                        ]
                    },
                ],
            ]
        }

    def test_the_container_insights_suffixes_match_the_teardown_cleanup(self) -> None:
        assert lr.CONTAINER_INSIGHTS_LOG_GROUP_SUFFIXES == (
            LogGroupCleanupMixin._EKS_CONTAINER_INSIGHTS_SUFFIXES
        )


class TestExecutionLogGroup:
    def test_the_stage_waits_for_its_execution_log_group(self) -> None:
        stack = _stack({"cloudwatch_logs": {"retention_days": 14}})
        api = apigateway.RestApi(
            stack, "Api", deploy_options=apigateway.StageOptions(stage_name="prod")
        )
        api.root.add_method("GET")
        lr.retain_execution_log_group(api, "prod")
        resources = _resources(stack)
        [(retention_id, retention)] = _of_type(resources, "Custom::LogRetention").items()
        [api_id] = _of_type(resources, "AWS::ApiGateway::RestApi")
        assert retention["Properties"]["LogGroupName"] == {
            "Fn::Join": ["", ["API-Gateway-Execution-Logs_", {"Ref": api_id}, "/prod"]]
        }
        assert retention["Properties"]["RetentionInDays"] == 14
        [stage] = _of_type(resources, "AWS::ApiGateway::Stage").values()
        assert stage["Properties"]["StageName"] == "prod"
        assert retention_id in _depends_on(stage)


class TestFlattenCfnReference:
    @pytest.mark.parametrize(
        ("value", "rendered"),
        [
            (None, ""),
            ("arn:${AWS::Partition}:s3:::b/*", "arn:<AWS::Partition>:s3:::b/*"),
            (
                {"Fn::Join": ["", ["arn:", {"Ref": "AWS::Partition"}, ":logs:x"]]},
                "arn:<AWS::Partition>:logs:x",
            ),
            ({"Fn::Sub": "${Bucket.Arn}/*"}, "<Bucket.Arn>/*"),
            ({"Fn::GetAtt": ["Bucket", "Arn"]}, "<Bucket.Arn>"),
            ({"Fn::ImportValue": "Export"}, "Export"),
            ({"Ref": "Fn"}, "<Fn>"),
            (
                {"Fn::Select": [1, {"Fn::Split": ["/", {"Fn::GetAtt": ["C", "ClusterArn"]}]}]},
                '{"Fn::Select":[1,{"Fn::Split":["/",{"Fn::GetAtt":["C","ClusterArn"]}]}]}',
            ),
            ({"Fn::Sub": ["${A}", {"A": "x"}]}, '["${A}",{"A":"x"}]'),
            (5, "5"),
        ],
    )
    def test_renders_like_cdk_nag(self, value: object, rendered: str) -> None:
        assert flatten_cfn_reference(value) == rendered


@pytest.fixture(scope="module")
def synthesized() -> tuple[Any, dict[str, dict[str, Any]]]:
    """One regional stack with a 90-day ``cloudwatch_logs`` retention (~40 s)."""
    from tests.test_regional_stack_hyperpod import _synth

    return _synth(None, context={"cloudwatch_logs": {"retention_days": 90}})


class TestRegionalStack:
    """The EKS control-plane and Container Insights groups of a regional stack."""

    @staticmethod
    def _retentions(resources: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        return {
            json.dumps(resource["Properties"]["LogGroupName"], sort_keys=True): {
                "id": logical_id,
                **resource,
            }
            for logical_id, resource in _of_type(resources, "Custom::LogRetention").items()
        }

    def test_the_cluster_waits_for_its_control_plane_group(self, synthesized) -> None:
        _stack, resources = synthesized
        [cluster] = _of_type(resources, "AWS::EKS::Cluster").values()
        name = cluster["Properties"]["Name"]
        retention = self._retentions(resources)[json.dumps(f"/aws/eks/{name}/cluster")]
        assert retention["Properties"]["RetentionInDays"] == 90
        assert retention["Properties"]["RemovalPolicy"] == "destroy"
        assert retention["id"] in _depends_on(cluster)
        assert {
            "api",
            "audit",
            "authenticator",
            "controllerManager",
            "scheduler",
        } == {
            item["Type"]
            for item in cluster["Properties"]["Logging"]["ClusterLogging"]["EnabledTypes"]
        }

    def test_the_observability_addon_waits_for_the_container_insights_groups(
        self, synthesized
    ) -> None:
        _stack, resources = synthesized
        [cluster] = _of_type(resources, "AWS::EKS::Cluster").values()
        name = cluster["Properties"]["Name"]
        [addon] = [
            addon
            for addon in _of_type(resources, "AWS::EKS::Addon").values()
            if addon["Properties"]["AddonName"] == "amazon-cloudwatch-observability"
        ]
        retentions = self._retentions(resources)
        for suffix in ("application", "dataplane", "host", "performance"):
            retention = retentions[json.dumps(f"/aws/containerinsights/{name}/{suffix}")]
            assert retention["Properties"]["RetentionInDays"] == 90
            assert retention["id"] in _depends_on(addon)

    def test_every_group_it_names_is_one_the_teardown_derives(self, synthesized) -> None:
        """Groups a LogRetention recreates late are found by the cleanup and the harness.

        Each resource's physical ID is stood in by its logical ID (a Lambda
        function's name, an EKS cluster's name), the way both teardown paths
        derive names from ``ListStackResources``.
        """
        _stack, resources = synthesized
        physical = {
            logical_id: resource.get("Properties", {}).get("Name", logical_id)
            for logical_id, resource in resources.items()
        }
        derived: set[str] = set()
        for logical_id, resource in resources.items():
            cleanup = set(
                LogGroupCleanupMixin._implicit_log_group_names(
                    resource["Type"], physical[logical_id]
                )
            )
            harness = set(_derived_log_group_names(resource["Type"], physical[logical_id]))
            assert harness >= cleanup
            derived |= cleanup

        def resolve(value: Any) -> str:
            if isinstance(value, str):
                return value
            if "Ref" in value:
                return str(physical[value["Ref"]])
            delimiter, parts = value["Fn::Join"]
            return str(delimiter).join(resolve(part) for part in parts)

        named = {
            resolve(retention["Properties"]["LogGroupName"])
            for retention in _of_type(resources, "Custom::LogRetention").values()
        }
        assert named
        assert named <= derived
        # The LogRetention function's own group: CDK's handler sets a one-day
        # retention on it, and the cleanup derives it like any function's.
        [provider] = [
            logical_id
            for logical_id in _of_type(resources, "AWS::Lambda::Function")
            if logical_id.startswith(lr.LOG_RETENTION_PROVIDER_ID)
        ]
        assert f"/aws/lambda/{provider}" in derived
        assert f"/aws/lambda/{provider}" not in named


class TestApiGatewayStacks:
    def test_the_global_stage_waits_for_its_execution_log_group(self) -> None:
        from gco.stacks.api_gateway_global_stack import GCOApiGatewayGlobalStack

        app = cdk.App(context={"cloudwatch_logs": {"retention_days": 60}})
        stack = GCOApiGatewayGlobalStack(
            app, "api", global_accelerator_dns="test-accelerator.awsglobalaccelerator.com"
        )
        self._assert_stage_waits(_resources(stack), "GCOGlobalApi", 60)

    def test_the_regional_stage_waits_for_its_execution_log_group(self) -> None:
        from gco.stacks.regional_api_gateway_stack import GCORegionalApiGatewayStack

        app = cdk.App()
        vpc = ec2.Vpc(cdk.Stack(app, "Vpc", env=cdk.Environment(region=_REGION)), "V", max_azs=2)
        config = MagicMock()
        config.get_project_name.return_value = "gco"
        config.get_global_region.return_value = "us-east-2"
        config.get_api_gateway_region.return_value = "us-east-2"
        config.get_deployment_regions.return_value = {
            "global": "us-east-2",
            "api_gateway": "us-east-2",
            "monitoring": "us-east-2",
            "regional": [_REGION],
        }
        config.get_api_gateway_config.return_value = {
            "throttle_rate_limit": 10,
            "throttle_burst_limit": 20,
            "log_level": "INFO",
            "metrics_enabled": True,
            "tracing_enabled": True,
        }
        config.get_backend_tls_config.return_value = {
            "trust_cache_ttl_seconds": 120,
            "trust_cache_max_stale_seconds": 900,
        }
        config.get_manifest_processor_config.return_value = {"max_request_body_bytes": 1_048_576}
        stack = GCORegionalApiGatewayStack(
            app,
            "regional-api",
            config=config,
            region=_REGION,
            vpc=vpc,
            auth_secret_arn="arn:aws:secretsmanager:us-east-1:123456789012:secret:t",  # nosec B106  # fake test ARN
            aggregator_role_arn="arn:aws:iam::123456789012:role/gco-test-aggregator",
            env=cdk.Environment(region=_REGION),
        )
        self._assert_stage_waits(_resources(stack), "RegionalApi", 30)

    @staticmethod
    def _assert_stage_waits(
        resources: dict[str, dict[str, Any]], api_prefix: str, days: int
    ) -> None:
        [api_id] = _of_type(resources, "AWS::ApiGateway::RestApi")
        assert re.fullmatch(rf"{api_prefix}[0-9A-F]{{8}}", api_id)
        [(retention_id, retention)] = [
            item
            for item in _of_type(resources, "Custom::LogRetention").items()
            if "API-Gateway-Execution-Logs_" in json.dumps(item[1]["Properties"]["LogGroupName"])
        ]
        assert retention["Properties"]["LogGroupName"] == {
            "Fn::Join": ["", ["API-Gateway-Execution-Logs_", {"Ref": api_id}, "/prod"]]
        }
        assert retention["Properties"]["RetentionInDays"] == days
        assert retention["Properties"]["RemovalPolicy"] == "destroy"
        [stage] = _of_type(resources, "AWS::ApiGateway::Stage").values()
        assert stage["Properties"]["StageName"] == "prod"
        assert retention_id in _depends_on(stage)
        # A request logged while the stack is deleted can make API Gateway
        # create the group again after its LogRetention deleted it. The CLI
        # sweep derives the same name from the stack's REST API and stage (the
        # API's logical ID stands in for its id, as in the regional test).
        assert LogGroupCleanupMixin._implicit_log_group_names(
            "AWS::ApiGateway::RestApi", api_id, stage_names=[stage["Properties"]["StageName"]]
        ) == (f"API-Gateway-Execution-Logs_{api_id}/prod",)
