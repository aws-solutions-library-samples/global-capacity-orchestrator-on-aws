"""The bucket identities the regional stack reads back from SSM.

The Cluster_Shared_Bucket and this Region's persistent bucket are owned by
other stacks; the regional stack only holds their names, ARNs and keys. The
two value types live in this leaf module so that ``base.py`` can declare the
attributes that hold them without importing ``buckets.py``, which imports
``base.py``.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class SharedBucketIdentity:
    """Identity of the always-on ``Cluster_Shared_Bucket`` owned by ``GCOGlobalStack``.

    Every regional stack resolves this identity from the three SSM parameters
    ``/gco/cluster-shared-bucket/{name,arn,region}`` published by
    ``GCOGlobalStack`` in the global region. The three values are used to
    grant IAM permissions on the bucket to the regional job-pod role and to
    populate the ``gco-cluster-shared-bucket`` ConfigMap applied to every
    regional EKS cluster. Frozen so it can be safely shared across helper
    methods without accidental mutation.
    """

    name: str
    arn: str
    region: str


@dataclass(frozen=True)
class PersistentBucketIdentity:
    """This Region's persistent bucket, read back from the SSM parameters its stack publishes.

    ``GCORegionalPersistentStack`` (``<project>-<region>-persistent``) owns the
    bucket and its key; this stack only references them. Each value is a CDK
    token CloudFormation resolves from SSM when the regional stack deploys.
    """

    name: str
    arn: str
    region: str
    kms_key_arn: str
