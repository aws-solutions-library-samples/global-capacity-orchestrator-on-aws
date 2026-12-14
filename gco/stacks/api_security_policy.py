"""Applies ``api_gateway.tls_security_policy`` to a REST API.

The setting, the policy each endpoint type gets and the Regions that have
enhanced policies are in ``gco/api_gateway_tls.py``. This module puts the
result on the API's CloudFormation resource: the security policy and, with it,
the endpoint access mode an enhanced policy requires.

API Gateway applies a change of policy to the existing endpoint in about a
minute, and the endpoint answers throughout. Removing the policy from the
template returns the API to API Gateway's default.
"""

from __future__ import annotations

from aws_cdk import Annotations, Token
from aws_cdk import aws_apigateway as apigateway

from gco.api_gateway_tls import ENDPOINT_ACCESS_MODE, security_policy


def apply_tls_security_policy(
    api: apigateway.RestApi,
    *,
    setting: str,
    region: str,
    edge_optimized: bool,
) -> str | None:
    """Give ``api`` the security policy ``api_gateway.tls_security_policy`` asks for.

    Returns the name of the policy set on the API, or ``None`` when the API
    keeps API Gateway's default: under ``legacy``, in a Region without
    enhanced policies (the synth says so), or when the Region is not known at
    synth time.
    """
    if Token.is_unresolved(region):
        # An environment-agnostic stack. Still refuse a setting that is not one.
        security_policy(setting, "", edge_optimized=edge_optimized)
        return None
    policy = security_policy(setting, region, edge_optimized=edge_optimized)
    if policy is None:
        if setting != "legacy":
            Annotations.of(api).add_info(
                f"API Gateway has announced no enhanced security policies in {region}, so "
                "this API keeps the service default, which also accepts TLS 1.0 and 1.1 "
                "(api_gateway.tls_security_policy; see docs/CUSTOMIZATION.md)."
            )
        return None
    rest_api = api.node.default_child
    assert isinstance(rest_api, apigateway.CfnRestApi)
    rest_api.security_policy = policy
    rest_api.endpoint_access_mode = ENDPOINT_ACCESS_MODE
    return policy
