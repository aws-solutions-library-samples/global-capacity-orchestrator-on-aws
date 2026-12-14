"""The TLS security policy of the API Gateway REST APIs GCO creates.

``api_gateway.tls_security_policy`` in ``cdk.json`` applies to the global API
and to every regional API bridge. A REST API that names no security policy
gets API Gateway's ``TLS_1_0``, which accepts TLS 1.0 and 1.1 and ciphers
without forward secrecy, and on a Regional endpoint offers no post-quantum key
exchange. ``post-quantum``, the default, names an enhanced policy instead:
TLS 1.3, and TLS 1.2 only with forward-secret AEAD ciphers; a TLS 1.3 client
that offers X25519MLKEM768 gets hybrid post-quantum key exchange. ``legacy``
names no policy, which leaves (or restores) API Gateway's own.

API Gateway announced the enhanced policies for a list of Regions
(``ENHANCED_SECURITY_POLICY_REGIONS``). An API in any other Region keeps the
service default even under ``post-quantum``, because naming a policy the
Region does not have would fail the stack.

This module imports nothing from the CDK: the configuration loader, the stacks
(``gco/stacks/api_security_policy.py``) and the live validation read it.
"""

from __future__ import annotations

#: The values of ``api_gateway.tls_security_policy``.
TLS_SECURITY_POLICIES = ("post-quantum", "legacy")

#: The policy of both APIs when ``cdk.json`` sets none.
DEFAULT_TLS_SECURITY_POLICY = "post-quantum"

#: Regional endpoints: TLS 1.3 and TLS 1.2 with ECDHE AEAD ciphers only, and
#: hybrid post-quantum key exchange on TLS 1.3. API Gateway has no Regional
#: policy that is both TLS 1.3 only and post-quantum.
REGIONAL_SECURITY_POLICY = "SecurityPolicy_TLS13_1_2_PFS_PQ_2025_09"

#: Edge-optimized endpoints, which CloudFront serves: the same floor. Edge
#: endpoints offer the hybrid group under every policy.
EDGE_SECURITY_POLICY = "SecurityPolicy_TLS12_PFS_2025_EDGE"

#: An enhanced policy needs an endpoint access mode. ``BASIC`` adds no check
#: beyond the policy's; ``STRICT`` also refuses a request whose TLS server name
#: and Host header differ or that arrives through another endpoint type.
ENDPOINT_ACCESS_MODE = "BASIC"

#: Where API Gateway offers enhanced security policies, from its announcement:
#: https://aws.amazon.com/about-aws/whats-new/2025/11/amazon-api-gateway-tls-security-rest-apis/
#: Add a Region when API Gateway adds it there. A Region missing from this set
#: keeps the service default; a Region wrongly in it fails its API stack.
ENHANCED_SECURITY_POLICY_REGIONS = frozenset(
    {
        "af-south-1",
        "ap-east-1",
        "ap-northeast-1",
        "ap-northeast-2",
        "ap-northeast-3",
        "ap-south-1",
        "ap-south-2",
        "ap-southeast-1",
        "ap-southeast-2",
        "ap-southeast-3",
        "ap-southeast-4",
        "ap-southeast-5",
        "ca-central-1",
        "ca-west-1",
        "eu-central-1",
        "eu-central-2",
        "eu-north-1",
        "eu-south-1",
        "eu-south-2",
        "eu-west-1",
        "eu-west-2",
        "eu-west-3",
        "il-central-1",
        "me-central-1",
        "sa-east-1",
        "us-east-1",
        "us-east-2",
        "us-west-1",
        "us-west-2",
    }
)


def security_policy(setting: str, region: str, *, edge_optimized: bool) -> str | None:
    """The enhanced security policy of an API in ``region``, or ``None`` for the service default.

    ``None`` under ``legacy``, and in a Region API Gateway has announced no
    enhanced policies for.
    """
    if setting not in TLS_SECURITY_POLICIES:
        raise ValueError(
            f"api_gateway.tls_security_policy must be one of {list(TLS_SECURITY_POLICIES)}, "
            f"got {setting!r}"
        )
    if setting == "legacy" or region not in ENHANCED_SECURITY_POLICY_REGIONS:
        return None
    return EDGE_SECURITY_POLICY if edge_optimized else REGIONAL_SECURITY_POLICY
