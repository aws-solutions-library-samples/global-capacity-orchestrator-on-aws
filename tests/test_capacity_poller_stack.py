"""CDK synthesis tests for the capacity-poller add-on folded into
gco/stacks/global_stack.GCOGlobalStack (present when historical.enabled, absent
otherwise).

Tests for the optional Historical Capacity Surface add-on folded into
GCOGlobalStack (gated by historical.enabled). Synthesizes the global stack with
the add-on enabled/disabled and asserts the capacity-history DynamoDB table
(TTL, by-timestamp GSI), the poller Lambda env (including the serialized SPS
target-capacity mapping and instance-pool catalog), the EventBridge schedule,
and the DLQ are present only when enabled. The role's exact action list is
pinned, and the Capacity Block alert topic (TLS-only, exported) with the
poller's sns:Publish on it exists only with capacity_block_alerts enabled.
"""

import json

import aws_cdk as cdk
from aws_cdk import assertions

from gco.stacks.global_stack import GCOGlobalStack
from tests.test_regional_stack import MockConfigLoader


class _EnabledConfig(MockConfigLoader):
    """MockConfigLoader variant with the capacity-history add-on enabled."""

    def get_capacity_history_enabled(self):
        return True

    def get_capacity_history_config(self):
        return {
            "enabled": True,
            "retention_days": 90,
            "poll_interval_minutes": 15,
            "capacity_block_duration_hours": 24,
            "capacity_block_long_duration_hours": 168,
            "spot_score_target_capacities": [1, 10, 50],
            "watch_instance_types": ["g5.xlarge", "p5.48xlarge"],
            "enabled_regions": [],
            "additional_regions": [],
            "capacity_block_alerts": {"enabled": False, "instance_types": []},
            "launch_outcomes": True,
        }


class _Overridden(_EnabledConfig):
    """``_EnabledConfig`` with some history keys, or the deployed Regions, replaced."""

    def __init__(self, *, regions=None, **historical):
        super().__init__()
        self._regions = regions
        self._historical = historical

    def get_regions(self):
        return super().get_regions() if self._regions is None else list(self._regions)

    def get_capacity_history_config(self):
        return {**super().get_capacity_history_config(), **self._historical}


def _synth(cfg):
    app = cdk.App()
    stack = GCOGlobalStack(app, "id", config=cfg)
    return assertions.Template.from_stack(stack)


def _capacity_tables(template):
    out = {}
    for lid, res in template.find_resources("AWS::DynamoDB::Table").items():
        name = res.get("Properties", {}).get("TableName")
        if isinstance(name, str) and name.endswith("-capacity-history"):
            out[lid] = res
    return out


def _capacity_lambdas(template):
    out = {}
    for lid, res in template.find_resources("AWS::Lambda::Function").items():
        env = res.get("Properties", {}).get("Environment", {}).get("Variables", {})
        if isinstance(env, dict) and "CAPACITY_HISTORY_TABLE_NAME" in env:
            out[lid] = res
    return out


def _poller_role_actions(template):
    """Every IAM action granted by the policies attached to the poller's role."""
    (function,) = _capacity_lambdas(template).values()
    role = function["Properties"]["Role"]["Fn::GetAtt"][0]
    return {
        action
        for policy in template.find_resources("AWS::IAM::Policy").values()
        if {"Ref": role} in policy["Properties"]["Roles"]
        for statement in policy["Properties"]["PolicyDocument"]["Statement"]
        for action in (
            statement["Action"] if isinstance(statement["Action"], list) else [statement["Action"]]
        )
    }


class TestCapacityPollerAddOnEnabled:
    def test_history_table_present_with_ttl_and_gsi(self):
        template = _synth(_EnabledConfig())
        tables = _capacity_tables(template)
        assert len(tables) == 1
        props = next(iter(tables.values()))["Properties"]
        assert props["TimeToLiveSpecification"] == {"AttributeName": "ttl", "Enabled": True}
        gsis = props.get("GlobalSecondaryIndexes", [])
        assert any(g.get("IndexName") == "by-timestamp" for g in gsis)

    def test_poller_lambda_present(self):
        template = _synth(_EnabledConfig())
        lambdas = _capacity_lambdas(template)
        assert len(lambdas) == 1
        assert next(iter(lambdas.values()))["Properties"]["Handler"] == "handler.lambda_handler"

    def test_poller_lambda_has_block_duration_env(self):
        template = _synth(_EnabledConfig())
        lambdas = _capacity_lambdas(template)
        env = next(iter(lambdas.values()))["Properties"]["Environment"]["Variables"]
        assert env["CAPACITY_BLOCK_DURATION_HOURS"] == "24"
        assert env["CAPACITY_BLOCK_LONG_DURATION_HOURS"] == "168"

    def test_poller_role_can_probe_region_enablement(self):
        # Discovered live: the region pre-check needs ec2:DescribeRegions or
        # every probe fails UnauthorizedOperation. Pin the grant so an IAM
        # regression cannot silently disable the pre-check again.
        actions = _poller_role_actions(_synth(_EnabledConfig()))
        assert "ec2:DescribeRegions" in actions
        assert "ec2:GetSpotPlacementScores" in actions

    def test_poller_role_can_read_and_write_its_refusal_records(self):
        # Each Region's Capacity Block refusals live in one item of the
        # history table: read with GetItem, written with PutItem like the
        # snapshots. Without GetItem every read fails and every refused pair
        # is asked again on every run.
        actions = _poller_role_actions(_synth(_EnabledConfig()))
        assert {"dynamodb:GetItem", "dynamodb:PutItem", "ec2:DescribeCapacityBlockOfferings"} <= (
            actions
        )

    def test_target_capacities_env_derives_from_the_history_exports(self):
        # The env value is the configured capacities paired with field names
        # from cli/capacity/history.py — the naming rule's single source of
        # truth — not a literal maintained in the stack.
        from cli.capacity.history import metric_field_for_target_capacity

        template = _synth(_EnabledConfig())
        env = next(iter(_capacity_lambdas(template).values()))["Properties"]["Environment"][
            "Variables"
        ]
        parsed = json.loads(env["SPOT_SCORE_TARGET_CAPACITIES"])
        assert parsed == [
            {
                "target_capacity": capacity,
                "metric_field": metric_field_for_target_capacity(capacity),
            }
            for capacity in (1, 10, 50)
        ]

    def test_instance_pools_env_serializes_the_catalog_in_priority_order(self):
        from scripts.accelerator_catalog import INSTANCE_POOLS

        template = _synth(_EnabledConfig())
        env = next(iter(_capacity_lambdas(template).values()))["Properties"]["Environment"][
            "Variables"
        ]
        parsed = json.loads(env["INSTANCE_POOLS"])
        assert parsed == [
            {"name": pool.name, "members": list(pool.members)} for pool in INSTANCE_POOLS
        ]

    def test_pool_env_round_trips_through_the_handler_parsers(self):
        # Contract test: what the stack serializes, the poller must parse —
        # covering shape, the three-member minimum, and unique pool names.
        from tests._lambda_imports import load_lambda_module

        handler = load_lambda_module("capacity-poller")
        template = _synth(_EnabledConfig())
        env = next(iter(_capacity_lambdas(template).values()))["Properties"]["Environment"][
            "Variables"
        ]

        pools = handler._parse_instance_pools(env["INSTANCE_POOLS"])
        capacities = handler._parse_target_capacities(env["SPOT_SCORE_TARGET_CAPACITIES"])

        assert capacities == ((1, "spot_score"), (10, "spot_score_at_10"), (50, "spot_score_at_50"))
        assert pools and all(len(set(members)) >= 3 for _name, members in pools)

    def _polled(self, config):
        template = _synth(config)
        env = next(iter(_capacity_lambdas(template).values()))["Properties"]["Environment"]
        return env["Variables"]["ENABLED_REGIONS"]

    def test_polled_regions_are_the_deployed_ones_by_default(self):
        assert self._polled(_EnabledConfig()) == "us-east-1"

    def test_additional_regions_follow_the_deployed_ones(self):
        config = _Overridden(additional_regions=["eu-west-1", "us-east-1", "ap-northeast-1"])
        # Deployed Regions first, then each additional one not already listed.
        assert self._polled(config) == "us-east-1,eu-west-1,ap-northeast-1"

    def test_additional_regions_follow_enabled_regions_when_set(self):
        config = _Overridden(enabled_regions=["us-west-2"], additional_regions=["eu-west-1"])
        assert self._polled(config) == "us-west-2,eu-west-1"

    def test_a_control_plane_only_deployment_polls_its_additional_regions(self):
        # deployment_regions.regional may be empty; the history then covers
        # exactly the Regions listed here, none of which has a cluster.
        config = _Overridden(regions=[], additional_regions=["eu-west-1", "us-west-2"])
        assert self._polled(config) == "eu-west-1,us-west-2"

    def test_memory_grows_with_the_polled_regions(self):
        # 32 MB, and with it CPU, per polled Region, from 256 MB to 1,769 MB.
        def memory(config):
            function = next(iter(_capacity_lambdas(_synth(config)).values()))
            return function["Properties"]["MemorySize"]

        assert memory(_EnabledConfig()) == 256
        assert memory(_Overridden(additional_regions=["us-west-2", "eu-west-1"])) == 256
        nine = [f"us-test-{n}" for n in range(1, 9)]
        assert memory(_Overridden(additional_regions=nine)) == 9 * 32
        # Past one vCPU's 1,769 MB the interpreter lock leaves the extra unused.
        many = [f"us-test-{n}" for n in range(1, 60)]
        assert memory(_Overridden(additional_regions=many)) == 1769

    def test_poller_environment_fits_the_lambda_size_limit(self):
        # Lambda rejects functions whose environment exceeds 4 KB in total.
        # The serialized pool catalog and the watch list are the two big
        # values, and both grow with the accelerator catalog, so model the
        # real deployment (full catalog watch list, every Region polled)
        # rather than this test's two-type mock and fail here instead of at
        # deploy time. The 3,800-byte bound leaves headroom for longer table
        # names under a custom project_name.
        from scripts.accelerator_catalog import Catalog

        # Capacity Block alerts on, for every watched type.
        template = _synth(_alerts())
        env = dict(
            next(iter(_capacity_lambdas(template).values()))["Properties"]["Environment"][
                "Variables"
            ]
        )
        # A deployed topic's ARN: the stack name, construct ID and a suffix.
        env["CAPACITY_BLOCK_ALERT_TOPIC_ARN"] = (
            "arn:aws:sns:ap-southeast-5:123456789012:"
            "gco-global-CapacityBlockAlertTopic1A2B3C4D-AbCdEfGhIjKl"
        )
        env["WATCH_INSTANCE_TYPES"] = ",".join(Catalog.load().instance_types)
        # historical.additional_regions lets an operator poll every Region of
        # the partition, so model all of them.
        from gco.stacks.constants import cloudformation_region_partitions

        env["ENABLED_REGIONS"] = ",".join(
            sorted(
                region
                for region, partition in cloudformation_region_partitions().items()
                if partition == "aws"
            )
        )
        env["CAPACITY_HISTORY_TABLE_NAME"] = "gco-capacity-history"
        total = sum(len(key) + len(str(value)) for key, value in env.items())
        assert total < 3800, f"poller environment is {total} bytes; the Lambda limit is 4096"

    def test_schedule_rule_present(self):
        template = _synth(_EnabledConfig())
        rules = template.find_resources("AWS::Events::Rule")
        exprs = [r.get("Properties", {}).get("ScheduleExpression") for r in rules.values()]
        assert "rate(15 minutes)" in exprs

    def test_dlq_present(self):
        template = _synth(_EnabledConfig())
        queues = template.find_resources("AWS::SQS::Queue")
        assert len(queues) >= 1


#: Every action the poller role's own policies grant with the shipped
#: defaults; the managed AWSLambdaBasicExecutionRole policy comes on top.
POLLER_ACTIONS = {
    "dynamodb:GetItem",
    "dynamodb:PutItem",
    "dynamodb:BatchWriteItem",
    "ec2:DescribeSpotPriceHistory",
    "ec2:GetSpotPlacementScores",
    "ec2:DescribeCapacityBlockOfferings",
    "ec2:DescribeCapacityReservations",
    "ec2:DescribeAvailabilityZones",
    "ec2:DescribeRegions",
    # The launch outcomes (historical.launch_outcomes, on by default).
    "cloudtrail:LookupEvents",
    # Lambda.Tracing.ACTIVE.
    "xray:PutTraceSegments",
    "xray:PutTelemetryRecords",
}


def _alerts(**alerts):
    """``_Overridden`` with ``historical.capacity_block_alerts`` replaced."""
    return _Overridden(capacity_block_alerts={"enabled": True, "instance_types": [], **alerts})


def _alert_topics(template):
    return {
        logical_id: resource
        for logical_id, resource in template.find_resources("AWS::SNS::Topic").items()
        if "Capacity Block Alerts" in resource["Properties"].get("DisplayName", "")
    }


class TestCapacityBlockAlerts:
    """``historical.capacity_block_alerts``: an SNS topic the poller may publish to."""

    def test_the_role_grants_exactly_the_poller_actions(self):
        assert _poller_role_actions(_synth(_EnabledConfig())) == POLLER_ACTIONS

    def test_alerts_off_add_no_topic_grant_or_environment(self):
        template = _synth(_EnabledConfig())
        env = next(iter(_capacity_lambdas(template).values()))["Properties"]["Environment"]
        assert _alert_topics(template) == {}
        assert not template.find_outputs("CapacityBlockAlertTopicArn")
        assert not [name for name in env["Variables"] if name.startswith("CAPACITY_BLOCK_ALERT")]

    def test_alerts_on_add_a_tls_only_topic_exported_for_subscriptions(self):
        template = _synth(_alerts())
        (topic_id,) = _alert_topics(template)
        template.has_resource_properties(
            "AWS::SNS::TopicPolicy",
            {
                "Topics": [{"Ref": topic_id}],
                "PolicyDocument": {
                    "Statement": assertions.Match.array_with(
                        [
                            assertions.Match.object_like(
                                {
                                    "Effect": "Deny",
                                    "Condition": {"Bool": {"aws:SecureTransport": "false"}},
                                }
                            )
                        ]
                    )
                },
            },
        )
        (output,) = template.find_outputs("CapacityBlockAlertTopicArn").values()
        assert output["Value"] == {"Ref": topic_id}

    def test_the_poller_may_publish_to_that_topic_only(self):
        template = _synth(_alerts())
        (topic_id,) = _alert_topics(template)
        assert _poller_role_actions(template) == POLLER_ACTIONS | {"sns:Publish"}
        statements = [
            statement
            for policy in template.find_resources("AWS::IAM::Policy").values()
            for statement in policy["Properties"]["PolicyDocument"]["Statement"]
            if "sns:Publish" in str(statement["Action"])
        ]
        assert [statement["Resource"] for statement in statements] == [{"Ref": topic_id}]

    def test_the_environment_names_the_topic_and_every_type_by_default(self):
        template = _synth(_alerts())
        (topic_id,) = _alert_topics(template)
        env = next(iter(_capacity_lambdas(template).values()))["Properties"]["Environment"]
        assert env["Variables"]["CAPACITY_BLOCK_ALERT_TOPIC_ARN"] == {"Ref": topic_id}
        # Empty: every watched type.
        assert env["Variables"]["CAPACITY_BLOCK_ALERT_INSTANCE_TYPES"] == ""

    def test_an_alert_list_is_passed_once_per_type(self):
        template = _synth(_alerts(instance_types=["p5.48xlarge", "g5.xlarge", "p5.48xlarge"]))
        env = next(iter(_capacity_lambdas(template).values()))["Properties"]["Environment"]
        assert env["Variables"]["CAPACITY_BLOCK_ALERT_INSTANCE_TYPES"] == "p5.48xlarge,g5.xlarge"


class TestLaunchOutcomes:
    """``historical.launch_outcomes``: the CloudTrail read and the window it needs."""

    @staticmethod
    def _env(config):
        function = next(iter(_capacity_lambdas(_synth(config)).values()))
        return function["Properties"]["Environment"]["Variables"]

    def test_on_by_default_with_the_poll_interval(self):
        env = self._env(_EnabledConfig())
        assert env["LAUNCH_OUTCOMES_ENABLED"] == "true"
        # The window each run reads is one poll interval long.
        assert env["CAPACITY_POLL_INTERVAL_MINUTES"] == "15"
        assert (
            self._env(_Overridden(poll_interval_minutes=60))["CAPACITY_POLL_INTERVAL_MINUTES"]
            == "60"
        )

    def test_off_drops_the_cloudtrail_grant(self):
        config = _Overridden(launch_outcomes=False)
        assert self._env(config)["LAUNCH_OUTCOMES_ENABLED"] == "false"
        assert _poller_role_actions(_synth(config)) == POLLER_ACTIONS - {"cloudtrail:LookupEvents"}


class TestCapacityPollerAddOnDisabled:
    def test_no_capacity_history_table(self):
        template = _synth(MockConfigLoader())
        assert _capacity_tables(template) == {}

    def test_no_poller_lambda(self):
        template = _synth(MockConfigLoader())
        assert _capacity_lambdas(template) == {}
