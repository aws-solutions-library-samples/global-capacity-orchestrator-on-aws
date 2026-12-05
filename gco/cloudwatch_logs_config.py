"""Dependency-light settings for the retention of the log groups AWS creates for GCO.

AWS services create several CloudWatch Logs log groups for GCO's resources on
their own, outside CloudFormation, and give them no retention policy, so
CloudWatch keeps their events forever: each Lambda function's default
``/aws/lambda/<function>`` group, the EKS control-plane group, the API Gateway
execution-log groups, the Container Insights groups and a SageMaker HyperPod
cluster's group. The stacks give each of those groups the retention of the
cdk.json ``cloudwatch_logs`` block (``gco/stacks/log_retention.py``). The log
groups GCO defines itself keep the retention their stacks set.

This module holds the default, the values CloudWatch accepts and the
validation without importing AWS CDK, so ``ConfigLoader``, the stacks and the
tests share one source.
"""

from __future__ import annotations

from collections.abc import Mapping

#: cdk.json context key of the block.
CLOUDWATCH_LOGS_CONTEXT_KEY = "cloudwatch_logs"

#: What a cdk.json without the block, or without a key of it, gets.
CLOUDWATCH_LOGS_DEFAULTS: dict[str, int] = {"retention_days": 30}

#: The retention periods, in days, CloudWatch Logs accepts
#: (``retentionInDays`` of the PutRetentionPolicy API).
CLOUDWATCH_LOGS_RETENTION_DAYS: tuple[int, ...] = (
    1,
    3,
    5,
    7,
    14,
    30,
    60,
    90,
    120,
    150,
    180,
    365,
    400,
    545,
    731,
    1096,
    1827,
    2192,
    2557,
    2922,
    3288,
    3653,
)


class CloudWatchLogsConfigError(ValueError):
    """Raised when the ``cloudwatch_logs`` block is invalid."""


def validate_cloudwatch_logs_config(raw: object) -> dict[str, int]:
    """Return the block merged over :data:`CLOUDWATCH_LOGS_DEFAULTS`.

    ``None`` (the block is absent, as in a cdk.json from an earlier release)
    means the defaults. Keys starting with ``_comment`` are documentation and
    are skipped. ``retention_days`` must be an integer (not a boolean) that
    CloudWatch Logs accepts (:data:`CLOUDWATCH_LOGS_RETENTION_DAYS`).

    Raises:
        CloudWatchLogsConfigError: The block is not an object, names an
            unknown key, or holds a retention CloudWatch Logs rejects.
    """
    key = CLOUDWATCH_LOGS_CONTEXT_KEY
    if raw is None:
        return dict(CLOUDWATCH_LOGS_DEFAULTS)
    if not isinstance(raw, Mapping):
        raise CloudWatchLogsConfigError(
            f"{key} must be an object, got {type(raw).__name__}: {raw!r}"
        )
    settings = {
        str(name): value for name, value in raw.items() if not str(name).startswith("_comment")
    }
    unknown = sorted(name for name in settings if name not in CLOUDWATCH_LOGS_DEFAULTS)
    if unknown:
        raise CloudWatchLogsConfigError(
            f"{key} contains unknown key(s): "
            + ", ".join(f"{key}.{name}" for name in unknown)
            + "; allowed keys: "
            + ", ".join(f"{key}.{name}" for name in CLOUDWATCH_LOGS_DEFAULTS)
        )
    merged = dict(CLOUDWATCH_LOGS_DEFAULTS)
    retention_days = settings.get("retention_days", merged["retention_days"])
    if type(retention_days) is not int or retention_days not in CLOUDWATCH_LOGS_RETENTION_DAYS:
        raise CloudWatchLogsConfigError(
            f"{key}.retention_days must be one of the retention periods CloudWatch Logs "
            f"accepts ({', '.join(str(days) for days in CLOUDWATCH_LOGS_RETENTION_DAYS)}), "
            f"got {retention_days!r}"
        )
    merged["retention_days"] = retention_days
    return merged
