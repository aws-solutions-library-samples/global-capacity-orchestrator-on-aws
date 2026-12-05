"""The S3 lifecycle rules GCO's buckets share.

Every bucket GCO creates is versioned. In a versioned bucket an ``Expiration``
action only adds a delete marker: the expired data stays, and is billed, as a
noncurrent version until a ``NoncurrentVersionExpiration`` action deletes it
(S3 User Guide, "Expiring objects"). The parts of a multipart upload that never
completed are billed too, until the upload is aborted. These helpers bound both:

* :func:`abort_incomplete_uploads_rule` goes on every bucket. Aborting an upload
  deletes its parts and nothing else, so it is also safe on the buckets that hold
  user data (model weights, cluster-shared, regional-shared, persistent, Studio),
  whose object versions are kept on purpose.
* :func:`expire_noncurrent_versions_rule` goes on every bucket whose objects
  expire, with :data:`EXPIRED_VERSION_RETENTION_DAYS`, so data past its
  retention is deleted a day after it expired. The persistent bucket uses it with
  a longer undo window.
* :func:`access_logs_lifecycle_rules` is the rule set of each server access logs
  bucket.

``tests/test_cdk_synthesis_matrix.py`` checks the synthesized buckets of every
matrix configuration against these rules.
"""

from __future__ import annotations

from aws_cdk import Duration
from aws_cdk import aws_s3 as s3

#: Days after which S3 aborts a multipart upload that never completed, such as
#: one an interrupted ``gco storage sync`` or ``gco inference populate-kv`` left.
INCOMPLETE_UPLOAD_RETENTION_DAYS = 7

#: Days S3 keeps a noncurrent version in a bucket whose objects expire. The
#: version is usually the data the bucket's ``Expiration`` rule has just
#: expired, so it is deleted a day later, as the Slurm accounting-backup rule of
#: the regional-shared bucket already does.
EXPIRED_VERSION_RETENTION_DAYS = 1


def abort_incomplete_uploads_rule() -> s3.LifecycleRule:
    """Abort every multipart upload still incomplete after :data:`INCOMPLETE_UPLOAD_RETENTION_DAYS`.

    S3 deletes the upload's parts. Completed objects and their versions are
    untouched.
    """
    return s3.LifecycleRule(
        id="AbortIncompleteUploads",
        enabled=True,
        abort_incomplete_multipart_upload_after=Duration.days(INCOMPLETE_UPLOAD_RETENTION_DAYS),
    )


def expire_noncurrent_versions_rule(noncurrent_days: int) -> s3.LifecycleRule:
    """Delete object versions ``noncurrent_days`` after they became noncurrent.

    A version becomes noncurrent when an overwrite, a delete or an
    ``Expiration`` rule replaces it. Once a key's last version is gone, its
    delete marker stands alone (an expired object delete marker), and this rule
    removes it too. S3 refuses that action in a rule that expires objects after
    a number of days, which is why it is a rule of its own.
    """
    return s3.LifecycleRule(
        id="ExpireNoncurrentVersions",
        enabled=True,
        noncurrent_version_expiration=Duration.days(noncurrent_days),
        expired_object_delete_marker=True,
    )


def access_logs_lifecycle_rules(retention_days: int) -> list[s3.LifecycleRule]:
    """The rules of a server access logs bucket that keeps each log ``retention_days``.

    A log expires ``retention_days`` after S3 delivered it, and S3 deletes the
    expired version :data:`EXPIRED_VERSION_RETENTION_DAYS` later.
    """
    return [
        s3.LifecycleRule(
            id="ExpireAccessLogs",
            enabled=True,
            expiration=Duration.days(retention_days),
        ),
        expire_noncurrent_versions_rule(EXPIRED_VERSION_RETENTION_DAYS),
        abort_incomplete_uploads_rule(),
    ]
