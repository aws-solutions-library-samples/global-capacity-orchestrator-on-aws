"""Applies ``api_gateway.tls_security_policy`` to a REST API.

The setting and the policy each endpoint type gets are in
``gco/api_gateway_tls.py``. This module puts the result on the API's
CloudFormation resource: the security policy and, with it, the endpoint
access mode an enhanced policy requires.

API Gateway applies a change of policy to the existing endpoint in about a
minute, and the endpoint answers throughout. Removing the policy from the
template returns the API to API Gateway's default. Whether a Region offers
the policy is not known at synth time; ``gco stacks deploy`` asks API Gateway
before it deploys (``cli/api_tls_policy.py``).
"""

from __future__ import annotations

from aws_cdk import aws_apigateway as apigateway

from gco.api_gateway_tls import ENDPOINT_ACCESS_MODE, security_policy


def apply_tls_security_policy(
    api: apigateway.RestApi,
    *,
    setting: str,
    edge_optimized: bool,
) -> str | None:
    """Give ``api`` the security policy ``api_gateway.tls_security_policy`` asks for.

    Returns the name of the policy set on the API, or ``None`` under
    ``legacy``, which leaves the API on API Gateway's default.
    """
    policy = security_policy(setting, edge_optimized=edge_optimized)
    if policy is None:
        return None
    rest_api = api.node.default_child
    assert isinstance(rest_api, apigateway.CfnRestApi)
    rest_api.security_policy = policy
    rest_api.endpoint_access_mode = ENDPOINT_ACCESS_MODE
    return policy
