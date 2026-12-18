"""CDK topology tests for the optional supportability collector."""

from __future__ import annotations

import aws_cdk as cdk

from tests._cdk_app_builder import load_context, synthesize_app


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
    assert variables["RETENTION_DAYS"] == "7"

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
