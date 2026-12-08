"""The AWS partitions GCO deploys to, and the features each one lacks.

A GCO deployment lives in one AWS partition: ``deployment_regions`` must name
Regions of a single partition (``gco.stacks.constants.validated_deployment_partition``).
The partitions run the same services behind the same APIs, but each one lacks
some features GCO uses. :data:`GAPS` records those gaps, each with the AWS page
that states it, and every consumer reads them from here:

* ``ConfigLoader`` refuses a feature cdk.json turns on where the partition
  lacks it, and turns a feature that is on by default off there with a warning
  (``ConfigLoader.partition_gap``).
* ``app.py``'s Lambda tracing aspect leaves X-Ray tracing off where Lambda has
  no X-Ray integration.
* ``gco`` refuses ``--via-ssm`` where Session Manager is missing
  (``cli/cluster_tunnel.py``).
* ``tests/test_partition_synthesis.py``, the ``unit:cdk:partitions`` CI job,
  synthesizes the app for each of :data:`PARTITIONS` and checks the templates
  against these gaps and with cfn-lint.
* docs/PARTITIONS.md lists them; ``tests/test_partitions.py`` holds its table to
  :data:`GAPS`.

A feature missing from :data:`GAPS` was not found missing in the partition's
service-difference guide, which is not proof that it works there. When GCO
starts to use a feature, read the guides and add the gaps it has.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType


@dataclass(frozen=True)
class Partition:
    """One AWS partition GCO deploys to.

    ``regions`` are the Regions ``unit:cdk:partitions`` deploys to: the first
    holds the global, API Gateway and monitoring stacks and the rest (or the
    first, when it is the only one) the regional stacks, the shape of the
    shipped cdk.json. ``guide`` is the AWS page that lists how the partition's
    services differ, empty for the commercial partition.
    """

    name: str
    title: str
    regions: tuple[str, ...]
    guide: str

    def deployment_regions(self) -> dict[str, object]:
        """The cdk.json ``deployment_regions`` block that deploys to :attr:`regions`."""
        control, *workloads = self.regions
        return {
            "global": control,
            "api_gateway": control,
            "monitoring": control,
            "regional": workloads or [control],
        }


#: The partitions GCO supports, by SDK partition name.
PARTITIONS: Mapping[str, Partition] = MappingProxyType(
    {
        "aws": Partition("aws", "the AWS commercial partition", ("us-east-2", "us-east-1"), ""),
        "aws-cn": Partition(
            "aws-cn",
            "AWS China",
            ("cn-northwest-1", "cn-north-1"),
            "https://docs.amazonaws.cn/en_us/aws/latest/userguide/services.html",
        ),
        "aws-us-gov": Partition(
            "aws-us-gov",
            "AWS GovCloud (US)",
            ("us-gov-west-1", "us-gov-east-1"),
            "https://docs.aws.amazon.com/govcloud-us/latest/UserGuide/using-services.html",
        ),
        "aws-eusc": Partition(
            "aws-eusc",
            "the AWS European Sovereign Cloud",
            ("eusc-de-east-1",),
            "https://docs.aws.eu/esc/latest/userguide/services.html",
        ),
    }
)

_CN = PARTITIONS["aws-cn"].guide.rsplit("/", 1)[0]
_GOV = PARTITIONS["aws-us-gov"].guide.rsplit("/", 1)[0]
_ESC = PARTITIONS["aws-eusc"].guide.rsplit("/", 1)[0]


@dataclass(frozen=True)
class Gap:
    """A feature GCO uses that some partitions lack.

    ``lacking`` names what is missing, as the object of "does not offer";
    ``effect`` says what GCO does about it,
    and ``sources`` maps each partition that lacks it to the AWS page that
    says so.
    """

    feature: str
    lacking: str
    effect: str
    sources: Mapping[str, str]

    @property
    def partitions(self) -> frozenset[str]:
        """The partitions that lack the feature."""
        return frozenset(self.sources)


def _gap(feature: str, lacking: str, effect: str, **sources: str) -> Gap:
    """A :class:`Gap`; ``sources`` are keyed by partition name with ``-`` written ``_``."""
    return Gap(
        feature,
        lacking,
        effect,
        MappingProxyType({name.replace("_", "-"): url for name, url in sources.items()}),
    )


_PCS_REGIONS = "https://docs.aws.amazon.com/pcs/latest/userguide/service-endpoints-quotas.html"

#: Every known gap, in the order docs/PARTITIONS.md lists them.
GAPS: tuple[Gap, ...] = (
    _gap(
        "global_accelerator",
        "AWS Global Accelerator",
        "Requests enter through each Region's IAM-authenticated API Gateway bridge instead.",
        aws_cn=PARTITIONS["aws-cn"].guide,
        aws_us_gov=PARTITIONS["aws-us-gov"].guide,
        aws_eusc=PARTITIONS["aws-eusc"].guide,
    ),
    _gap(
        "transaction_search",
        "CloudWatch Transaction Search, without which X-Ray drops the spans sent to its "
        "OTLP endpoint",
        "Tracing is turned off: the services export no spans and no Region turns on "
        "Transaction Search.",
        aws_us_gov=f"{_GOV}/govcloud-cw.html",
        aws_eusc=f"{_ESC}/xray.html",
    ),
    _gap(
        "lambda_xray",
        "X-Ray tracing of Lambda functions",
        "Lambda functions run with PassThrough tracing instead of Active.",
        aws_eusc=f"{_ESC}/lambda.html",
    ),
    _gap(
        "dynamodb_vector_index",
        "DynamoDB vector indexes",
        "mission_memory is turned off and vector_store is refused.",
        aws_eusc="https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/"
        "VectorSearch.Requirements.html",
    ),
    _gap(
        "dynamodb_global_tables",
        "DynamoDB global tables",
        "vector_store, a global table, is refused.",
        aws_eusc=f"{_ESC}/dynamodb.html",
    ),
    _gap(
        "bedrock",
        "Amazon Bedrock",
        "mission_memory is turned off, and vector_store and the bedrock-runtime VPC endpoint "
        "are refused. Mission, Swarm, autopilot and the capacity advisor cannot run.",
        aws_cn=PARTITIONS["aws-cn"].guide,
    ),
    _gap(
        "bedrock_privatelink",
        "PrivateLink endpoints for Amazon Bedrock",
        "The bedrock-runtime VPC endpoint is refused.",
        aws_eusc=f"{_ESC}/bedrock.html",
    ),
    _gap(
        "ecr_privatelink",
        "PrivateLink endpoints for Amazon ECR",
        "The ecr.api and ecr.dkr VPC endpoints are refused, and so is analytics_environment, "
        "whose VPC reaches ECR only through them.",
        aws_eusc=f"{_ESC}/ecr.html",
    ),
    _gap(
        "sqs_privatelink",
        "PrivateLink endpoints for Amazon SQS",
        "The sqs VPC endpoint is refused.",
        aws_eusc=f"{_ESC}/sqs.html",
    ),
    _gap(
        "cognito_user_pools",
        "Amazon Cognito user pools",
        "analytics_environment, whose Studio sign-in is a user pool, is refused.",
        aws_cn=f"{_CN}/cognito.html",
    ),
    _gap(
        "elasticache_valkey_9",
        "Valkey 9 on ElastiCache",
        "valkey, a Valkey 9 serverless cache, is refused.",
        aws_eusc=f"{_ESC}/elasticache.html",
    ),
    _gap(
        "fsx_lustre_scratch",
        "the FSx for Lustre scratch deployment types",
        "fsx_lustre with a SCRATCH_1 or SCRATCH_2 deployment_type is refused; PERSISTENT_1 "
        "and PERSISTENT_2 deploy.",
        aws_cn=f"{_CN}/fsx.html",
        aws_eusc=f"{_ESC}/fsx.html",
    ),
    _gap(
        "aurora_scale_to_zero",
        "Aurora Serverless v2 scaling to 0 ACUs",
        "aurora_pgvector with a min_acu of 0 is refused.",
        aws_us_gov=f"{_GOV}/govcloud-aurora.html",
    ),
    _gap(
        "pcs",
        "AWS Parallel Computing Service (PCS)",
        "pcs is refused.",
        aws_cn=_PCS_REGIONS,
        aws_eusc=_PCS_REGIONS,
    ),
    _gap(
        "session_manager",
        "Systems Manager Session Manager",
        "gco refuses --via-ssm, and the synth warns when eks_cluster.endpoint_access is "
        "PRIVATE: reach the EKS API over a VPN or Direct Connect, or allow your networks "
        "with PUBLIC_AND_PRIVATE.",
        aws_eusc=f"{_ESC}/systems-manager.html",
    ),
    _gap(
        "capacity_blocks",
        "EC2 Capacity Blocks for ML",
        "Nothing changes in the deployment; gco capacity finds no Capacity Blocks to reserve.",
        aws_eusc=f"{_ESC}/ec2.html",
    ),
)

_GAPS_BY_FEATURE: Mapping[str, Gap] = MappingProxyType({gap.feature: gap for gap in GAPS})


def gap_for(partition: str, feature: str) -> Gap | None:
    """The gap that keeps ``feature`` out of ``partition``, or ``None`` if it has the feature.

    Raises:
        KeyError: ``feature`` is not one of :data:`GAPS` (a typo would
            otherwise read as "available everywhere").
    """
    gap = _GAPS_BY_FEATURE[feature]
    return gap if partition in gap.sources else None


def gaps_of(partition: str) -> tuple[Gap, ...]:
    """Every gap of ``partition``, in :data:`GAPS` order."""
    return tuple(gap for gap in GAPS if partition in gap.sources)


def describe_gap(gap: Gap, partition: str) -> str:
    """A clause for a refusal or warning: where, what is missing, and the source.

    ``partition`` must be one of the gap's partitions.

    For example ``the AWS European Sovereign Cloud does not offer Valkey 9 on
    ElastiCache (https://docs.aws.eu/...)``.
    """
    title = PARTITIONS[partition].title
    return f"{title} does not offer {gap.lacking} ({gap.sources[partition]})"


def partition_of(region: str) -> str | None:
    """The SDK partition of ``region``, or ``None`` when the installed SDK does not know it."""
    import boto3

    try:
        return str(boto3.Session().get_partition_for_region(region))
    except Exception:  # botocore raises its own UnknownRegionError, among others
        return None
