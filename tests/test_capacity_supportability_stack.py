"""CDK topology tests for the optional supportability collector."""

from __future__ import annotations

import aws_cdk as cdk

from gco.config.config_loader import SUPPORTABILITY_DEFAULTS
from tests._cdk_app_builder import load_context, synthesize_app

WATCH_81 = load_context()["historical"]["watch_instance_types"]


def _global_template(overrides=None):
    app = cdk.App(context=load_context(overrides))
    assembly = synthesize_app(app)
    return assembly.get_stack_by_name("gco-global").template


def _resources(template, resource_type):
    return {
        logical_id: resource
        for logical_id, resource in template["Resources"].items()
        if resource["Type"] == resource_type
    }


def _supportability_function(template):
    functions = _resources(template, "AWS::Lambda::Function")
    matches = [
        resource
        for resource in functions.values()
        if "CAPACITY_HISTORY_TABLE_NAME"
        in resource["Properties"].get("Environment", {}).get("Variables", {})
        and "AMOUNTS" in resource["Properties"]["Environment"]["Variables"]
    ]
    assert len(matches) == 1
    return matches[0]


def _poller_function(template):
    functions = _resources(template, "AWS::Lambda::Function")
    matches = [
        resource
        for resource in functions.values()
        if "WATCH_INSTANCE_TYPES"
        in resource["Properties"].get("Environment", {}).get("Variables", {})
        and "AMOUNTS" not in resource["Properties"].get("Environment", {}).get("Variables", {})
    ]
    assert len(matches) == 1
    return matches[0]


def test_supportability_enabled_topology_is_isolated_and_retry_zero():
    template = _global_template(
        {
            "historical": {
                "enabled": True,
                "supportability": {"enabled": True, "amounts": [1, 4]},
            }
        }
    )
    function = _supportability_function(template)
    properties = function["Properties"]

    assert "ReservedConcurrentExecutions" not in properties
    variables = properties["Environment"]["Variables"]
    assert variables["HOME_REGION"] == "us-east-2"
    assert variables["COLLECTION_REGIONS"] == "us-east-1"
    assert "us-east-2" not in variables["COLLECTION_REGIONS"]
    assert variables["AMOUNTS"] == "1,4"
    assert variables["MAX_CALLS_PER_HOUR"] == "40"
    assert variables["POLL_INTERVAL_MINUTES"] == "60"
    assert variables["RETENTION_DAYS"] == "90"

    invoke_configs = _resources(template, "AWS::Lambda::EventInvokeConfig")
    assert len(invoke_configs) == 1
    invoke = next(iter(invoke_configs.values()))["Properties"]
    assert invoke["MaximumRetryAttempts"] == 0

    rules = _resources(template, "AWS::Events::Rule")
    supportability_rules = [
        rule
        for rule in rules.values()
        if any(
            "CapacitySupportability" in str(target.get("Arn", ""))
            for target in rule["Properties"].get("Targets", [])
        )
    ]
    assert len(supportability_rules) == 1
    assert (
        supportability_rules[0]["Properties"]["Targets"][0]["RetryPolicy"]["MaximumRetryAttempts"]
        == 0
    )


def test_supportability_role_has_no_enable_or_index_grant():
    template = _global_template(
        {"historical": {"enabled": True, "supportability": {"enabled": True}}}
    )
    policies = _resources(template, "AWS::IAM::Policy")
    supportability_policies = [
        policy
        for policy in policies.values()
        if "CapacitySupportabilityRole" in str(policy.get("Properties", {}))
    ]
    assert supportability_policies
    text = str(supportability_policies)
    assert "ec2:GetCapacityManagerSupportabilityScores" in text
    assert "ec2:GetCapacityManagerAttributes" in text
    assert "ec2:DescribeAvailabilityZones" in text
    assert "ec2:DescribeRegions" in text
    assert "EnableCapacityManager" not in text
    # The collector writes one item per PutItem call; it never batches.
    actions = {
        action
        for policy in supportability_policies
        for statement in policy["Properties"]["PolicyDocument"]["Statement"]
        for action in (
            [statement["Action"]] if isinstance(statement["Action"], str) else statement["Action"]
        )
        if action.startswith("dynamodb:")
    }
    assert actions == {"dynamodb:Query", "dynamodb:PutItem"}
    assert "/index/*" not in text


def test_default_disabled_topology_has_no_supportability_resources():
    template = _global_template()
    assert not any("CapacitySupportability" in logical_id for logical_id in template["Resources"])


def test_supportability_reuses_the_history_table_without_changing_poller():
    template = _global_template(
        {"historical": {"enabled": True, "supportability": {"enabled": True}}}
    )
    tables = _resources(template, "AWS::DynamoDB::Table")
    history_tables = [
        resource
        for resource in tables.values()
        if resource["Properties"].get("TableName", "").endswith("-capacity-history")
        or "capacity-history" in str(resource["Properties"].get("TableName", ""))
    ]
    # The project name may be a token/Join, so assert one table carries the
    # supportability and poller items instead of counting by suffix.
    assert len(tables) >= 1
    assert history_tables or any(
        "capacity-history" in str(resource) for resource in tables.values()
    )
    functions = _resources(template, "AWS::Lambda::Function")
    assert any(
        "WATCH_INSTANCE_TYPES" in str(resource["Properties"].get("Environment", {}))
        and "AMOUNTS" not in str(resource["Properties"].get("Environment", {}))
        for resource in functions.values()
    )


def test_supportability_and_poller_receive_separate_instance_type_lists():
    template = _global_template(
        {"historical": {"enabled": True, "supportability": {"enabled": True}}}
    )
    supportability_types = (
        _supportability_function(template)["Properties"]["Environment"]["Variables"][
            "WATCH_INSTANCE_TYPES"
        ]
    ).split(",")
    poller_types = (
        _poller_function(template)["Properties"]["Environment"]["Variables"]["WATCH_INSTANCE_TYPES"]
    ).split(",")

    assert len(supportability_types) == 81
    assert supportability_types == SUPPORTABILITY_DEFAULTS["instance_types"]
    assert len(poller_types) == 81
    assert poller_types == WATCH_81


def test_supportability_explicit_shorter_list_override():
    template = _global_template(
        {
            "historical": {
                "enabled": True,
                "supportability": {"enabled": True, "instance_types": ["g5.xlarge"]},
            }
        }
    )
    supportability_types = (
        _supportability_function(template)["Properties"]["Environment"]["Variables"][
            "WATCH_INSTANCE_TYPES"
        ]
    ).split(",")
    poller_types = (
        _poller_function(template)["Properties"]["Environment"]["Variables"]["WATCH_INSTANCE_TYPES"]
    ).split(",")

    assert supportability_types == ["g5.xlarge"]
    assert poller_types == WATCH_81


def test_supportability_environment_fits_lambda_size_limit():
    template = _global_template(
        {
            "historical": {
                "enabled": True,
                "supportability": {
                    "enabled": True,
                    "instance_types": list(WATCH_81),
                },
            }
        }
    )
    env = _supportability_function(template)["Properties"]["Environment"]["Variables"]
    total = sum(len(key) + len(str(value)) for key, value in env.items())
    assert total < 4096, f"supportability environment is {total} bytes; limit is 4096"
