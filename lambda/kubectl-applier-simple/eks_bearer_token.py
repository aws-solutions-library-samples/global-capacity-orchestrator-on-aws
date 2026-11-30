"""EKS bearer tokens: an STS GetCallerIdentity URL presigned for one cluster.

EKS authenticates an IAM caller from a ``k8s-aws-v1.`` token, the unpadded
URL-safe base64 of a presigned ``sts:GetCallerIdentity`` URL whose signature
covers the cluster name in an ``x-k8s-aws-id`` header. ``aws eks get-token``
prints the same token. boto3's public ``generate_presigned_url`` takes no
headers to sign, so the URL comes from the STS client's own request signer
(``_request_signer``, a private botocore API).

This file is the one implementation. ``cli/nodepools.py`` imports it from
here; the Lambda functions that call the Kubernetes API carry byte-identical
copies next to their handlers (``gco.lambda_shared_sources``):
``lambda/ga-registration``, ``lambda/helm-installer`` and
``lambda/kubectl-applier-simple``. It imports only the standard library, so
each copy runs wherever its handler does. After editing it, run
``python -m gco.lambda_shared_sources --write``.
"""

from __future__ import annotations

import base64
from typing import Any

#: The prefix that tells the EKS authenticator a bearer token is an AWS IAM (v1) one.
V1_PREFIX = "k8s-aws-v1."

#: How long the presigned URL, and so the token, stays valid.
TOKEN_LIFETIME_SECONDS = 60


def eks_bearer_token(sts_client: Any, cluster_name: str) -> str:
    """Return the bearer token EKS accepts from this client's caller for ``cluster_name``.

    ``sts_client`` is a boto3 STS client for the cluster's Region. The URL is
    that client's resolved endpoint, signed by the client's own signer, so the
    host and the signing Region always match the partition: in aws-cn the host
    is ``sts.<region>.amazonaws.com.cn``, and a hand-built ``.amazonaws.com``
    host there yields a token EKS rejects.
    """
    sts_endpoint = str(sts_client.meta.endpoint_url).rstrip("/")
    url = sts_client._request_signer.generate_presigned_url(
        request_dict={
            "method": "GET",
            "url": f"{sts_endpoint}/?Action=GetCallerIdentity&Version=2011-06-15",
            "body": {},
            "headers": {"x-k8s-aws-id": cluster_name},
            "context": {},
        },
        operation_name="GetCallerIdentity",
        expires_in=TOKEN_LIFETIME_SECONDS,
    )
    encoded = base64.urlsafe_b64encode(url.encode("utf-8")).decode("utf-8").rstrip("=")
    return f"{V1_PREFIX}{encoded}"
