"""The TLS security policy of GCO's API Gateway REST APIs
(`gco/api_gateway_tls.py`, `gco/stacks/api_security_policy.py`,
`api_gateway.tls_security_policy`).

A REST API that names no security policy gets API Gateway's `TLS_1_0`, which
accepts TLS 1.0 and 1.1 and ciphers without forward secrecy. Covered here: the
default `post-quantum` setting puts the enhanced policy of the endpoint's type
on the API (Regional or edge-optimized) with the `BASIC` endpoint access mode,
in every partition; `legacy` sets nothing; an unknown setting is refused; the
policy names are ones CDK knows; and both stacks apply the setting to their API
(the global API as edge-optimized in the `aws` partition and Regional
elsewhere, each regional bridge as Regional). Whether a Region's API Gateway
accepts the policy is asked at deploy time (`tests/test_api_tls_policy_check.py`).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import aws_cdk as cdk
import pytest
from aws_cdk import assertions
from aws_cdk import aws_apigateway as apigateway
from aws_cdk import aws_ec2 as ec2

from gco import api_gateway_tls
from gco.api_gateway_tls import (
    EDGE_SECURITY_POLICY,
    REGIONAL_SECURITY_POLICY,
    security_policy,
)
from gco.stacks.api_security_policy import apply_tls_security_policy

ROOT = Path(__file__).resolve().parents[1]


def _api(region: str | None) -> tuple[cdk.Stack, apigateway.RestApi]:
    """A REST API with one method, in a stack whose Region is ``region`` (or unknown)."""
    environment = None if region is None else cdk.Environment(region=region)
    stack = cdk.Stack(cdk.App(), "TestStack", env=environment)
    api = apigateway.RestApi(stack, "Api")
    api.root.add_method("GET")
    return stack, api


def _rest_api_properties(stack: cdk.Stack) -> dict[str, Any]:
    (rest_api,) = (
        assertions.Template.from_stack(stack).find_resources("AWS::ApiGateway::RestApi").values()
    )
    properties: dict[str, Any] = rest_api.get("Properties", {})
    return properties


class TestApplyTlsSecurityPolicy:
    @pytest.mark.parametrize(
        ("edge_optimized", "policy"),
        [
            (False, "SecurityPolicy_TLS13_1_2_PFS_PQ_2025_09"),
            (True, "SecurityPolicy_TLS12_PFS_2025_EDGE"),
        ],
        ids=("regional", "edge-optimized"),
    )
    @pytest.mark.parametrize("region", ["us-east-1", "us-gov-west-1", "cn-north-1", None])
    def test_post_quantum_names_the_enhanced_policy_of_the_endpoint_type(
        self, edge_optimized: bool, policy: str, region: str | None
    ) -> None:
        """In every partition, and in a stack whose Region is a token until deploy."""
        stack, api = _api(region)
        applied = apply_tls_security_policy(
            api, setting="post-quantum", edge_optimized=edge_optimized
        )
        assert applied == policy
        properties = _rest_api_properties(stack)
        assert properties["SecurityPolicy"] == policy
        # An enhanced policy is refused without an endpoint access mode.
        assert properties["EndpointAccessMode"] == "BASIC"

    def test_legacy_leaves_api_gateways_default(self) -> None:
        stack, api = _api("us-east-1")
        applied = apply_tls_security_policy(api, setting="legacy", edge_optimized=False)
        assert applied is None
        properties = _rest_api_properties(stack)
        assert "SecurityPolicy" not in properties
        assert "EndpointAccessMode" not in properties

    @pytest.mark.parametrize("setting", ["tls13", "POST-QUANTUM", "", "None"])
    def test_an_unknown_setting_is_refused(self, setting: str) -> None:
        _stack, api = _api("us-east-1")
        with pytest.raises(
            ValueError,
            match=r"api_gateway\.tls_security_policy must be one of \['post-quantum', 'legacy'\]",
        ):
            apply_tls_security_policy(api, setting=setting, edge_optimized=False)


class TestPolicies:
    def test_the_policies_are_the_ones_cdk_knows(self) -> None:
        """The names are CloudFormation's; CDK lists the same policies as enum members."""
        members = set(dir(apigateway.SecurityPolicy))
        assert REGIONAL_SECURITY_POLICY.removeprefix("SecurityPolicy_") in members
        assert EDGE_SECURITY_POLICY.removeprefix("SecurityPolicy_") in members
        assert api_gateway_tls.ENDPOINT_ACCESS_MODE in set(dir(apigateway.EndpointAccessMode))

    def test_the_shipped_configuration_asks_for_post_quantum(self) -> None:
        context = json.loads((ROOT / "cdk.json").read_text(encoding="utf-8"))["context"]
        assert context["api_gateway"]["tls_security_policy"] == "post-quantum"
        assert api_gateway_tls.DEFAULT_TLS_SECURITY_POLICY == "post-quantum"

    @pytest.mark.parametrize(
        ("setting", "edge_optimized", "policy"),
        [
            ("post-quantum", False, "SecurityPolicy_TLS13_1_2_PFS_PQ_2025_09"),
            ("post-quantum", True, "SecurityPolicy_TLS12_PFS_2025_EDGE"),
            ("legacy", False, None),
            ("legacy", True, None),
        ],
    )
    def test_the_policy_of_an_api_follows_its_setting_and_endpoint_type(
        self, setting: str, edge_optimized: bool, policy: str | None
    ) -> None:
        """The rule without the CDK, as the deploy check and the live validation read it."""
        assert security_policy(setting, edge_optimized=edge_optimized) == policy

    def test_an_unknown_setting_is_refused_without_the_cdk(self) -> None:
        with pytest.raises(ValueError, match="got 'tls13'"):
            security_policy("tls13", edge_optimized=False)


def _global_api_properties(
    region: str, *, accelerator: str | None, setting: str | None = None
) -> dict[str, Any]:
    from gco.stacks.api_gateway_global_stack import GCOApiGatewayGlobalStack

    stack = GCOApiGatewayGlobalStack(
        cdk.App(),
        "test-api-gateway-security-policy",
        global_accelerator_dns=accelerator,
        api_gateway_config={} if setting is None else {"tls_security_policy": setting},
        env=cdk.Environment(account="123456789012", region=region),
    )
    return _rest_api_properties(stack)


def _regional_api_properties(region: str, *, setting: str | None = None) -> dict[str, Any]:
    from gco.stacks.regional_api_gateway_stack import GCORegionalApiGatewayStack

    api_config: dict[str, Any] = {
        "throttle_rate_limit": 37,
        "throttle_burst_limit": 73,
        "log_level": "ERROR",
        "metrics_enabled": False,
        "tracing_enabled": False,
    }
    if setting is not None:
        api_config["tls_security_policy"] = setting
    config = MagicMock()
    config.get_project_name.return_value = "gco"
    config.get_global_region.return_value = "us-east-2"
    config.get_api_gateway_region.return_value = "us-east-2"
    config.get_deployment_regions.return_value = {
        "global": "us-east-2",
        "api_gateway": "us-east-2",
        "monitoring": "us-east-2",
        "regional": [region],
    }
    config.get_api_gateway_config.return_value = api_config
    config.get_backend_tls_config.return_value = {
        "trust_cache_ttl_seconds": 120,
        "trust_cache_max_stale_seconds": 900,
    }
    config.get_manifest_processor_config.return_value = {"max_request_body_bytes": 2_097_152}
    app = cdk.App()
    vpc = ec2.Vpc(cdk.Stack(app, "VpcStack", env=cdk.Environment(region=region)), "Vpc", max_azs=2)
    stack = GCORegionalApiGatewayStack(
        app,
        "test-regional-api-security-policy",
        config=config,
        region=region,
        vpc=vpc,
        alb_dns_name="internal-test-alb.elb.amazonaws.com",
        auth_secret_arn="arn:aws:secretsmanager:us-east-1:123456789012:secret:test-secret",  # nosec B106 - a fixture ARN with a fake account ID, not a secret
        aggregator_role_arn="arn:aws:iam::123456789012:role/gco-test-aggregator",
        env=cdk.Environment(region=region),
    )
    return _rest_api_properties(stack)


class TestStacks:
    def test_the_global_api_is_edge_optimized_in_the_aws_partition(self) -> None:
        properties = _global_api_properties(
            "us-east-2", accelerator="test-accelerator.awsglobalaccelerator.com"
        )

        assert properties["EndpointConfiguration"]["Types"] == ["EDGE"]
        assert properties["SecurityPolicy"] == EDGE_SECURITY_POLICY
        assert properties["EndpointAccessMode"] == "BASIC"

    def test_a_regional_global_api_gets_the_regional_policy(self) -> None:
        """Without Global Accelerator the global API is a Regional endpoint."""
        properties = _global_api_properties("us-east-2", accelerator=None)

        assert properties["EndpointConfiguration"]["Types"] == ["REGIONAL"]
        assert properties["SecurityPolicy"] == REGIONAL_SECURITY_POLICY

    def test_a_global_api_in_another_partition_gets_the_regional_policy(self) -> None:
        """Whether that Region's API Gateway accepts it is asked before the deploy."""
        properties = _global_api_properties("us-gov-west-1", accelerator=None)
        assert properties["SecurityPolicy"] == REGIONAL_SECURITY_POLICY
        assert properties["EndpointAccessMode"] == "BASIC"

    def test_legacy_reaches_the_global_api(self) -> None:
        properties = _global_api_properties(
            "us-east-2", accelerator="test-accelerator.awsglobalaccelerator.com", setting="legacy"
        )

        assert "SecurityPolicy" not in properties

    def test_every_regional_bridge_gets_the_regional_policy(self) -> None:
        properties = _regional_api_properties("us-east-1")

        assert properties["EndpointConfiguration"]["Types"] == ["REGIONAL"]
        assert properties["SecurityPolicy"] == REGIONAL_SECURITY_POLICY
        assert properties["EndpointAccessMode"] == "BASIC"

    def test_legacy_reaches_a_regional_bridge(self) -> None:
        assert "SecurityPolicy" not in _regional_api_properties("us-east-1", setting="legacy")

    def test_a_bridge_in_another_partition_gets_the_regional_policy(self) -> None:
        assert _regional_api_properties("cn-north-1")["SecurityPolicy"] == REGIONAL_SECURITY_POLICY
