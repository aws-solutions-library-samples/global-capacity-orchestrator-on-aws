"""The TLS security policy of the API Gateway REST APIs GCO creates.

``api_gateway.tls_security_policy`` in ``cdk.json`` applies to the global API
and to every regional API bridge. A REST API that names no security policy
gets API Gateway's ``TLS_1_0``, which accepts TLS 1.0 and 1.1 and ciphers
without forward secrecy, and on a Regional endpoint offers no post-quantum key
exchange. ``post-quantum``, the default, names an enhanced policy instead:
TLS 1.3, and TLS 1.2 only with forward-secret AEAD ciphers; a TLS 1.3 client
that offers X25519MLKEM768 gets hybrid post-quantum key exchange. ``legacy``
names no policy, which leaves (or restores) API Gateway's own.

API Gateway does not offer the enhanced policies in every Region, publishes
no list of those that have them, and has no call that reports it. So the
stacks name the policy wherever the setting asks for it, and ``gco stacks
deploy`` asks API Gateway before it deploys an API that does not carry the
policy yet (``cli/api_tls_policy.py``): a Region that refuses it stops the
deploy, with API Gateway's message, before any stack changes.

This module imports nothing from the CDK: the configuration loader, the stacks
(``gco/stacks/api_security_policy.py``), the deploy check and the live
validation read it.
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


def security_policy(setting: str, *, edge_optimized: bool) -> str | None:
    """The enhanced security policy of an API, or ``None`` for API Gateway's default.

    ``None`` under ``legacy``.

    Raises:
        ValueError: ``setting`` is not one of :data:`TLS_SECURITY_POLICIES`.
    """
    if setting not in TLS_SECURITY_POLICIES:
        raise ValueError(
            f"api_gateway.tls_security_policy must be one of {list(TLS_SECURITY_POLICIES)}, "
            f"got {setting!r}"
        )
    if setting == "legacy":
        return None
    return EDGE_SECURITY_POLICY if edge_optimized else REGIONAL_SECURITY_POLICY
