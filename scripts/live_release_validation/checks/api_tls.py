"""Live API Gateway evidence for the TLS security policy of the GCO REST APIs.

``api_gateway.tls_security_policy`` puts an enhanced security policy on the
global API and on every regional API bridge (``gco/api_gateway_tls.py``): TLS
1.3, TLS 1.2 only with forward-secret AEAD ciphers, and hybrid post-quantum
key exchange. This reads each API back from API Gateway and requires the
policy the configuration asks for, for the endpoint type the API reports. An
API that the configuration leaves on API Gateway's default (``legacy``, or a
Region without enhanced policies) is recorded and not judged.
"""

from __future__ import annotations

from typing import Any

from gco.api_gateway_tls import (
    DEFAULT_TLS_SECURITY_POLICY,
    ENDPOINT_ACCESS_MODE,
    security_policy,
)

from ..models import RunContext


def _configured_setting(ctx: RunContext) -> str:
    block = ctx.cdk_context.get("api_gateway")
    if isinstance(block, dict) and "tls_security_policy" in block:
        return str(block["tls_security_policy"])
    return DEFAULT_TLS_SECURITY_POLICY


def api_security_policy_evidence(ctx: RunContext, *, scope: str, endpoint: Any) -> dict[str, Any]:
    """Require the security policy ``cdk.json`` asks for on one REST API.

    ``endpoint`` is the CLI's record of the API (its ID and Region). Returns
    what API Gateway reports; raises when a policy is expected and the API has
    another, or lacks the endpoint access mode that goes with it.
    """
    api_id = str(getattr(endpoint, "api_id", "") or "")
    region = str(getattr(endpoint, "region", "") or "")
    if not api_id or not region:
        raise RuntimeError(f"The {scope} API endpoint has no REST API ID or Region")
    api = ctx.session.client("apigateway", region_name=region).get_rest_api(restApiId=api_id)
    configuration = api.get("endpointConfiguration")
    endpoint_types = (
        list(configuration.get("types") or []) if isinstance(configuration, dict) else []
    )
    setting = _configured_setting(ctx)
    expected = security_policy(setting, region, edge_optimized=endpoint_types == ["EDGE"])
    evidence: dict[str, Any] = {
        "scope": scope,
        "region": region,
        "endpoint_types": endpoint_types,
        "setting": setting,
        "expected_security_policy": expected,
        "security_policy": api.get("securityPolicy"),
        "endpoint_access_mode": api.get("endpointAccessMode"),
    }
    if expected is None:
        return evidence
    if evidence["security_policy"] != expected or (
        evidence["endpoint_access_mode"] != ENDPOINT_ACCESS_MODE
    ):
        raise RuntimeError(
            f"The {scope} API in {region} has security policy {evidence['security_policy']!r} "
            f"with endpoint access mode {evidence['endpoint_access_mode']!r}; expected "
            f"{expected!r} with {ENDPOINT_ACCESS_MODE!r}"
        )
    return evidence
