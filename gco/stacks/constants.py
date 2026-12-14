"""Pinned version constants for GCO infrastructure.

Single source of truth for all version-pinned infrastructure components.
Centralising these makes it easy to:

1. See every pinned version at a glance
2. Update versions in one place
3. Let the dependency scanner (`.github/scripts/dependency-scan.sh`)
   find them with a simple import instead of regex scraping
4. Write tests that assert versions haven't drifted

When updating a version here, also check:
- ``lambda/helm-installer/charts.yaml`` for Helm chart versions
- ``requirements-lock.txt`` for Python dependency versions
- ``cdk.json`` context for ``kubernetes_version``
- ``gco/stacks/default_images.json`` for the default container images
  (then run ``python scripts/sync_image_refs.py --write``)

The dependency scanner runs monthly and opens an issue when any of
these fall behind the latest available release.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from functools import lru_cache
from types import MappingProxyType
from typing import Any

# Resource-governance defaults live in gco.resource_governance (a
# runtime-shippable module) because the manifest/queue processors need the
# same values inside their container images, whose build context deliberately
# excludes gco/stacks/** (see _SERVICE_IMAGE_COMMON_EXCLUDES in the regional
# stack). Re-exported here so synth-side code keeps one import home.
from gco.resource_governance import (
    DEFAULT_MANIFEST_RESOURCE_CAPS as DEFAULT_MANIFEST_RESOURCE_CAPS,
)
from gco.resource_governance import (
    DEFAULT_RESOURCE_QUOTA as DEFAULT_RESOURCE_QUOTA,
)
from gco.stacks.default_images import default_image

# ---------------------------------------------------------------------------
# Lambda Runtimes
# ---------------------------------------------------------------------------
# Keep every Lambda language runtime here rather than spelling enum members in
# individual stacks. The monthly dependency scan compares these constants with
# the newest managed runtimes exposed by aws-cdk-lib and checks the Node major
# against .nvmrc, package.json, and Dockerfile.cli.
LAMBDA_PYTHON_RUNTIME = "PYTHON_3_14"
"""CDK enum name for Python Lambdas (``lambda_.Runtime.PYTHON_3_14``)."""

LAMBDA_NODEJS_RUNTIME = "NODEJS_26_X"
"""CDK enum name for Node.js Lambdas (``lambda_.Runtime.NODEJS_26_X``)."""

LAMBDA_OPENSSL_CONF = "/var/task/openssl.cnf"
"""``OPENSSL_CONF`` of the Python Lambdas on the request path.

They are the two API proxies, which call the internal load balancer, and the
cross-region aggregator, which calls the regional API Gateway endpoints.
Lambda unpacks a function's code at ``/var/task``, and those functions ship
``openssl.cnf`` beside their handler (canonical copy:
``lambda/tls-shared/openssl.cnf``). The Lambda runtime's system crypto policy
offers classical key exchange groups only; the file puts the X25519MLKEM768
hybrid group first, so their TLS 1.3 handshakes use post-quantum key exchange.
"""

LAMBDA_SOURCE_ASSET_EXCLUDE = (
    "__pycache__",
    "*.pyc",
    "*.pyo",
    ".mypy_cache",
    ".pytest_cache",
    ".DS_Store",
)
"""Local caches never packaged from a ``lambda/`` source directory.

A test run that imports a handler writes its bytecode next to it, and these
files would otherwise ship in the function's zip and enter its asset hash, so
a working checkout would publish different code than a clean clone of the
same commit. CDK matches a pattern without a slash against every name below
the asset directory. ``gco.stacks.lambda_assets.lambda_source_code`` applies
them to the zipped source directories, and the CLI leaves the same caches out
of its own Lambda builds (``cli/stacks/asset_builds.py``).
"""


# ---------------------------------------------------------------------------
# Deployment Region Contract
# ---------------------------------------------------------------------------
@lru_cache(maxsize=1)
def cloudformation_region_partitions() -> Mapping[str, str]:
    """Return immutable SDK-known CloudFormation Region-to-partition metadata.

    Botocore endpoint metadata covers every AWS partition and requires neither
    credentials nor a network request. Keeping this dynamic avoids a project
    allowlist that would reject opt-in, sovereign, or newly supported Regions
    already known to the installed SDK.
    """
    import boto3

    session = boto3.Session()
    region_partitions: dict[str, str] = {}
    for partition in session.get_available_partitions():
        for region in session.get_available_regions(
            "cloudformation",
            partition_name=partition,
        ):
            recorded_partition = region_partitions.setdefault(region, partition)
            if recorded_partition != partition:
                raise RuntimeError(
                    "AWS SDK endpoint metadata assigns CloudFormation region "
                    f"{region!r} to both {recorded_partition!r} and {partition!r}"
                )
    if not region_partitions:
        raise RuntimeError("AWS SDK endpoint metadata contains no CloudFormation regions")
    return MappingProxyType(region_partitions)


@lru_cache(maxsize=1)
def known_cloudformation_regions() -> frozenset[str]:
    """Return every AWS SDK-known Region that exposes CloudFormation."""
    return frozenset(cloudformation_region_partitions())


def validated_deployment_partition(
    regions: Collection[object],
    *,
    region_partitions: Mapping[str, str] | None = None,
) -> str:
    """Require a deployment topology to resolve to exactly one AWS partition.

    A single credentials/account context and this application's cross-stack
    references cannot span commercial, China, GovCloud, or ISO partitions.
    Region count remains deliberately unlimited within the selected partition.
    """
    if not regions:
        raise ValueError("At least one deployment region must be specified")

    metadata = (
        cloudformation_region_partitions() if region_partitions is None else region_partitions
    )
    if not metadata:
        raise RuntimeError("AWS SDK endpoint metadata contains no CloudFormation regions")

    regions_by_partition: dict[str, list[str]] = {}
    for region in regions:
        if not isinstance(region, str) or region not in metadata:
            raise ValueError(
                f"Invalid region {region!r}; expected an AWS region with a "
                "CloudFormation endpoint known to the installed SDK"
            )
        partition = metadata[region]
        regions_by_partition.setdefault(partition, []).append(region)

    if len(regions_by_partition) != 1:
        details = "; ".join(
            f"{partition}: {', '.join(sorted(partition_regions))}"
            for partition, partition_regions in sorted(regions_by_partition.items())
        )
        raise ValueError(
            f"Deployment regions must all belong to a single AWS partition; found {details}"
        )
    return next(iter(regions_by_partition))


#: Live-validation-only context that keeps AWS-managed EFS automatic backups
#: from outliving a disposable stack for the service's fixed retention window.
#: The regional stack's file system and the analytics stack's Studio EFS honor
#: it; normal deployments omit this key and keep their automatic backups.
LIVE_VALIDATION_DISABLE_EFS_BACKUPS_CONTEXT = "gco_live_validation_disable_efs_automatic_backups"

CONTROL_PLANE_ONLY_CONTEXT_KEY = "gco:control-plane-only"
"""Run-scoped CDK context key that synthesizes the app with zero workload Regions.

Passing ``--context gco:control-plane-only=true`` makes ``ConfigLoader`` report an
empty ``deployment_regions.regional`` without editing ``cdk.json``, so the
synthesized app contains only the global, API Gateway, and monitoring stacks.
``gco upgrade`` uses it to update the monitoring stack in place so it stops
referencing the regional stacks before those are destroyed and recreated. Any
value other than the string ``"true"`` (case-insensitive) leaves the configured
Region list alone.
"""


def control_plane_only_requested(value: object) -> bool:
    """Return whether a ``gco:control-plane-only`` context value opts in."""
    if value is True:
        return True
    return isinstance(value, str) and value.strip().lower() == "true"


def validated_regional_deployment_regions(
    value: object,
    *,
    known_regions: Collection[str] | None = None,
) -> tuple[str, ...]:
    """Return a unique, possibly empty list of SDK-known workload Regions.

    There is deliberately no project-specific allowlist, minimum, or maximum
    count. An empty list is a valid *control-plane-only* topology: the global,
    API Gateway, and monitoring stacks stand with no regional cluster behind
    them, which is how a deployment is scaled to zero workload Regions (and
    what ``gco upgrade`` passes through while it recreates them). The optional
    ``known_regions`` argument lets callers reuse endpoint metadata they have
    already loaded while preserving this one validation contract.
    """
    if not isinstance(value, list):
        raise ValueError("deployment_regions.regional must be a list of AWS region names")

    regions: list[str] = []
    valid_regions = (
        known_cloudformation_regions() if known_regions is None else frozenset(known_regions)
    )
    if not valid_regions:
        raise RuntimeError("AWS SDK endpoint metadata contains no CloudFormation regions")

    for region in value:
        if not isinstance(region, str) or region not in valid_regions:
            raise ValueError(
                f"Invalid region {region!r}; expected an AWS region with a "
                "CloudFormation endpoint known to the installed SDK"
            )
        regions.append(region)
    if len(regions) != len(set(regions)):
        raise ValueError("Duplicate regions found in configuration")
    return tuple(regions)


# ---------------------------------------------------------------------------
# HTTP Request Body Limits
# ---------------------------------------------------------------------------
DEFAULT_MAX_REQUEST_BODY_BYTES = 1_048_576
"""Default hard cap shared by API ingress and in-cluster request middleware."""

MAX_CONFIGURABLE_REQUEST_BODY_BYTES = 10 * 1024 * 1024
"""Largest supported cap; matches API Gateway's request payload ceiling."""

# The cross-region aggregator has a deliberately read-mostly regional contract.
# Keep both its identity policy and each regional API resource policy generated
# from this exact allowlist so a compromised aggregator cannot reach unrelated
# control-plane mutations exposed by the regional greedy route. The entries are
# exactly the regional routes lambda/cross-region-aggregator/handler.py calls;
# other callers (for example ``gco jobs policy`` reading GET api/v1/policy)
# sign with their own identity, not the aggregator's role.
AGGREGATOR_REGIONAL_API_ROUTES = (
    ("GET", "api/v1/jobs"),
    ("DELETE", "api/v1/jobs"),
    ("GET", "api/v1/health"),
    ("GET", "api/v1/status"),
)


def validated_request_body_limit(value: object) -> int:
    """Return a safe request-body limit or reject an inconsistent deployment."""
    if type(value) is not int or value < 1 or value > MAX_CONFIGURABLE_REQUEST_BODY_BYTES:
        raise ValueError(
            "max_request_body_bytes must be an integer between 1 and "
            f"{MAX_CONFIGURABLE_REQUEST_BODY_BYTES}"
        )
    return value


# ---------------------------------------------------------------------------
# API Gateway Auth Secret
# ---------------------------------------------------------------------------
# Physical name of the Secrets Manager secret that holds the rotating HMAC
# signing key used by trusted API Gateway proxy Lambdas. It is created by
# ``GCOApiGatewayGlobalStack`` (in the ``api_gateway`` region) and read by the
# regional service-account role and regional API proxy Lambda. The historical
# ``api-gateway-auth-token`` suffix is retained to avoid replacing deployments.


def api_gateway_auth_secret_name(project_name: str) -> str:
    """Secrets Manager name for the proxy-to-backend HMAC signing key.

    Derived from ``project_name`` (``<project_name>/api-gateway-auth-token``)
    so two deployments in the same account+region do not collide on the secret
    name. For the default ``project_name="gco"`` this renders
    ``gco/api-gateway-auth-token`` — byte-for-byte identical to the pre-#139
    literal, so existing deployments see no resource replacement.

    Single source of truth shared by the call sites that must agree exactly:

    1. ``GCOApiGatewayGlobalStack._create_secret`` — the ``secret_name`` the
       secret is actually created with.
    2. ``GCORegionalStack`` (the manifest-processor, inference-proxy and
       health-monitor roles) and ``GCORegionalApiGatewayStack`` (both proxy
       Lambda roles) — the IAM ``Resource`` granting read access to the
       secret: ``arn:<partition>:secretsmanager:<API Gateway Region>:<account>:
       secret:<this name>-??????``. Building it from the name renders the same
       grant in every topology, whereas the passed-in cross-stack reference
       becomes a native export when the stacks share a Region (issue #125,
       PR #461). ``-??????`` matches the six random characters Secrets Manager
       appends to the name in the ARN and nothing else, so the grant needs no
       cdk-nag acknowledgment.

    Call this helper with the stack's ``project_name`` rather than re-typing
    the name. ``tests/test_cdk_synthesis_matrix.py`` checks every rendered
    grant on the secret against the API Gateway Region.
    """
    return f"{project_name}/api-gateway-auth-token"  # nosec B105  # secret path/name, not a credential


def cross_region_aggregator_role_name(project_name: str) -> str:
    """IAM role name used by regional API resource-policy principals.

    IAM roles are global within an account, and the role ARN is embedded in
    API Gateway resource policies synthesized in other regions. A deterministic
    project-scoped physical name avoids an unsupported cross-region
    CloudFormation export. ``project_name`` is validated at 31 characters, so
    this 24-character suffix keeps the result below IAM's 64-character limit.
    """
    return f"{project_name}-cross-region-aggregator"


# ---------------------------------------------------------------------------
# Backend TLS private PKI
# ---------------------------------------------------------------------------


def backend_tls_server_name(project_name: str) -> str:
    """Private certificate identity asserted by every backend TLS client.

    The name deliberately does not need public DNS. Proxy clients connect to
    Global Accelerator or an internal ALB's real DNS name while sending this
    value as SNI and verifying it against the deployment-local root CA.
    """
    return f"backend.{project_name}.gco.internal"


def backend_tls_root_secret_name(project_name: str) -> str:
    """Secrets Manager name containing the deployment-local root private key."""
    return f"{project_name}/backend-tls/root-ca"


def backend_tls_root_ca_parameter_name(project_name: str) -> str:
    """SSM parameter containing only the public root trust bundle."""
    return f"/{project_name}/backend-tls/root-ca.pem"


def backend_tls_certificate_parameter_prefix(project_name: str) -> str:
    """SSM prefix under which regional imported-certificate ARNs are stored."""
    return f"/{project_name}/backend-tls/certificate-arn/"


def backend_tls_certificate_arn_parameter_name(project_name: str, region: str) -> str:
    """SSM parameter containing one region's stable imported ACM ARN."""
    return f"{backend_tls_certificate_parameter_prefix(project_name)}{region}"


# ---------------------------------------------------------------------------
# EKS Add-on Versions
# ---------------------------------------------------------------------------
# Pinned to specific eksbuild versions for reproducible deployments.
# The dependency scanner checks ``aws eks describe-addon-versions`` monthly
# and opens an issue when newer builds are available.

EKS_ADDON_POD_IDENTITY_AGENT = "v1.5.0-eksbuild.3"
"""EKS Pod Identity Agent — enables IRSA and Pod Identity for service accounts."""

EKS_ADDON_METRICS_SERVER = "v0.9.1-eksbuild.2"
"""Kubernetes Metrics Server — provides CPU/memory metrics for HPA and ``kubectl top``.

The ``v0.9.x`` line registers only ``metrics.k8s.io/v1beta1``; the ``v1`` API
that went GA in Kubernetes 1.37 arrives with a later metrics-server release.
The two in-cluster callers (``gco.services.health_monitor`` and the jobs API
route) read the version through ``METRICS_API_VERSION`` in
``gco/k8s_api_versions.py``. When this pin moves to a release that also
registers ``v1`` (upstream ``master`` does; expected from ``v0.10.x``), flip
that constant.
"""

EKS_ADDON_EFS_CSI_DRIVER = "v3.6.0-eksbuild.1"
"""Amazon EFS CSI Driver — mounts EFS file systems as Kubernetes persistent volumes."""

EKS_ADDON_CLOUDWATCH_OBSERVABILITY = "v8.0.1-eksbuild.1"
"""Amazon CloudWatch Observability — Container Insights, Prometheus metrics, FluentBit logs."""

EKS_ADDON_FSX_CSI_DRIVER = "v1.11.0-eksbuild.1"
"""Amazon FSx CSI Driver — mounts FSx for Lustre file systems as Kubernetes persistent volumes."""

# ---------------------------------------------------------------------------
# Mixed-compute add-ons (only with SageMaker HyperPod)
# ---------------------------------------------------------------------------
# EKS Auto Mode provides pod networking, kube-proxy and cluster DNS only for
# the nodes it manages. HyperPod instance groups are SageMaker-launched EC2
# instances — self-managed nodes to EKS — and AWS documents that in a cluster
# that mixes Auto Mode with other compute the VPC CNI, kube-proxy and CoreDNS
# add-ons "remain necessary" (EKS User Guide, "Amazon EKS add-ons",
# Considerations for Amazon EKS Auto Mode). Their manifests carry anti-affinity
# against ``eks.amazonaws.com/compute-type=auto``: the two DaemonSets land only
# on the HyperPod nodes, and CoreDNS (whose ``computeTypes`` include ``auto``)
# runs on the Auto Mode nodes and publishes the ``kube-dns`` Service that
# kube-proxy on the HyperPod nodes routes to — Auto Mode's own cluster DNS has
# no Service for them to reach. ``HyperpodCluster`` creates the three only when
# ``hyperpod.enabled``; a Region without HyperPod stays a pure Auto Mode cluster.

EKS_ADDON_VPC_CNI = "v1.23.3-eksbuild.2"
"""Amazon VPC CNI — pod networking on the HyperPod nodes (``aws-node``, node role credentials)."""

EKS_ADDON_COREDNS = "v1.14.7-eksbuild.35"
"""CoreDNS — cluster DNS for pods on the HyperPod nodes; its pods run on the Auto Mode nodes."""

EKS_ADDON_KUBE_PROXY_BY_MINOR: Mapping[str, str] = MappingProxyType(
    {
        "1.35": "v1.35.3-eksbuild.69",
        "1.36": "v1.36.0-eksbuild.65",
        "1.37": "v1.37.0-eksbuild.39",
    }
)
"""kube-proxy builds per EKS minor — EKS publishes kube-proxy per Kubernetes minor.

The regional stack picks the entry for ``cdk.json`` ``kubernetes_version``
(:func:`kube_proxy_addon_version`); an EKS upgrade adds the new minor here
(docs/MAINTENANCE.md, "Upgrading the EKS Kubernetes version").
"""


def kube_proxy_addon_version(kubernetes_version: str) -> str:
    """The kube-proxy add-on build pinned for ``kubernetes_version`` (``"1.36"``)."""
    try:
        return EKS_ADDON_KUBE_PROXY_BY_MINOR[kubernetes_version]
    except KeyError:
        known = ", ".join(sorted(EKS_ADDON_KUBE_PROXY_BY_MINOR))
        raise ValueError(
            f"no kube-proxy add-on build is pinned for EKS {kubernetes_version} "
            f"(pinned: {known}); add it to EKS_ADDON_KUBE_PROXY_BY_MINOR in "
            "gco/stacks/constants.py — see docs/MAINTENANCE.md, "
            "'Upgrading the EKS Kubernetes version'"
        ) from None


# ---------------------------------------------------------------------------
# EKS Cluster Subnet Constraints
# ---------------------------------------------------------------------------
# A few Availability Zones cannot host the subnets you pass when creating an
# EKS cluster (the control-plane elastic network interfaces). EKS rejects
# cluster creation if any supplied subnet is in one of these zones. The
# constraint is published by *Availability Zone ID* (e.g. ``use1-az3``), which
# is stable across accounts — unlike the AZ *name* (``us-east-1e``), which AWS
# randomizes per account. Match by ID, then resolve to this account's names.
# Source: https://docs.aws.amazon.com/eks/latest/userguide/network-reqs.html
# ("Subnet requirements for clusters" — disallowed Availability Zone IDs).

EKS_UNSUPPORTED_AZ_IDS: dict[str, tuple[str, ...]] = {
    "us-east-1": ("use1-az3",),
    "us-west-1": ("usw1-az2",),
    "ca-central-1": ("cac1-az3",),
}
"""AWS-region → Availability Zone IDs that cannot hold EKS cluster subnets.

The regional VPC deliberately spans every AZ in the region (one public + one
private subnet each), but the EKS cluster's control-plane subnet selection must
exclude any subnet in these zones or ``CreateCluster`` fails with
``InvalidParameterException``. Regions absent from this map have no such
restriction. Keep in sync with the AWS EKS networking requirements doc.
"""

# ---------------------------------------------------------------------------
# Aurora PostgreSQL Engine Version
# ---------------------------------------------------------------------------
# Pinned to a specific minor version. The dependency scanner checks
# ``aws rds describe-db-engine-versions`` monthly for newer releases
# within the same major line.

AURORA_POSTGRES_VERSION = "17.11"
"""Aurora PostgreSQL engine version, applied via ``rds.AuroraPostgresEngineVersion.of()``.

A plain ``major.minor`` string rather than a CDK enum name: enum members lag
new RDS minor releases, which needlessly coupled an Aurora engine bump to an
aws-cdk-lib release. The dependency scanner validates this pin directly
against ``rds describe-db-engine-versions`` — the authoritative source — so
a newer minor is reported the day RDS ships it, independent of the CDK
library's enum catalog.
"""

# ---------------------------------------------------------------------------
# ElastiCache Serverless Valkey Engine Version
# ---------------------------------------------------------------------------

VALKEY_MAJOR_ENGINE_VERSION = "9"
"""Valkey major engine version of the optional ElastiCache Serverless cache.

``AWS::ElastiCache::ServerlessCache`` takes a major version as an integer
string ("8", "9"); ElastiCache Serverless applies minor and patch releases
itself. Raising it upgrades an existing cache in place, without downtime and
with the same endpoint (CloudFormation: "No interruption"); a cache cannot go
back to an older major. The monthly dependency scan compares this pin with
the newest Valkey major ``elasticache describe-cache-engine-versions`` lists.
"""
# ---------------------------------------------------------------------------
# Analytics Environment Constants
# ---------------------------------------------------------------------------
# Pinned values consumed by the optional analytics environment (SageMaker
# Studio, EMR Serverless, Cognito hosted UI, and the always-on
# Cluster_Shared_Bucket in ``GCOGlobalStack``). Keeping them here lets the
# analytics stack, the regional stack, the global stack, and the tests import
# from a single source of truth.

EMR_SERVERLESS_RELEASE_LABEL = "emr-spark-8.2.0"
"""EMR Serverless Spark release label used for ``emrserverless.CfnApplication``.

Pinned to a stable Spark release so analytics workloads get a reproducible
runtime across deployments. Update alongside the EKS add-ons above when a
newer EMR release is validated against the studio notebooks.

Two label families are valid for the ``SPARK`` application this pins: the
classic ``emr-N.x.y`` line (Spark 3; ``emr-7.14.0`` was the last pin on it)
and the AWS runtime for Apache Spark line, ``emr-spark-N.x.y`` (Spark 4;
``emr-spark-8.0.0`` GA, then ``8.1.0`` and ``8.2.0``), which is the current
major and the one pinned here. ``emr-spark-8.2.0`` (Spark 4.1.3, Iceberg,
Delta and Hudi unchanged from ``8.1.0``) runs every job and session with the
``balanced`` scaling profile unless it sets
``spark.emr-serverless.scalingProfile``; earlier labels ran with Spark's
dynamic-allocation defaults (``performance-optimized``). The monthly dependency scan ranks both families by version
and reports the newer one, so a future major shows up as "new major
available". Moving between families is a Spark major-version change for
every notebook that runs on the application; the repository ships no Spark
job of its own, so the pin carried no code change of ours.
"""

SAGEMAKER_ROLE_NAME_PREFIX = "AmazonSageMaker"
"""Required prefix for the SageMaker Studio execution role name.

Amazon SageMaker requires execution roles used by Studio domains to have a
name that starts with ``AmazonSageMaker`` so that AWS-managed policies and
service-linked trust relationships resolve correctly. Any role name generated
for ``SageMaker_Execution_Role`` must begin with this prefix.
"""


def cognito_domain_prefix_default(project_name: str) -> str:
    """Default prefix for the Cognito hosted-UI domain.

    Derived from ``project_name`` (``<project_name>-studio``). The full domain
    prefix is assembled at synth time by appending the account id (e.g.
    ``gco-studio-123456789012``) so it stays globally unique within
    ``cognito.UserPoolDomain``. Operators may override the prefix through the
    ``analytics_environment.cognito.domain_prefix`` field in ``cdk.json``.

    For ``project_name="gco"`` this renders ``gco-studio`` — identical to the
    pre-#139 literal.
    """
    return f"{project_name}-studio"


STUDIO_LOGIN_AUTHORIZATION_SCOPE = "aws.cognito.signin.user.admin"
"""OAuth scope the ``/studio/login`` method requires of its Cognito token.

A Cognito user pool authorizer treats the ``Authorization`` header as an ID
token when the method lists no scopes, and as an access token when it lists
some; ID tokens carry no ``scope`` claim, so requiring a scope means only
access tokens are accepted. ``gco analytics studio login`` signs in with
``AdminInitiateAuth``, and Cognito gives the access tokens of that API (and of
``InitiateAuth``) exactly one scope, this reserved one. A custom resource-
server scope would need either the hosted sign-in pages (an OAuth grant) or an
access-token-customizing pre-token-generation trigger, which the pool's Lite
feature plan does not offer.
"""

STUDIO_PRESIGNED_URL_EXPIRY_SECONDS = 300
"""Default expiry (in seconds) for SageMaker Studio presigned domain URLs.

Five minutes matches the shortest window accepted by
``CreatePresignedDomainUrl`` while still giving a user enough time to click
the link after the ``/studio/login`` Lambda returns it. The presigned-URL
Lambda reads this through the ``URL_EXPIRES_SECONDS`` environment variable
and callers may override it per-request.
"""


# ---------------------------------------------------------------------------
# S3 bucket naming policy
# ---------------------------------------------------------------------------
# No GCO stack sets an explicit ``bucket_name``. S3 bucket names live in one
# global namespace and S3 does not guarantee a deleted name becomes reusable
# promptly — a validation cycle hit ``BucketAlreadyExists`` on a
# project/account/region name three days after its previous incarnation was
# deleted. CloudFormation-generated names (``<stack>-<construct>-<random>``)
# are unique per stack instance, so destroy-and-redeploy, retained buckets
# from earlier deployments, and parallel deployments in one account can never
# collide. The owning stack publishes each bucket's identity (``name``,
# ``arn``, ``region``) as SSM parameters under a ``project_name``-derived
# prefix; every consumer resolves the bucket from that contract and nothing
# reconstructs a bucket name. ``tests/test_bucket_naming_contract.py``
# enforces the policy on the stack sources.


def cluster_shared_ssm_parameter_prefix(project_name: str) -> str:
    """SSM parameter namespace for the cluster-shared bucket metadata.

    Derived from ``project_name`` (``/<project_name>/cluster-shared-bucket``).
    ``GCOGlobalStack`` writes ``<prefix>/name``, ``<prefix>/arn``, and
    ``<prefix>/region`` under this path; ``GCORegionalStack`` (always) and
    ``GCOAnalyticsStack`` (when enabled) read them back via
    ``cr.AwsCustomResource`` against the global region. Treat the full paths as
    the contract — the bucket's physical name is CloudFormation-generated and
    is only knowable through them. For ``project_name="gco"`` this renders
    ``/gco/cluster-shared-bucket``.
    """
    return f"/{project_name}/cluster-shared-bucket"


def regional_shared_ssm_parameter_prefix(project_name: str) -> str:
    """SSM parameter namespace for the regional general-purpose bucket metadata.

    Derived from ``project_name`` (``/<project_name>/regional-shared-bucket``).
    Each ``GCORegionalStack`` provisions exactly one general-purpose bucket per
    region, unconditionally (no ``cdk.json`` toggle gates its existence), and
    writes ``<prefix>/name``, ``<prefix>/arn``, and ``<prefix>/region`` under
    this path **in its own region's** parameter store, exactly as the model
    bucket and cluster-shared bucket publish theirs. The CLI's regional upload
    and storage commands read them back to resolve the bucket — its physical
    name is CloudFormation-generated and never reconstructed — and pods read
    the ``gco-regional-shared-bucket`` ConfigMap instead. For
    ``project_name="gco"`` this renders ``/gco/regional-shared-bucket``.
    """
    return f"/{project_name}/regional-shared-bucket"


def regional_persistent_ssm_parameter_prefix(project_name: str) -> str:
    """SSM parameter namespace for a Region's persistent bucket metadata.

    Derived from ``project_name`` (``/<project_name>/regional-persistent-bucket``).
    Each ``GCORegionalPersistentStack`` writes ``<prefix>/name``,
    ``<prefix>/arn``, ``<prefix>/region`` and ``<prefix>/kms-key-arn`` in its own
    Region. The regional stack of the same Region reads them back at deploy
    time to grant its job-pod role access and to fill the
    ``gco-regional-persistent-bucket`` ConfigMap, and ``gco storage`` resolves
    the ``regional-persistent:<region>`` alias from ``<prefix>/name``. For
    ``project_name="gco"`` this renders ``/gco/regional-persistent-bucket``.
    """
    return f"/{project_name}/regional-persistent-bucket"


def s3_bucket_kms_conditions(*, region: str, bucket_arn: str, url_suffix: str) -> dict[str, Any]:
    """KMS conditions confining a ``Resource: *`` key grant to S3's use for one bucket.

    For a bucket whose key ARN the granting stack cannot see (it lives in
    another stack): ``kms:ViaService`` admits only requests S3 makes in the
    bucket's region, and ``kms:EncryptionContext:aws:s3:arn`` only those for
    this bucket. S3 sends the bucket ARN as the context when the bucket uses
    an S3 Bucket Key and the object ARN when it does not, so both forms match.
    Used for the cluster-shared and model buckets by the regional stack's
    roles and by the analytics stack's SageMaker execution role.
    """
    return {
        "StringEquals": {"kms:ViaService": f"s3.{region}.{url_suffix}"},
        "StringLike": {"kms:EncryptionContext:aws:s3:arn": [bucket_arn, f"{bucket_arn}/*"]},
    }


MOONCAKE_COLD_TIER_KEY_PREFIX = "mooncake-kv"
"""Object-key prefix the deprecated ``gco inference populate-kv`` uploads under.

``populate-kv`` writes to ``s3://<regional-shared-bucket>/mooncake-kv/<endpoint>/``.
Nothing reads those objects: the Mooncake store vLLM embeds in the role pods
has no S3 tier, and a bucket object is never a Mooncake cache entry. The prefix
stays reserved in the bucket's descriptor while ``populate-kv`` exists.
"""

# ---------------------------------------------------------------------------
# Cost Monitoring Constants
# ---------------------------------------------------------------------------
# Shared contract between the monitoring stack (which owns the cost report
# bucket, Glue database/table, and Athena workgroup and grants the regional
# cost-monitor roles through the bucket and key policies), the regional stacks
# (which let the cost-monitor role read the published bucket identity), the
# cost-monitor service (which resolves the bucket from SSM and writes Parquet
# reports), and the CLI (which queries Athena). Everything below is derived
# from ``project_name`` so two deployments in one account never collide.

COST_REPORT_SCHEDULED_PREFIX = "reports"
"""Object-key prefix for scheduled cost allocation reports.

The cost-monitor service writes Hive-partitioned Parquet objects under
``reports/region=<region>/date=<YYYY-MM-DD>/...`` and the Glue table's
partition projection reads the same layout — keep the two in lockstep.
"""

COST_REPORT_ADHOC_PREFIX = "adhoc"
"""Object-key prefix for ad-hoc (user-requested) cost reports.

Kept out of the scheduled ``reports/`` prefix so an ad-hoc report whose
window overlaps a scheduled window can never double-count in Athena
aggregations over the scheduled table.
"""

COST_ATHENA_RESULTS_PREFIX = "athena-results"
"""Object-key prefix for Athena query results inside the cost report bucket."""


def cost_report_ssm_parameter_prefix(project_name: str) -> str:
    """SSM parameter namespace for the cost report bucket identity.

    Derived from ``project_name`` (``/<project_name>/cost-report-bucket``).
    ``GCOMonitoringStack`` writes ``<prefix>/name``, ``<prefix>/arn``, and
    ``<prefix>/region`` under this path **in the monitoring region's**
    parameter store — the same publish-then-resolve contract the model,
    cluster-shared, and regional-shared buckets use. The bucket's physical
    name is CloudFormation-generated (see the S3 bucket naming policy above),
    so these parameters are the only way to learn it:

    * the per-region cost-monitor service reads ``<prefix>/name`` at runtime
      (``COST_REPORT_BUCKET_PARAMETER`` / ``COST_REPORT_BUCKET_PARAMETER_REGION``
      injected by ``GCORegionalStack``). The monitoring stack deploys *after*
      the regional stacks, so on a fresh deploy-all the parameter does not
      exist yet when the service first boots; it retries on every scheduled
      pass until it does;
    * the regional cost-monitor role is granted ``ssm:GetParameter`` on the
      ``/name`` parameter by literal ARN, while S3 and KMS access come from
      the monitoring stack's bucket and key policies (principal based);
    * ``gco storage`` and release validation read ``<prefix>/name`` and
      ``<prefix>/arn`` instead of reconstructing a name.

    For ``project_name="gco"`` this renders ``/gco/cost-report-bucket``.
    """
    return f"/{project_name}/cost-report-bucket"


def cost_glue_database_name(project_name: str) -> str:
    """Glue database name for cost analytics.

    Glue database names must not contain hyphens, so the project name's
    hyphens are folded to underscores (``gco`` renders ``gco_cost``).
    """
    return f"{project_name.replace('-', '_')}_cost"


COST_GLUE_ALLOCATION_TABLE = "allocation_reports"
"""Glue table over the scheduled cost allocation reports."""


def cost_athena_workgroup_name(project_name: str) -> str:
    """Athena workgroup name for cost analytics queries."""
    return f"{project_name}-cost"


MOONCAKE_MASTER_DEFAULT_IMAGE = default_image("vllm")
"""Default container image for the shared per-region Mooncake master.

The master StatefulSet runs the ``mooncake_master`` daemon (RPC + built-in HTTP
metadata server). That binary ships in the ``mooncake-transfer-engine`` package
that the upstream vLLM OpenAI server image already bundles, so the same pinned
image used for disaggregated prefill/decode pods also serves the master without
a separate build. The inference monitor reads this through the
``MOONCAKE_MASTER_IMAGE`` environment variable and a per-endpoint
``spec.mooncake.store.master_image`` overrides it.

The tag is the ``vllm`` pin in ``gco/stacks/default_images.json``, which
``cli/images.py:_DISAGGREGATED_DEFAULT_IMAGE`` (the disaggregated role-pod
default) reads through this constant, so the two cannot drift. Bump it there
when validating a new vLLM release.
"""
