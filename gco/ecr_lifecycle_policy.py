"""The lifecycle policy of the project's ECR repositories, shared by the CLI and the stacks.

Every ``<project_name>/*`` repository that GCO creates, or that ECR replication
creates in a regional Region, gets this one policy:

* ``gco images init`` puts it on the repository it creates, and on an
  existing one that has no policy (``build`` and ``push`` run ``init``);
* the image mirror (``cli/_image_mirror.py``) puts it on each
  ``<project_name>/dockerhub/*`` repository it creates, and on an existing
  one that has no policy;
* ``gco stacks deploy``, once a regional stack is deployed, puts it on every
  ``<project_name>/*`` repository of the stack's Region that has no policy
  (``cli/ecr_lifecycle.py``);
* the regional stack's repository creation template
  (``gco/stacks/regional/images.py``) gives it to each repository that ECR
  replication creates in the stack's Region.

The policy keeps the :data:`KEEP_TAGGED_IMAGES` most recently pushed tagged
images of a repository and expires an untagged image
:data:`EXPIRE_UNTAGGED_AFTER_DAYS` days after its push. ECR does not expire
an image that a manifest list still references, so the per-architecture
images of a tagged multi-arch image stay while its tag does.

The module imports nothing but the standard library, so the CLI and the CDK
app both import it cheaply.
"""

from __future__ import annotations

import json
from typing import Any

#: How many of the most recently pushed tagged images a repository keeps.
#: ECR expires the older tagged images.
KEEP_TAGGED_IMAGES = 20

#: Days after its push that an untagged image expires.
EXPIRE_UNTAGGED_AFTER_DAYS = 7


def lifecycle_policy() -> dict[str, Any]:
    """Return the lifecycle policy document, a new dict on each call."""
    return {
        "rules": [
            {
                "rulePriority": 1,
                "description": f"Keep last {KEEP_TAGGED_IMAGES} tagged images",
                "selection": {
                    "tagStatus": "tagged",
                    "countType": "imageCountMoreThan",
                    "countNumber": KEEP_TAGGED_IMAGES,
                    "tagPatternList": ["*"],
                },
                "action": {"type": "expire"},
            },
            {
                "rulePriority": 2,
                "description": f"Expire untagged after {EXPIRE_UNTAGGED_AFTER_DAYS} days",
                "selection": {
                    "tagStatus": "untagged",
                    "countType": "sinceImagePushed",
                    "countUnit": "days",
                    "countNumber": EXPIRE_UNTAGGED_AFTER_DAYS,
                },
                "action": {"type": "expire"},
            },
        ],
    }


def lifecycle_policy_text() -> str:
    """Return :func:`lifecycle_policy` as the JSON text ECR and CloudFormation take.

    ``PutLifecyclePolicy`` reads it as ``lifecyclePolicyText`` and
    ``AWS::ECR::RepositoryCreationTemplate`` as ``LifecyclePolicy``.
    """
    return json.dumps(lifecycle_policy())
