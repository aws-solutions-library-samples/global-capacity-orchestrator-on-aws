"""Put the project's ECR lifecycle policy on repositories that have none.

The policy is :mod:`gco.ecr_lifecycle_policy`'s. The helpers here serve the
callers that must not replace a policy someone else set:

* ``gco images init`` (``cli/images.py``, which ``build`` and ``push`` run
  first), for a repository that already existed;
* the image mirror (``cli/_image_mirror.py``), for a mirror repository that
  already existed;
* ``gco stacks deploy`` (``cli/stacks/ecr.py``), once a regional stack is
  deployed, for every ``<project_name>/*`` repository of its Region: the
  copies ECR replication created before the regional stack's repository
  creation template existed, and repositories created some other way.

ECR has no conditional write, so a policy that someone puts between the read
and the write here is replaced; the window is one API round trip.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from gco.ecr_lifecycle_policy import lifecycle_policy_text

#: The error code ``GetLifecyclePolicy`` answers for a repository without a policy.
_NO_POLICY_CODE = "LifecyclePolicyNotFoundException"


def has_lifecycle_policy(ecr_client: Any, repository_name: str) -> bool:
    """Whether the repository has a lifecycle policy.

    Raises:
        ClientError: for any failure other than ECR reporting that the
            repository has no lifecycle policy.
    """
    try:
        ecr_client.get_lifecycle_policy(repositoryName=repository_name)
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == _NO_POLICY_CODE:
            return False
        raise
    return True


def put_lifecycle_policy(ecr_client: Any, repository_name: str) -> None:
    """Put the project's lifecycle policy on the repository, replacing any it has."""
    ecr_client.put_lifecycle_policy(
        repositoryName=repository_name,
        lifecyclePolicyText=lifecycle_policy_text(),
    )


def put_lifecycle_policy_if_absent(ecr_client: Any, repository_name: str) -> bool:
    """Put the project's lifecycle policy on the repository unless it has one.

    Returns whether the policy was put. A policy the repository has is kept.
    """
    if has_lifecycle_policy(ecr_client, repository_name):
        return False
    put_lifecycle_policy(ecr_client, repository_name)
    return True


@dataclass
class MissingPolicyBackfill:
    """What :func:`put_missing_lifecycle_policies` did in one registry."""

    #: The repositories that had no policy and now have the project's.
    put: list[str] = field(default_factory=list)
    #: ``(repository, error)`` for each repository whose policy could not be read or put.
    failed: list[tuple[str, str]] = field(default_factory=list)


def put_missing_lifecycle_policies(ecr_client: Any, prefix: str) -> MissingPolicyBackfill:
    """Put the project's lifecycle policy on each repository under ``prefix`` that has none.

    Lists the client's registry with ``DescribeRepositories``, every page, and
    reads the policy of each repository whose name starts with ``prefix``
    (``gco/`` for the stock project) with ``GetLifecyclePolicy``. A repository
    that has a policy keeps it. A failure on one repository is recorded, and
    the others are still checked.

    Raises:
        BotoCoreError, ClientError: when the repositories cannot be listed.
    """
    backfill = MissingPolicyBackfill()
    for page in ecr_client.get_paginator("describe_repositories").paginate():
        for repository in page.get("repositories", []):
            name = str(repository.get("repositoryName") or "")
            if not name.startswith(prefix):
                continue
            try:
                if put_lifecycle_policy_if_absent(ecr_client, name):
                    backfill.put.append(name)
            except (BotoCoreError, ClientError) as exc:
                backfill.failed.append((name, str(exc)))
    return backfill
