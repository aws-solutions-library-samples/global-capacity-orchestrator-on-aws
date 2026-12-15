"""The OpenSSL settings the proxy Lambdas ship: ``lambda/tls-shared/openssl.cnf``.

The Lambda Python runtime's system crypto policy offers classical key exchange
groups only, so the Python Lambdas on the request path (the two API proxies,
which call the internal load balancer, and the cross-region aggregator, which
calls the regional API Gateways) ship an ``openssl.cnf`` that puts the
X25519MLKEM768 hybrid group first, and their stacks point ``OPENSSL_CONF`` at
it. Covered here: those three, and only they, ship a copy
(``tests/test_lambda_shared_sources.py`` holds each copy to the canonical
file); the file keeps the runtime's own policy and then sets the groups; a fresh interpreter started with ``OPENSSL_CONF`` naming the
file sends key shares for the hybrid group and X25519 and still offers TLS 1.2
to contexts that allow it (a control file proves the interpreter reads
``OPENSSL_CONF`` at all); and both stacks set the variable on those functions
and on no other. CI runs the same file inside the Lambda Python
base image (``tests/test_check_tls_key_exchange.py`` pins that step).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock

import aws_cdk as cdk
import pytest
from aws_cdk import assertions
from aws_cdk import aws_ec2 as ec2

from gco.lambda_shared_sources import LAMBDA_SHARED_SOURCE_TARGETS
from gco.stacks.constants import LAMBDA_OPENSSL_CONF
from tests._tls_client_hello import (
    OPENSSL_HAS_ML_KEM,
    SCRIPT,
    SECP384R1,
    TLS_1_2,
    TLS_1_3,
    X25519,
    X25519MLKEM768,
)

ROOT = Path(__file__).resolve().parents[1]
CANONICAL = ROOT / "lambda" / "tls-shared" / "openssl.cnf"
#: The Lambdas that ship the file: the two API proxies, which call the internal
#: load balancer, and the aggregator, which calls the regional API Gateways.
SHIPPERS = ("api-gateway-proxy", "cross-region-aggregator", "regional-api-proxy")
GROUPS = "?*X25519MLKEM768:*X25519:secp256r1:secp384r1:secp521r1"

#: Prints what a client context sends when ``OPENSSL_CONF`` names a file: the
#: versions of a context with a TLS 1.2 floor and the key shares of a TLS 1.3 one.
_PROBE = """
import importlib.util, json, ssl, sys
spec = importlib.util.spec_from_file_location("check_tls_key_exchange", sys.argv[1])
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
def offer(minimum):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = minimum
    return module.client_hello(context)
print(json.dumps({
    "versions": offer(ssl.TLSVersion.TLSv1_2).versions,
    "key_shares": offer(ssl.TLSVersion.TLSv1_3).key_shares,
}))
"""


def _offer(openssl_conf: Path) -> dict[str, list[int]]:
    """What a fresh interpreter offers when ``OPENSSL_CONF`` names ``openssl_conf``."""
    # nosemgrep: dangerous-subprocess-use-audit - fixed argv, no shell
    completed = subprocess.run(
        [sys.executable, "-c", _PROBE, str(SCRIPT)],
        env={**os.environ, "OPENSSL_CONF": str(openssl_conf)},
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    offered: dict[str, list[int]] = json.loads(completed.stdout)
    return offered


def test_the_request_path_lambdas_ship_the_file_where_the_stacks_look_for_it() -> None:
    """A copy beside each handler, which Lambda unpacks at ``/var/task``."""
    copies = LAMBDA_SHARED_SOURCE_TARGETS["lambda/tls-shared/openssl.cnf"]

    assert copies == tuple(f"lambda/{name}/openssl.cnf" for name in SHIPPERS)
    assert f"/var/task/{CANONICAL.name}" == LAMBDA_OPENSSL_CONF
    # No other Lambda directory carries one: only these functions set OPENSSL_CONF.
    assert sorted(
        path.relative_to(ROOT).as_posix() for path in (ROOT / "lambda").glob("*/openssl.cnf")
    ) == sorted(["lambda/tls-shared/openssl.cnf", *copies])


def test_the_file_keeps_the_runtime_policy_and_then_names_the_groups() -> None:
    settings = [
        line
        for line in CANONICAL.read_text(encoding="utf-8").splitlines()
        if line and not line.startswith("#")
    ]

    assert settings == [
        "openssl_conf = gco_openssl_init",
        "[gco_openssl_init]",
        "ssl_conf = gco_ssl_module",
        "[gco_ssl_module]",
        "system_default = gco_tls_defaults",
        "[gco_tls_defaults]",
        # The runtime's policy first, so the Groups line after it is the one
        # that stands; everything else the policy sets is kept.
        ".include = /etc/crypto-policies/back-ends/opensslcnf.config",
        f"Groups = {GROUPS}",
    ]


def test_an_interpreter_started_with_the_file_sends_the_hybrid_key_share(tmp_path: Path) -> None:
    """Hybrid first, X25519 second, and the protocol versions left as they were."""
    control = tmp_path / "control.cnf"
    control.write_text(
        CANONICAL.read_text(encoding="utf-8").replace(GROUPS, "*secp384r1"), encoding="utf-8"
    )
    if _offer(control)["key_shares"] != [SECP384R1]:
        pytest.skip("this interpreter's OpenSSL does not read OPENSSL_CONF")
    if not OPENSSL_HAS_ML_KEM:
        pytest.skip("ML-KEM groups arrive with OpenSSL 3.5")

    offered = _offer(CANONICAL)

    assert offered["key_shares"] == [X25519MLKEM768, X25519]
    assert offered["versions"] == [TLS_1_3, TLS_1_2]


def _functions_reading_the_file(stack: cdk.Stack) -> dict[str, str]:
    """The stack's functions that set ``OPENSSL_CONF``, by logical ID without its hash."""
    functions = assertions.Template.from_stack(stack).find_resources("AWS::Lambda::Function")
    reading: dict[str, str] = {}
    for logical_id, function in functions.items():
        variables = function["Properties"].get("Environment", {}).get("Variables", {})
        if "OPENSSL_CONF" in variables:
            assert function["Properties"]["Runtime"].startswith("python"), logical_id
            reading[logical_id[:-8]] = variables["OPENSSL_CONF"]
    return reading


def test_the_global_api_proxy_and_the_aggregator_read_the_file() -> None:
    """The two Python functions on the request path, and no other function.

    The Node streaming proxy carries its own OpenSSL and names the same groups
    in code (``ecdhCurve``); the certificate manager and the secret rotation
    function are not on the request path.
    """
    from gco.stacks.api_gateway_global_stack import GCOApiGatewayGlobalStack

    stack = GCOApiGatewayGlobalStack(
        cdk.App(),
        "test-api-gateway-openssl-conf",
        global_accelerator_dns="test-accelerator.awsglobalaccelerator.com",
    )

    assert _functions_reading_the_file(stack) == {
        "ApiGatewayProxyFunction": LAMBDA_OPENSSL_CONF,
        "CrossRegionAggregatorFunction": LAMBDA_OPENSSL_CONF,
    }


def test_the_regional_api_proxy_reads_the_file() -> None:
    from gco.stacks.regional_api_gateway_stack import GCORegionalApiGatewayStack

    config = MagicMock()
    config.get_project_name.return_value = "gco"
    config.get_global_region.return_value = "us-east-2"
    config.get_api_gateway_region.return_value = "us-east-2"
    config.get_deployment_regions.return_value = {
        "global": "us-east-2",
        "api_gateway": "us-east-2",
        "monitoring": "us-east-2",
        "regional": ["us-east-1"],
    }
    config.get_api_gateway_config.return_value = {
        "regional_api_enabled": True,
        "throttle_rate_limit": 37,
        "throttle_burst_limit": 73,
        "log_level": "ERROR",
        "metrics_enabled": False,
        "tracing_enabled": False,
    }
    config.get_backend_tls_config.return_value = {
        "trust_cache_ttl_seconds": 120,
        "trust_cache_max_stale_seconds": 900,
    }
    config.get_manifest_processor_config.return_value = {"max_request_body_bytes": 2_097_152}
    app = cdk.App()
    vpc = ec2.Vpc(
        cdk.Stack(app, "VpcStack", env=cdk.Environment(region="us-east-1")), "TestVpc", max_azs=2
    )

    stack = GCORegionalApiGatewayStack(
        app,
        "test-regional-api-openssl-conf",
        config=config,
        region="us-east-1",
        vpc=vpc,
        alb_dns_name="internal-test-alb.elb.amazonaws.com",
        auth_secret_arn="arn:aws:secretsmanager:us-east-1:123456789012:secret:test-secret",  # nosec B106 - a fixture ARN with a fake account ID, not a secret
        aggregator_role_arn="arn:aws:iam::123456789012:role/gco-test-aggregator",
        env=cdk.Environment(region="us-east-1"),
    )

    assert _functions_reading_the_file(stack) == {"RegionalProxyFunction": LAMBDA_OPENSSL_CONF}
