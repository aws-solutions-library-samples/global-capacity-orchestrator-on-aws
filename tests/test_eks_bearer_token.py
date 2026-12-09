"""Tests for ``gco/eks_bearer_token.py``, the one EKS bearer-token signer.

The CLI (``cli/nodepools.py``) and the three Lambda functions that call the
Kubernetes API (ga-registration, helm-installer, kubectl-applier-simple) each
used to presign the STS ``GetCallerIdentity`` URL themselves, four copies of
the same private-botocore code. They now share this module; the Lambdas carry
byte-identical copies of it (``tests/test_lambda_shared_sources.py``).

These tests pin the token format, the request the STS client's own signer is
asked to presign (the client's resolved endpoint and the signed
``x-k8s-aws-id`` header), and, with real botocore and no network, the host and
signing scope in the aws and aws-cn partitions. The last ones check that every
caller signs through this module and that no other authored module calls the
signer directly, so a fifth copy cannot creep back in.
"""

from __future__ import annotations

import base64
import inspect
from pathlib import Path
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlsplit

import boto3
import pytest

import cli.nodepools
from gco import eks_bearer_token as signer
from gco.lambda_shared_sources import LAMBDA_SHARED_SOURCE_TARGETS
from tests._lambda_imports import load_lambda_module

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CANONICAL = "gco/eks_bearer_token.py"
LAMBDA_CALLERS = ("ga-registration", "helm-installer", "kubectl-applier-simple")


def _decoded_url(token: str) -> str:
    prefix, _, encoded = token.partition(".")
    assert f"{prefix}." == signer.V1_PREFIX == "k8s-aws-v1."
    assert "=" not in encoded
    return base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode("utf-8")


@pytest.mark.parametrize(
    "sts_endpoint",
    [
        "https://sts.cn-north-1.amazonaws.com.cn",
        "https://sts.us-east-1.amazonaws.com/",
        # Legacy STS endpoint resolution: the global host, us-east-1 scope.
        "https://sts.amazonaws.com",
    ],
)
def test_the_token_wraps_the_url_the_clients_own_signer_presigns(sts_endpoint: str) -> None:
    presigned = f"{sts_endpoint.rstrip('/')}/?Action=GetCallerIdentity&X-Amz-Signature=beef"
    sts_client = MagicMock()
    sts_client.meta.endpoint_url = sts_endpoint
    sts_client._request_signer.generate_presigned_url.return_value = presigned

    token = signer.eks_bearer_token(sts_client, "gco-test")

    assert _decoded_url(token) == presigned
    sts_client._request_signer.generate_presigned_url.assert_called_once_with(
        request_dict={
            "method": "GET",
            "url": f"{sts_endpoint.rstrip('/')}/?Action=GetCallerIdentity&Version=2011-06-15",
            "body": {},
            "headers": {"x-k8s-aws-id": "gco-test"},
            "context": {},
        },
        operation_name="GetCallerIdentity",
        expires_in=signer.TOKEN_LIFETIME_SECONDS,
    )
    assert signer.TOKEN_LIFETIME_SECONDS == 60


@pytest.mark.parametrize(
    ("region", "host"),
    [
        # The host was once hard-coded to sts.<region>.amazonaws.com, which
        # does not exist in aws-cn, so EKS there rejected every token.
        ("cn-north-1", "sts.cn-north-1.amazonaws.com.cn"),
        ("us-west-2", "sts.us-west-2.amazonaws.com"),
    ],
)
def test_real_botocore_signs_for_the_partitions_sts_host(region: str, host: str) -> None:
    """Offline: presigning needs credentials, not a connection."""
    sts_client = boto3.Session(
        aws_access_key_id="AKIDEXAMPLE",
        aws_secret_access_key="example-secret",
        region_name=region,
    ).client("sts", region_name=region)

    url = urlsplit(_decoded_url(signer.eks_bearer_token(sts_client, f"gco-{region}")))

    query = parse_qs(url.query)
    assert (url.scheme, url.netloc) == ("https", host)
    assert query["Action"] == ["GetCallerIdentity"]
    assert query["Version"] == ["2011-06-15"]
    assert query["X-Amz-Credential"][0].endswith(f"/{region}/sts/aws4_request")
    assert query["X-Amz-SignedHeaders"] == ["host;x-k8s-aws-id"]
    assert query["X-Amz-Expires"] == ["60"]


def test_the_lambda_copies_are_the_callers_copies() -> None:
    assert LAMBDA_SHARED_SOURCE_TARGETS[CANONICAL] == tuple(
        f"lambda/{name}/eks_bearer_token.py" for name in LAMBDA_CALLERS
    )


def test_the_cli_signs_through_the_shared_module() -> None:
    assert cli.nodepools.eks_bearer_token is signer.eks_bearer_token


@pytest.mark.parametrize("lambda_dir", LAMBDA_CALLERS)
def test_each_lambda_signs_through_its_copy(lambda_dir: str) -> None:
    handler = load_lambda_module(lambda_dir)

    source = Path(inspect.getsourcefile(handler.eks_bearer_token) or "")
    assert source == PROJECT_ROOT / "lambda" / lambda_dir / "eks_bearer_token.py"


def test_no_other_module_calls_the_sts_signer_itself() -> None:
    """Only the canonical file and its copies touch botocore's private request signer."""
    allowed = {CANONICAL, *LAMBDA_SHARED_SOURCE_TARGETS[CANONICAL]}
    found = set()
    for top in ("cli", "gco", "gco_mcp", "lambda", "scripts", "service_images"):
        for path in (PROJECT_ROOT / top).rglob("*.py"):
            relative = path.relative_to(PROJECT_ROOT)
            if any(part.endswith("-build") or part == "__pycache__" for part in relative.parts):
                continue
            if "._request_signer" in path.read_text(encoding="utf-8"):
                found.add(relative.as_posix())
    assert found == allowed, (
        "sign EKS tokens with gco.eks_bearer_token (or the Lambda's copy of it) instead of "
        f"calling botocore's request signer: {sorted(found - allowed)}"
    )
