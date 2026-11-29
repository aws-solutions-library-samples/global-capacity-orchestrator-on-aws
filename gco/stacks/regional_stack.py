"""
Regional stack for GCO (Global Capacity Orchestrator on AWS) - EKS cluster and ALB per region.

It creates all regional resources for a single AWS region. One instance is
deployed per region defined in cdk.json.

Resources Created:
    VPC & Networking:
        - VPC spanning every AZ in the region, public subnets (NAT), private subnets (EKS and ALB)
        - 2 NAT Gateways for high availability
        - VPC endpoints from cdk.json ``vpc_endpoints``: S3 and DynamoDB gateway
          endpoints by default; interface endpoints (STS, ECR, CloudWatch, SQS,
          SSM, Secrets Manager, KMS, EKS, EFS, Bedrock, X-Ray) opt-in
        - VPC Flow Logs (CloudWatch Logs, 30-day retention)

    EKS Cluster (Auto Mode):
        - Managed control plane with full logging (API, Audit, Authenticator, Controller Manager, Scheduler)
        - Built-in NodePools: system, general-purpose
        - Custom NodePools: gpu-x86-pool, gpu-keep-warm-pool, gpu-arm-pool,
          gpu-inference-pool, gpu-efa-pool, mooncake-efa-pool, neuron-pool,
          cpu-general-pool
        - IRSA roles for service accounts (Secrets Manager, SQS, DynamoDB, CloudWatch, S3, EFS)

    Load Balancing:
        - Internal ALB created from Gateway API resources by the self-managed
          AWS Load Balancer Controller
        - Always-deployed regional API bridge reaches the ALB through a VPC Lambda;
          direct caller access is optional in ``aws`` and required elsewhere
        - Global Accelerator endpoint registration in commercial ``aws`` only

    Storage:
        - EFS with dynamic provisioning (CSI driver, access points, encryption at rest + in transit)
        - FSx for Lustre (optional, toggled via cdk.json)
        - Valkey Serverless cache (optional)
        - Aurora Serverless v2 with pgvector (optional)

    Lambda Functions:
        - kubectl-applier: applies K8s manifests during deployment
        - helm-installer: installs Helm charts (KEDA, Volcano, KubeRay, etc.)
        - ga-registration: registers the ALB with Global Accelerator in ``aws``
        - transaction-search: switches on CloudWatch Transaction Search for the
          traced API services' X-Ray span export (never switches it off)
        - regional-api-proxy: separate-stack VPC proxy used by the always-on
          aggregation bridge and by optional direct callers in ``aws`` or the
          required regional workload ingress in other partitions

    Container Images:
        - Docker image assets (CDK bootstrap asset repository, content-hash
          tags) for health-monitor, manifest-processor, inference-proxy,
          inference-monitor, queue-processor, cost-monitor

    SQS:
        - Regional job queue + dead letter queue (for gco jobs submit-sqs)

Key Design Decisions:
    - EKS Auto Mode handles node provisioning — no managed node groups or Karpenter provisioners
    - NodePools use WhenEmpty consolidation for inference to avoid disrupting long-running pods
    - IRSA (IAM Roles for Service Accounts) for least-privilege pod-level AWS access
    - All optional features (FSx, Valkey, Aurora) are toggled via cdk.json context variables
    - Template variables in K8s manifests ({{PLACEHOLDER}}) are replaced at deploy time

Dependencies:
    - GCOGlobalStack (partition-wide state and, in ``aws``, Global Accelerator endpoint groups)
    - GCOApiGatewayGlobalStack (for auth secret ARN)

Modification Guide:
    - To add a new NodePool: add a YAML manifest in lambda/kubectl-applier-simple/manifests/ (40-49 range)
    - To add a new service: add its stage to dockerfiles/Dockerfile.service (discovery
      picks it up), call ``self._service_image_asset`` here, add a manifest in manifests/
    - To add a new optional feature: add a cdk.json context toggle, guard with if/else in this file
    - To change the EKS version: edit ``context.kubernetes_version`` in cdk.json and follow
      "Upgrading the EKS Kubernetes version" in docs/MAINTENANCE.md (kubectl, kind, Calico,
      add-on builds and the Python client move with it)
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any, ClassVar, cast

import aws_cdk.aws_eks_v2 as eks
from aws_cdk import (
    Annotations,
    CfnOutput,
    CfnResource,
    CustomResource,
    Duration,
    Fn,
    RemovalPolicy,
    Token,
)
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_eks as eks_l1  # L1 constructs (CfnPodIdentityAssociation)
from aws_cdk import aws_events as events
from aws_cdk import aws_events_targets as events_targets
from aws_cdk import aws_iam as iam
from aws_cdk import aws_kms as kms
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sqs as sqs
from aws_cdk import aws_ssm as ssm
from aws_cdk import custom_resources as cr
from constructs import Construct

from gco.config.config_loader import (
    ConfigLoader,
    ConfigValidationError,
    parse_bool_flag,
    read_block_flag,
)
from gco.eks_capabilities_config import CAPABILITY_TYPE_API_NAMES, enabled_capability_types
from gco.stacks.constants import (
    EKS_UNSUPPORTED_AZ_IDS,
    LAMBDA_PYTHON_RUNTIME,
    LIVE_VALIDATION_DISABLE_EFS_BACKUPS_CONTEXT,
)
from gco.stacks.lambda_assets import lambda_source_code
from gco.stacks.regional.buckets import (
    BucketsMixin,
    PersistentBucketIdentity,
    SharedBucketIdentity,
    _compute_kubectl_cluster_shared_replacements,
    _compute_kubectl_regional_persistent_replacements,
    _compute_kubectl_regional_shared_replacements,
)
from gco.stacks.regional.custom_resources import CustomResourceRoleMixin
from gco.stacks.regional.databases import DatabasesMixin
from gco.stacks.regional.eks_addons import EksAddonsMixin
from gco.stacks.regional.file_systems import FileSystemsMixin
from gco.stacks.regional.global_accelerator import GlobalAcceleratorMixin
from gco.stacks.regional.helm_installer import (
    _UNINSTALL_TIMEOUT_MINUTES,
    HelmInstallerMixin,
    _load_helm_chart_order,
)
from gco.stacks.regional.helm_values import (
    _HELM_CHART_CONFIG_KEYS,
    _HELM_OVERRIDE_CONTEXT_KEY,
    _LARGE_MEMORY_NODE_AFFINITY,
    _MANDATORY_CHART_KEYS,
    _MLFLOW_SERVICE_HOSTS,
    _MLFLOW_TUNNEL_HOSTS,
    _OBSERVABILITY_STORAGE_CLASS,
    _OFF_BY_DEFAULT_CHART_KEYS,
    _SERVICE_IMAGE_UID,
    HelmValuesMixin,
    _chart_tls_proxy_sidecar,
    _helm_chart_enabled,
    _helm_container_list_string,
    _mlflow_allowed_hosts,
    _parse_helm_enabled_overrides,
)
from gco.stacks.regional.hpc import HpcMixin
from gco.stacks.regional.images import (
    _SERVICE_IMAGE_COMMON_EXCLUDES,
    _SERVICE_IMAGES,
    ServiceImagesMixin,
)
from gco.stacks.regional.manifests import (
    KubernetesManifestsMixin,
    _augment_trusted_registries_with_project_ecr,
    _compute_kubectl_observability_replacements,
    _compute_kubectl_scheduler_replacements,
    _compute_kubectl_tracing_replacements,
    _decimal_string,
    _trusted_registries_base,
    _validated_manifest_caps,
    _validated_resource_quota,
)
from gco.stacks.regional.network import (
    _GATEWAY_ENDPOINT_SERVICES,
    _INTERFACE_ENDPOINT_SERVICES,
    NetworkMixin,
)
from gco.stacks.regional.service_roles import (
    _TRACING_EXPORT_NAG_REASON,
    INFERENCE_MONITOR_TABLE_ACTIONS,
    ServiceRolesMixin,
)

# <pyflowchart-code-diagram> BEGIN - auto-inserted, do not edit
# Flowchart(s) generated from this file:
#   * ``GCORegionalStack.__init__`` -> ``diagrams/code_diagrams/gco/stacks/regional_stack.GCORegionalStack___init__.html``
#     (PNG: ``diagrams/code_diagrams/gco/stacks/regional_stack.GCORegionalStack___init__.png``)
# After changing one of these functions, run ``python diagrams/generate.py --code-only``.
# <pyflowchart-code-diagram> END


#: GCORegionalStack, and the names other modules and tests import from here
#: that are defined in the gco.stacks.regional module each is imported from.
__all__ = [
    "INFERENCE_MONITOR_TABLE_ACTIONS",
    "_GATEWAY_ENDPOINT_SERVICES",
    "_HELM_CHART_CONFIG_KEYS",
    "_HELM_OVERRIDE_CONTEXT_KEY",
    "_INTERFACE_ENDPOINT_SERVICES",
    "_LARGE_MEMORY_NODE_AFFINITY",
    "_MANDATORY_CHART_KEYS",
    "_MLFLOW_SERVICE_HOSTS",
    "_MLFLOW_TUNNEL_HOSTS",
    "_OBSERVABILITY_STORAGE_CLASS",
    "_OFF_BY_DEFAULT_CHART_KEYS",
    "_SERVICE_IMAGES",
    "_SERVICE_IMAGE_COMMON_EXCLUDES",
    "_SERVICE_IMAGE_UID",
    "_TRACING_EXPORT_NAG_REASON",
    "_UNINSTALL_TIMEOUT_MINUTES",
    "GCORegionalStack",
    "PersistentBucketIdentity",
    "SharedBucketIdentity",
    "_augment_trusted_registries_with_project_ecr",
    "_chart_tls_proxy_sidecar",
    "_compute_kubectl_cluster_shared_replacements",
    "_compute_kubectl_observability_replacements",
    "_compute_kubectl_regional_persistent_replacements",
    "_compute_kubectl_regional_shared_replacements",
    "_compute_kubectl_scheduler_replacements",
    "_compute_kubectl_tracing_replacements",
    "_decimal_string",
    "_helm_chart_enabled",
    "_helm_container_list_string",
    "_load_helm_chart_order",
    "_mlflow_allowed_hosts",
    "_parse_helm_enabled_overrides",
    "_trusted_registries_base",
    "_validated_manifest_caps",
    "_validated_resource_quota",
]


_LIVE_VALIDATION_PROVIDER_LOG_CONTEXT = "gco_live_validation_retain_provider_log_groups"


#: Live-validation-only context that prevents AWS-managed EFS automatic backups
#: from outliving a disposable stack (see ``gco.stacks.constants``).
_LIVE_VALIDATION_DISABLE_EFS_BACKUPS_CONTEXT = LIVE_VALIDATION_DISABLE_EFS_BACKUPS_CONTEXT


def _explicit_context_bool(raw: object, *, key: str) -> bool:
    """Parse an optional top-level CDK context flag (``--context key=true``).

    Absent reads as false. Otherwise :func:`parse_bool_flag` decides: a JSON
    boolean, or ``"true"`` / ``"false"`` in any case (surrounding whitespace
    is ignored, as it always was here). Its error is re-raised as the
    ``ValueError`` the stack's other context checks raise.

    Raises:
        ValueError: If ``raw`` is neither a boolean nor one of the two strings.
    """
    if raw is None:
        return False
    try:
        return parse_bool_flag(raw.strip() if isinstance(raw, str) else raw, key)
    except ConfigValidationError as exc:
        raise ValueError(str(exc)) from exc


class GCORegionalStack(
    NetworkMixin,
    ServiceImagesMixin,
    CustomResourceRoleMixin,
    EksAddonsMixin,
    ServiceRolesMixin,
    HelmValuesMixin,
    BucketsMixin,
    FileSystemsMixin,
    HpcMixin,
    DatabasesMixin,
    GlobalAcceleratorMixin,
    HelmInstallerMixin,
    KubernetesManifestsMixin,
):
    """
    Regional resources stack for a single AWS region.

    Creates EKS cluster, load balancers, and supporting infrastructure
    for running GCO services in a specific region.

    Attributes:
        vpc: VPC with public/private subnets
        cluster: EKS Auto Mode cluster
    """

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        config: ConfigLoader,
        region: str,
        auth_secret_arn: str,
        **kwargs: Any,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        self.config = config
        self.deployment_region = region
        self.auth_secret_arn = auth_secret_arn
        self.disable_efs_automatic_backups = _explicit_context_bool(
            self.node.try_get_context(_LIVE_VALIDATION_DISABLE_EFS_BACKUPS_CONTEXT),
            key=_LIVE_VALIDATION_DISABLE_EFS_BACKUPS_CONTEXT,
        )
        self.provider_log_group_removal_policy = (
            RemovalPolicy.RETAIN
            if _explicit_context_bool(
                self.node.try_get_context(_LIVE_VALIDATION_PROVIDER_LOG_CONTEXT),
                key=_LIVE_VALIDATION_PROVIDER_LOG_CONTEXT,
            )
            else RemovalPolicy.DESTROY
        )
        supports_global_accelerator = getattr(config, "supports_global_accelerator", None)
        self.global_accelerator_enabled = (
            bool(supports_global_accelerator()) if callable(supports_global_accelerator) else True
        )

        # Get cluster configuration for this region
        cluster_config = self.config.get_cluster_config(region)
        self.cluster_config = cluster_config

        # Create VPC for the EKS cluster.
        #
        # ``max_azs=99`` is the CDK idiom for "span every Availability Zone the
        # region offers" — CDK caps the value at the number of AZs actually
        # returned for this account+region, so each AZ gets one public and one
        # private subnet. This only enumerates the *real* AZ list when the stack
        # is environment-specific (account + region both resolved); app.py sets
        # the account from CDK_DEFAULT_ACCOUNT for exactly this reason. In an
        # environment-agnostic synth (no account, e.g. some CI paths) CDK falls
        # back to a fixed placeholder AZ list rather than the full set.
        self.vpc = ec2.Vpc(
            self,
            "GCOVpc",
            # vpc_name intentionally omitted - let CDK generate unique name
            max_azs=99,  # use every AZ in the region (each AZ gets 1 public + 1 private subnet)
            nat_gateways=2,  # For high availability
            subnet_configuration=[
                ec2.SubnetConfiguration(
                    name="PublicSubnet", subnet_type=ec2.SubnetType.PUBLIC, cidr_mask=24
                ),
                ec2.SubnetConfiguration(
                    name="PrivateSubnet",
                    subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS,
                    cidr_mask=24,
                ),
            ],
        )

        # Enable VPC Flow Logs for network traffic analysis and security monitoring
        self._create_vpc_flow_logs()

        # Keep AWS API traffic inside the VPC where the operator asked for it
        self._create_vpc_endpoints()

        # Create SQS queue for job ingestion
        self._create_sqs_queue()

        # Build the platform service images as CDK Docker image assets
        self._create_container_images()

        # Pre-create the execution role shared by every ``cr.AwsCustomResource``
        # in this stack. See ``_create_aws_custom_resource_role`` for the full
        # rationale — in short, CDK's default behavior of auto-generating a
        # Lambda role per ``AwsCustomResource`` (and then merging all the
        # ``policy=`` statements onto it during deploy) triggers an IAM
        # propagation race on cold creates. We sidestep the race by creating
        # a single long-lived role up front and attaching policies to it as
        # each consumer is built; every ``AwsCustomResource`` then passes
        # ``role=self.aws_custom_resource_role`` instead of ``policy=``, so
        # the singleton Lambda runs against a role whose inline policy has
        # already replicated globally.
        self._create_aws_custom_resource_role()

        # Resolve this region's fixed ACM certificate ARN from the global
        # backend-TLS registry before rendering the HTTPS-only Gateway.
        self.backend_tls_certificate_arn = self._resolve_backend_tls_certificate_arn()

        # Create EKS cluster
        self._create_eks_cluster(cluster_config)

        # Optional Volcano image mirror (cdk.json ``volcano_image_mirror``).
        # When enabled this resolves ``self.volcano_mirror_registry`` — the
        # gco/* ECR namespace that Volcano's ``basic.image_registry`` is
        # redirected to, so its docker.io-only images are pulled from the
        # project's own ECR (populated out-of-band by
        # ``gco images mirror``) instead of rate-limited Docker
        # Hub. Creates no CloudFormation resources; must run before
        # ``_apply_kubernetes_manifests`` builds the ``HelmInstallCharts`` custom
        # resource, which reads the override via ``_helm_chart_value_overrides()``.
        self._configure_volcano_image_mirror()

        # Resolve the always-on Cluster_Shared_Bucket identity from SSM
        # (owned by GCOGlobalStack) and attach RW + KMS grants to the
        # job-pod role. Runs unconditionally — the ConfigMap and IAM
        # statements are always present on every regional cluster. Must
        # run after
        # _create_pod_identity_associations (which created service_account_role)
        # and before _apply_kubernetes_manifests (which consumes the
        # replacements in the KubectlApplyManifests CustomResource).
        self.cluster_shared_identity = self._resolve_cluster_shared_bucket_from_ssm()
        self._grant_cluster_shared_bucket_to_job_role(self.cluster_shared_identity)
        self._grant_model_bucket_read_to_job_role()

        # MLflow artifact storage: a dedicated OIDC-only IRSA role for the
        # tracking server's service account, scoped to the mlflow-artifacts/
        # prefix of the same shared bucket. Created here (not with the other
        # IRSA roles) because it needs the resolved bucket identity above;
        # must precede _apply_kubernetes_manifests, whose value overrides
        # inject the role ARN into the chart's service-account annotation.
        if self._mlflow_active():
            self._create_mlflow_artifact_role(self.cluster_shared_identity)

        # Create the always-on general-purpose regional bucket (KMS key +
        # access-logs bucket + primary bucket). Provisioned unconditionally —
        # there is no cdk.json toggle and no feature flag gating its existence —
        # in addition to the central buckets owned by GCOGlobalStack.
        self._create_regional_shared_bucket()

        # This Region's persistent bucket lives in its own control-plane stack,
        # which upgrades leave standing; grant the job-pod role access to it.
        self.persistent_bucket_identity = self._resolve_persistent_bucket_from_ssm()
        if self.persistent_bucket_identity is not None:
            self._grant_persistent_bucket_to_job_role(self.persistent_bucket_identity)

        # Create EFS for shared storage
        self._create_efs()

        # Create FSx for Lustre (if enabled) for high-performance storage
        self._create_fsx_lustre()

        # AWS PCS (if enabled): the managed Slurm cluster GCO fronts, or the
        # facts and grants for one the operator already runs. After EFS and
        # FSx because managed compute nodes mount them; before the manifests
        # because the API pod's Deployment carries the cluster id.
        self._create_pcs()

        # Create Valkey Serverless cache (if enabled) for K/V caching
        self._create_valkey_cache()

        # Create Aurora Serverless v2 + pgvector (if enabled) for vector DB
        self._create_aurora_pgvector()

        # Discover and publish the Gateway ALB in every partition. Global
        # Accelerator registration is an optional extension of this same exact
        # ownership path where the service is available.
        self._create_ga_registration_lambda()

        # Provider framework Lambdas can emit their final delete-event log after
        # CloudFormation has otherwise finished the custom resource. Strict live
        # validation retains this explicit group through stack deletion so the
        # harness can remove the same checkpointed generation after every target
        # stack is absent. Ordinary deployments keep DESTROY semantics and do not
        # accumulate retained groups.
        self.helm_installer_provider_log_group = logs.LogGroup(
            self,
            "HelmInstallerProviderLogGroup",
            retention=logs.RetentionDays.ONE_WEEK,
            removal_policy=self.provider_log_group_removal_policy,
        )

        # Create Helm installer Lambda for KEDA and other Helm-based installations
        self._create_helm_installer_lambda()

        # Apply Kubernetes manifests (after EFS so IDs are available)
        self._apply_kubernetes_manifests()

        # SageMaker HyperPod (if enabled): the instance groups join the EKS
        # cluster as nodes. Created after the manifests so the cluster can
        # depend on the convergence trigger (the aws-hyperpod namespace, the
        # health-monitoring agent and the RBAC HyperPod expects are base
        # manifests of that convergence) and before the outputs.
        self._create_hyperpod()

        # Switch on CloudWatch Transaction Search in this Region: the X-Ray
        # OTLP endpoint the traced API services export to requires it
        # (tracing.enabled + tracing.enable_transaction_search).
        self._create_transaction_search_resource()

        # CloudWatch alarms must live in the Region of their metrics, so this
        # Region's queue, cluster and manifest-processor alarms (and their SNS
        # topic) are created here rather than in the monitoring stack.
        from gco.stacks.regional_alarms import RegionalAlarms

        self.regional_alarms = RegionalAlarms(
            self,
            "RegionalAlarms",
            region=self.deployment_region,
            cluster_name=self.cluster.cluster_name,
            job_queue=self.job_queue,
            job_dlq=self.job_dlq,
        )

        # Create CloudFormation drift detection (daily schedule + SNS alerts).
        # It grants reads for every resource type the stack holds when it
        # runs, so only the MCP role and the outputs may come after it.
        self._create_drift_detection()

        # Create dedicated IAM role for MCP server
        self._create_mcp_role()

        # Export cluster information
        self._create_outputs()

        # Apply cdk-nag suppressions for this stack
        self._apply_nag_suppressions()

    def _apply_nag_suppressions(self) -> None:
        """Apply cdk-nag suppressions for this stack."""
        from gco.stacks.nag_suppressions import apply_all_suppressions

        apply_all_suppressions(
            self,
            stack_type="regional",
            regions=self.config.get_regions(),
            global_region=self.config.get_global_region(),
            project_name=self.config.get_project_name(),
        )

    def _create_sqs_queue(self) -> None:
        """Create SQS queue for job ingestion.

        Creates an SQS queue that serves as the default job ingestion point
        for this region. Jobs submitted to this queue are processed by the
        manifest processor and KEDA scales based on queue depth.

        Also creates a dead-letter queue for failed messages.
        Both queues use server-side encryption with AWS managed keys.
        """
        project_name = self.config.get_project_name()

        # Create dead-letter queue for failed messages
        self.job_dlq = sqs.Queue(
            self,
            "JobDeadLetterQueue",
            queue_name=f"{project_name}-jobs-dlq-{self.deployment_region}",
            retention_period=Duration.days(14),
            removal_policy=RemovalPolicy.DESTROY,
            enforce_ssl=True,  # Require SSL for all requests
            encryption=sqs.QueueEncryption.SQS_MANAGED,  # Server-side encryption
        )

        # Create main job queue
        self.job_queue = sqs.Queue(
            self,
            "JobQueue",
            queue_name=f"{project_name}-jobs-{self.deployment_region}",
            visibility_timeout=Duration.minutes(5),  # Match Lambda timeout
            retention_period=Duration.days(7),
            dead_letter_queue=sqs.DeadLetterQueue(
                max_receive_count=3,  # Move to DLQ after 3 failed attempts
                queue=self.job_dlq,
            ),
            removal_policy=RemovalPolicy.DESTROY,
            enforce_ssl=True,  # Require SSL for all requests
            encryption=sqs.QueueEncryption.SQS_MANAGED,  # Server-side encryption
        )

        # Output queue information
        CfnOutput(
            self,
            "JobQueueUrl",
            value=self.job_queue.queue_url,
            description=f"SQS Job Queue URL for {self.deployment_region}",
            export_name=f"{project_name}-job-queue-url-{self.deployment_region}",
        )

        CfnOutput(
            self,
            "JobQueueArn",
            value=self.job_queue.queue_arn,
            description=f"SQS Job Queue ARN for {self.deployment_region}",
            export_name=f"{project_name}-job-queue-arn-{self.deployment_region}",
        )

        CfnOutput(
            self,
            "JobDlqUrl",
            value=self.job_dlq.queue_url,
            description=f"SQS Dead Letter Queue URL for {self.deployment_region}",
            export_name=f"{project_name}-job-dlq-url-{self.deployment_region}",
        )

    def _resolve_unsupported_az_names(self) -> list[str]:
        """Resolve this region's EKS-unsupported AZ *IDs* to this account's AZ *names*.

        EKS rejects cluster subnets in a small set of Availability Zones,
        published by AZ ID (``EKS_UNSUPPORTED_AZ_IDS``). AZ *names* are
        randomized per account, so the disallowed ``use1-az3`` may be
        ``us-east-1e`` in one account and a different name in another — we must
        map ID -> name for the deploy account.

        Returns an empty list when the region has no restriction (the common
        case) or when the deploy account is not resolved. A credentialed,
        environment-specific synth fails closed if EC2 cannot resolve every
        restricted AZ ID; selecting all private subnets in that case could hand
        EKS a known-unsupported control-plane subnet.
        """
        unsupported_ids = EKS_UNSUPPORTED_AZ_IDS.get(self.deployment_region, ())
        if not unsupported_ids:
            return []
        # Only reach EC2 during a credentialed, environment-specific synth or
        # deploy. The CDK CLI exports CDK_DEFAULT_ACCOUNT from the active
        # identity; unit tests and agnostic synth don't, so we never call AWS
        # (nor block synthesis on missing credentials) there.
        if not os.environ.get("CDK_DEFAULT_ACCOUNT"):
            return []
        try:
            import boto3
            from botocore.config import Config

            ec2_client = boto3.client(
                "ec2",
                region_name=self.deployment_region,
                config=Config(connect_timeout=5, read_timeout=5, retries={"max_attempts": 2}),
            )
            response = ec2_client.describe_availability_zones(
                Filters=[{"Name": "zone-id", "Values": list(unsupported_ids)}]
            )
        except Exception as exc:
            raise RuntimeError(
                f"Unable to resolve EKS-unsupported Availability Zones in "
                f"{self.deployment_region}: {exc}"
            ) from exc

        zones = response.get("AvailabilityZones")
        if not isinstance(zones, list):
            raise RuntimeError(
                f"EC2 returned malformed Availability Zone data for {self.deployment_region}"
            )
        names_by_id = {
            zone_id: zone_name
            for zone in zones
            if isinstance(zone, dict)
            and isinstance((zone_id := zone.get("ZoneId")), str)
            and isinstance((zone_name := zone.get("ZoneName")), str)
            and zone_id in unsupported_ids
            and zone_name
        }
        missing_ids = [zone_id for zone_id in unsupported_ids if zone_id not in names_by_id]
        if missing_ids:
            raise RuntimeError(
                f"EC2 did not resolve EKS-unsupported Availability Zone IDs in "
                f"{self.deployment_region}: {', '.join(missing_ids)}"
            )
        return [names_by_id[zone_id] for zone_id in unsupported_ids]

    def _eks_control_plane_subnets(self) -> ec2.SubnetSelection:
        """Private-subnet selection for the EKS control plane, excluding any AZ
        EKS does not support for cluster subnets.

        Records the outcome on ``self`` (``eks_unsupported_az_names`` and
        ``eks_control_plane_subnets``) so tests and operators can introspect
        exactly which subnets the cluster was given.
        """
        unsupported = set(self._resolve_unsupported_az_names())
        usable = [
            subnet
            for subnet in self.vpc.private_subnets
            if subnet.availability_zone not in unsupported
        ]
        self.eks_unsupported_az_names = sorted(unsupported)
        self.eks_control_plane_subnets = usable
        if not unsupported:
            # No restricted AZ in this region: keep the subnet-type selection so
            # the synthesized template is identical to before for the common case.
            return ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS)
        return ec2.SubnetSelection(subnets=usable)

    def _create_eks_cluster(self, cluster_config: Any) -> None:
        """Create the EKS cluster with auto mode and GPU node groups"""

        # Create cluster admin role
        # role_name intentionally omitted - let CDK generate unique name
        cluster_admin_role = iam.Role(
            self,
            "ClusterAdminRole",
            assumed_by=iam.ServicePrincipal("eks.amazonaws.com"),
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name("AmazonEKSClusterPolicy")
            ],
        )

        # No separate node role is created here: EKS Auto Mode nodes use the
        # node role the Cluster construct provisions for ``compute``. A former
        # standalone, unreferenced "NodeGroupRole" was removed because it
        # granted worker-node policies to nothing and, once something outside
        # the stack placed it in an instance profile, blocked stack deletion.

        # Create EKS Auto Mode cluster with built-in system and general-purpose nodepools
        # Auto Mode automatically manages compute resources and comes with essential addons
        # Get endpoint access configuration
        eks_config = self.config.get_eks_cluster_config()
        endpoint_access_mode = eks_config.get("endpoint_access", "PRIVATE")

        # Map config string to EKS EndpointAccess enum. When the public
        # endpoint is enabled, eks_cluster.public_access_cidrs restricts who
        # can reach it; enabling it with no allowlist is a deliberate,
        # loudly-announced 0.0.0.0/0 exposure rather than a silent default.
        public_access_cidrs = [str(cidr) for cidr in (eks_config.get("public_access_cidrs") or [])]
        if endpoint_access_mode == "PRIVATE":
            endpoint_access = eks.EndpointAccess.PRIVATE
        elif public_access_cidrs:
            endpoint_access = eks.EndpointAccess.PUBLIC_AND_PRIVATE.only_from(*public_access_cidrs)
        else:
            Annotations.of(self).add_warning(
                "eks_cluster.endpoint_access is PUBLIC_AND_PRIVATE with no "
                "public_access_cidrs allowlist: the EKS API server accepts "
                "connections from 0.0.0.0/0 (authentication still applies). "
                "Set eks_cluster.public_access_cidrs to your egress CIDRs "
                "(gco stacks eks endpoint set PUBLIC_AND_PRIVATE --cidr <cidr>) "
                "or use PRIVATE with `gco cluster tunnel`."
            )
            endpoint_access = eks.EndpointAccess.PUBLIC_AND_PRIVATE

        # Create KMS key for EKS secrets encryption
        self.eks_encryption_key = kms.Key(
            self,
            "EksSecretsEncryptionKey",
            description="KMS key for EKS Kubernetes secrets encryption",
            enable_key_rotation=True,
            removal_policy=RemovalPolicy.RETAIN,
        )

        # The cluster minor comes from cdk.json (``context.kubernetes_version``).
        # aws-cdk-lib's KubernetesVersion enum trails EKS by a release or two;
        # ``KubernetesVersion.of()`` is the library's supported path for a minor
        # it does not name yet and renders the same AWS::EKS::Cluster Version.
        k8s_version_str = cluster_config.kubernetes_version
        try:
            k8s_version = getattr(eks.KubernetesVersion, f"V{k8s_version_str.replace('.', '_')}")
        except AttributeError:
            k8s_version = eks.KubernetesVersion.of(k8s_version_str)

        self.cluster = eks.Cluster(
            self,
            "GCOEksCluster",
            cluster_name=cluster_config.cluster_name,
            version=k8s_version,
            vpc=self.vpc,
            compute=eks.ComputeConfig(
                # Enable both built-in node pools - Auto Mode manages these automatically
                node_pools=["system", "general-purpose"]
            ),
            # SECURITY: Endpoint access controlled via cdk.json eks_cluster.endpoint_access
            # PRIVATE (default): EKS API accessible only from within VPC - most secure
            #   Job submission works via API Gateway → Lambda (in VPC) or SQS
            #   For kubectl access, use a bastion host, VPN, or AWS SSM Session Manager
            # PUBLIC_AND_PRIVATE: EKS API accessible from internet and VPC
            #   Allows direct kubectl access but less secure
            endpoint_access=endpoint_access,
            role=cluster_admin_role,
            # The VPC spans every AZ, but EKS refuses control-plane subnets in a
            # few AZs (by stable AZ ID; see EKS_UNSUPPORTED_AZ_IDS). Select the
            # private subnets in supported AZs only — worker/other subnets in the
            # excluded AZs still exist in the VPC.
            vpc_subnets=[self._eks_control_plane_subnets()],
            # Enable all control plane logging for security and compliance
            cluster_logging=[
                eks.ClusterLoggingTypes.API,
                eks.ClusterLoggingTypes.AUDIT,
                eks.ClusterLoggingTypes.AUTHENTICATOR,
                eks.ClusterLoggingTypes.CONTROLLER_MANAGER,
                eks.ClusterLoggingTypes.SCHEDULER,
            ],
            # SECURITY: Enable envelope encryption for Kubernetes secrets using KMS
            secrets_encryption_key=self.eks_encryption_key,
        )

        # Every ingress rule GCO adds to the EKS cluster security group names a
        # source security group (the kubectl-applier, Helm installer and GA
        # registration Lambdas', HyperPod's), never a CIDR, so cdk-nag's
        # SG-ingress rules evaluate them and need no acknowledgment here.

        # Auto Mode comes with essential addons pre-configured:
        # - AWS Load Balancer Controller (for ALB/NLB integration)
        # - CoreDNS, kube-proxy, VPC CNI (standard Kubernetes components)

        # OIDC provider for IRSA — the primary credential injection mechanism.
        # IRSA uses projected service-account tokens exchanged via the OIDC provider
        # for temporary AWS credentials.  This works reliably on EKS Auto Mode.
        self.oidc_provider = eks.OidcProviderNative(
            self,
            "OidcProvider",
            url=self.cluster.cluster_open_id_connect_issuer_url,
        )

        # Pod Identity Agent add-on — registers the admission webhook that injects
        # Pod Identity credentials.  On Auto Mode the DaemonSet schedules 0 pods
        # (the agent is built into the node), but the add-on registration is still
        # needed for the control-plane webhook.  Kept as a secondary credential path.
        self._create_pod_identity_agent_addon()

        # Add Metrics Server add-on for HPA and resource monitoring
        self._create_metrics_server_addon()

        # Add EFS CSI Driver add-on for shared storage
        self._create_efs_csi_driver_addon()

        # Add CloudWatch Observability add-on for Container Insights metrics
        self._create_cloudwatch_observability_addon()

        # NOTE: GPU compute is configured via Karpenter NodePools (not managed node groups)
        # NodePool manifests are located in lambda/kubectl-applier-simple/manifests/:
        # - 40-nodepool-gpu-x86.yaml: active x86_64 general GPU instances (g4dn, g5, g6/g6e/g6f/gr6/gr6f, g7/g7e; deprecated p3/p3dn excluded)
        # - 41-nodepool-gpu-arm.yaml: ARM64 GPU instances (g5g)
        # - 42-nodepool-inference.yaml: inference-optimized GPU instances
        # - 43-nodepool-efa.yaml: EFA-enabled instances (p4d, p4de, p5/p5e/p5en, p6-b200/p6-b300/p6e-gb200)
        # - 44-nodepool-neuron.yaml: Trainium/Inferentia instances
        # - 47-nodepool-gpu-keep-warm.yaml: the 40 families for --keep-warm Jobs, whose
        #   empty nodes stay for cdk.json gpu_keep_warm.window
        # These will be applied by the kubectl Lambda custom resource (created below)

        # Developer access entries (eks_cluster.developer_access). The cluster
        # authenticates through EKS access entries only, and until now no human
        # principal could be granted one at deploy time — every access entry
        # belonged to a platform Lambda. Absent or empty config synthesizes
        # exactly today's entries.
        self._create_developer_access_entries(eks_config)

        # EKS Capabilities (eks_capabilities): AWS-managed ACK and kro attached
        # as AWS::EKS::Capability resources. Every type is off by default; the
        # shipped cdk.json synthesizes exactly today's template.
        self._create_eks_capabilities()

        # Create IRSA role for service account to access secrets
        self._create_service_account_role()

        # Create kubectl Lambda for applying Kubernetes manifests
        self._create_kubectl_lambda()

    def _create_developer_access_entries(self, eks_config: dict[str, Any]) -> None:
        """Synthesize one EKS access entry per configured developer principal.

        Each ``eks_cluster.developer_access`` element is
        ``{principal_arn, scope, namespaces}``. The default is deliberately
        the narrow grant — AmazonEKSEditPolicy scoped to the ``gco-jobs``
        namespace, enough to submit and inspect jobs — not cluster-admin.
        ``scope: cluster`` opts into AmazonEKSClusterAdminPolicy explicitly.
        Config errors fail synthesis: a typo'd access grant must never
        silently synthesize as nothing.
        """
        entries = eks_config.get("developer_access") or []
        if not isinstance(entries, list):
            raise ValueError("eks_cluster.developer_access must be a list of entries")
        for index, entry in enumerate(entries):
            if not isinstance(entry, dict):
                raise ValueError(
                    f"eks_cluster.developer_access[{index}] must be an object with "
                    "principal_arn, and optionally scope and namespaces"
                )
            principal_arn = entry.get("principal_arn")
            if not isinstance(principal_arn, str) or not principal_arn.startswith("arn:"):
                raise ValueError(
                    f"eks_cluster.developer_access[{index}].principal_arn must be an "
                    f"IAM principal ARN, got {principal_arn!r}"
                )
            scope = str(entry.get("scope", "namespace")).strip().lower()
            if scope == "cluster":
                access_policy = eks.AccessPolicy.from_access_policy_name(
                    "AmazonEKSClusterAdminPolicy",
                    access_scope_type=eks.AccessScopeType.CLUSTER,
                )
            elif scope == "namespace":
                namespaces = entry.get("namespaces") or ["gco-jobs"]
                if not isinstance(namespaces, list) or not all(
                    isinstance(namespace, str) and namespace for namespace in namespaces
                ):
                    raise ValueError(
                        f"eks_cluster.developer_access[{index}].namespaces must be a "
                        "list of namespace names"
                    )
                access_policy = eks.AccessPolicy.from_access_policy_name(
                    "AmazonEKSEditPolicy",
                    access_scope_type=eks.AccessScopeType.NAMESPACE,
                    namespaces=namespaces,
                )
            else:
                raise ValueError(
                    f"eks_cluster.developer_access[{index}].scope must be 'namespace' "
                    f"or 'cluster', got {entry.get('scope')!r}"
                )
            eks.AccessEntry(
                self,
                f"DeveloperAccessEntry{index}",
                cluster=self.cluster,  # type: ignore[arg-type]
                principal=principal_arn,
                access_policies=[access_policy],
            )

    # ── EKS Capabilities (AWS-managed ACK / kro) ─────────────────────────
    #: cdk.json type name -> construct-id / CfnOutput suffix.
    _EKS_CAPABILITY_CONSTRUCT_SUFFIXES: ClassVar[dict[str, str]] = {
        "ack": "Ack",
        "kro": "Kro",
    }

    def _create_eks_capabilities(self) -> None:
        """Attach the enabled EKS Capabilities to this region's cluster.

        For every type enabled for this region (``eks_capabilities.<type>``
        with ``enabled: true`` and either an empty ``regions`` list or one
        naming this region) synthesize:

        * one capability IAM role trusted by ``capabilities.eks.amazonaws.com``
          (``sts:AssumeRole`` + ``sts:TagSession``, the documented trust
          policy). The role carries only what the operator configured: ACK
          may assume exactly the ``assume_role_arns`` (ACK IAM Role Selectors)
          and holds exactly the ``iam_policy_arns`` managed policies; kro gets
          no AWS permissions at all (it only needs Kubernetes RBAC, which
          ``07-kro-tenant-access.yaml`` grants in the tenant namespaces);
        * one ``AWS::EKS::Capability`` named ``<project>-<type>`` (a
          deterministic name the CLI and the live checks describe directly),
          with ``RETAIN`` delete propagation (the only supported value) so
          workloads the tools created survive a capability removal;
        * ``CfnOutput``s for the capability and role ARNs.
        """
        self.eks_capabilities: dict[str, eks_l1.CfnCapability] = {}
        self.eks_capability_roles: dict[str, iam.Role] = {}
        self.eks_capabilities_config = self._eks_capabilities_config()
        enabled_types = enabled_capability_types(
            self.eks_capabilities_config, self.deployment_region
        )
        if not enabled_types:
            return

        project_name = self.config.get_project_name()
        for type_name in enabled_types:
            block = self.eks_capabilities_config[type_name]
            suffix = self._EKS_CAPABILITY_CONSTRUCT_SUFFIXES[type_name]
            role = self._create_eks_capability_role(type_name, block)
            capability = eks_l1.CfnCapability(
                self,
                f"EksCapability{suffix}",
                capability_name=f"{project_name}-{type_name}",
                cluster_name=self.cluster.cluster_name,
                type=CAPABILITY_TYPE_API_NAMES[type_name],
                role_arn=role.role_arn,
                # RETAIN is the only value the API accepts today; spelled out so
                # a future PURGE option is an explicit decision, not a default.
                delete_propagation_policy="RETAIN",
                configuration=self._eks_capability_configuration(type_name, block),
            )
            # The cluster_name token already orders creation after the cluster;
            # the explicit edge keeps deletion ordered too (capability before
            # cluster) when CloudFormation reverses the graph.
            capability.node.add_dependency(self.cluster)
            capability.node.add_dependency(role)
            self.eks_capabilities[type_name] = capability
            self.eks_capability_roles[type_name] = role

            CfnOutput(
                self,
                f"EksCapability{suffix}Arn",
                value=capability.attr_arn,
                description=f"ARN of the AWS-managed {type_name} EKS Capability",
            )
            CfnOutput(
                self,
                f"EksCapability{suffix}RoleArn",
                value=role.role_arn,
                description=f"IAM role the {type_name} EKS Capability runs as",
            )

    def _create_eks_capability_role(self, type_name: str, block: Mapping[str, Any]) -> iam.Role:
        """The IAM role one capability assumes, carrying only configured grants."""
        suffix = self._EKS_CAPABILITY_CONSTRUCT_SUFFIXES[type_name]
        statements: list[iam.PolicyStatement] = []
        wildcard_arns: list[str] = []
        managed_policies: list[iam.IManagedPolicy] = []
        aws_managed_policy_names: list[str] = []
        if type_name == "ack":
            target_role_arns = [str(arn) for arn in block.get("assume_role_arns") or []]
            if target_role_arns:
                statements.append(
                    iam.PolicyStatement(
                        sid="AssumeAckControllerRoles",
                        effect=iam.Effect.ALLOW,
                        actions=["sts:AssumeRole"],
                        resources=target_role_arns,
                    )
                )
                wildcard_arns.extend(arn for arn in target_role_arns if "*" in arn)
            # The documented "simple permission setup": service permissions on
            # the capability role itself. Only the managed policies the
            # operator names are attached. AWS managed policies are rebuilt
            # from their name so the ARN follows this stack's partition.
            for index, raw_arn in enumerate(block.get("iam_policy_arns") or []):
                arn = str(raw_arn)
                if ":iam::aws:policy/" in arn:
                    name = arn.split(":policy/", 1)[1]
                    aws_managed_policy_names.append(name)
                    managed_policies.append(iam.ManagedPolicy.from_aws_managed_policy_name(name))
                else:
                    managed_policies.append(
                        iam.ManagedPolicy.from_managed_policy_arn(
                            self, f"EksCapability{suffix}Policy{index}", arn
                        )
                    )

        # role_name intentionally omitted - let CDK generate a unique name.
        # inline_policies keeps the grants inside the AWS::IAM::Role resource
        # itself, so the capability never observes a role whose policy has
        # not been attached yet; managed_policies attach the same way.
        role = iam.Role(
            self,
            f"EksCapability{suffix}Role",
            assumed_by=iam.ServicePrincipal("capabilities.eks.amazonaws.com").with_session_tags(),
            description=f"Capability role for the AWS-managed {type_name} EKS Capability",
            inline_policies=(
                {f"EksCapability{suffix}Grants": iam.PolicyDocument(statements=statements)}
                if statements
                else None
            ),
            managed_policies=managed_policies or None,
        )
        if wildcard_arns:
            # An operator may deliberately configure an ARN pattern (one role
            # per account under a naming scheme). Acknowledge exactly those
            # patterns so cdk-nag still flags any other wildcard on this role.
            from gco.stacks.nag_suppressions import acknowledge_nag_findings

            acknowledge_nag_findings(
                role,
                [
                    {
                        "id": "AwsSolutions-IAM5",
                        "reason": (
                            f"eks_capabilities.{type_name} names these resource ARN "
                            "patterns explicitly in cdk.json; the capability role is "
                            "granted nothing else."
                        ),
                        "appliesTo": [f"Resource::{arn}" for arn in sorted(set(wildcard_arns))],
                    }
                ],
            )
        if aws_managed_policy_names:
            from gco.stacks.nag_suppressions import suppress_managed_policy_opt_in

            for name in sorted(set(aws_managed_policy_names)):
                # ACK manages AWS resources on the operator's behalf; which AWS
                # managed policies it holds is the operator's explicit choice,
                # acknowledged policy by policy so any other managed policy on
                # this role still surfaces.
                suppress_managed_policy_opt_in(
                    role,
                    managed_policy_name=name,
                    reason=(
                        f"eks_capabilities.{type_name}.iam_policy_arns names this AWS managed "
                        "policy explicitly in cdk.json (off by default: the capability role "
                        "holds no service permissions unless the operator lists them)."
                    ),
                )
        return role

    def _eks_capability_configuration(
        self, type_name: str, block: Mapping[str, Any]
    ) -> eks_l1.CfnCapability.CapabilityConfigurationProperty | None:
        """Type-specific ``Configuration``; kro takes none."""
        if type_name == "ack":
            disabled_services = [str(service) for service in block.get("disabled_services") or []]
            return eks_l1.CfnCapability.CapabilityConfigurationProperty(
                ack=eks_l1.CfnCapability.AckProperty(
                    disabled_services=disabled_services or None,
                    enable_cross_namespace=bool(block.get("enable_cross_namespace", False)),
                )
            )
        return None

    def _create_transaction_search_resource(self) -> None:
        """Enable CloudWatch Transaction Search in this Region, never disable it.

        The traced API services export OpenTelemetry spans to the X-Ray OTLP
        endpoint, which accepts spans only once Transaction Search is on. The
        setting is account-level (configured per Region) and shared with any
        other traced workload, so the custom resource
        (``lambda/transaction-search``) is one-directional: Create/Update
        switch the trace segment destination to CloudWatch Logs only when it
        is not already there, and Delete is a no-op that leaves the setting
        and its resource policy in place. Skipped unless both
        ``tracing.enabled`` and ``tracing.enable_transaction_search`` hold.

        Mirrors the GA deregistration provider: a plain zip Lambda outside
        the VPC (it only calls public AWS APIs and must not create ENIs), a
        ``cr.Provider`` whose explicit log group honours the live-validation
        retention context, and scoped cdk-nag acknowledgments. The role
        carries the AWS-documented Transaction Search prerequisites minus the
        indexing-rule APIs GCO never calls.
        """
        if not self._transaction_search_active():
            return

        region = self.deployment_region
        partition = self.partition
        account = self.account
        span_log_group_arns = [
            f"arn:{partition}:logs:{region}:{account}:log-group:aws/spans:*",
            f"arn:{partition}:logs:{region}:{account}:log-group:/aws/application-signals/data:*",
        ]
        application_signals_role_arn = (
            f"arn:{partition}:iam::{account}:role/aws-service-role/"
            "application-signals.cloudwatch.amazonaws.com/"
            "AWSServiceRoleForCloudWatchApplicationSignals"
        )
        application_signals_channel_arn = (
            f"arn:{partition}:cloudtrail:{region}:{account}:"
            "channel/aws-service-channel/application-signals/*"
        )

        transaction_search_lambda = lambda_.Function(
            self,
            "TransactionSearchFunction",
            runtime=getattr(lambda_.Runtime, LAMBDA_PYTHON_RUNTIME),
            handler="handler.lambda_handler",
            code=lambda_source_code("lambda/transaction-search"),
            timeout=Duration.minutes(5),  # three API calls plus throttling retries
            memory_size=256,
            tracing=lambda_.Tracing.ACTIVE,
        )
        # Read and switch the trace segment destination, and write the
        # X-Ray -> CloudWatch Logs resource policy. None of these APIs (nor
        # Application Signals discovery) support resource-level scoping.
        transaction_search_lambda.add_to_role_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=[
                    "xray:GetTraceSegmentDestination",
                    "xray:UpdateTraceSegmentDestination",
                    "logs:PutResourcePolicy",
                    "logs:DescribeResourcePolicies",
                    "application-signals:StartDiscovery",
                ],
                resources=["*"],
            )
        )
        # The two Transaction Search log groups in this Region only.
        transaction_search_lambda.add_to_role_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=[
                    "logs:CreateLogGroup",
                    "logs:CreateLogStream",
                    "logs:PutRetentionPolicy",
                ],
                resources=span_log_group_arns,
            )
        )
        # Application Signals' service-linked role and CloudTrail channel.
        transaction_search_lambda.add_to_role_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["iam:CreateServiceLinkedRole"],
                resources=[application_signals_role_arn],
                conditions={
                    "StringEquals": {
                        "iam:AWSServiceName": "application-signals.cloudwatch.amazonaws.com"
                    }
                },
            )
        )
        transaction_search_lambda.add_to_role_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["iam:GetRole"],
                resources=[application_signals_role_arn],
            )
        )
        transaction_search_lambda.add_to_role_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["cloudtrail:CreateServiceLinkedChannel"],
                resources=[application_signals_channel_arn],
            )
        )

        # Strict live validation retains the provider's log group through its
        # final delete invocation, exactly like the GA deregistration guard.
        transaction_search_log_group = logs.LogGroup(
            self,
            "TransactionSearchProviderLogGroup",
            retention=logs.RetentionDays.ONE_WEEK,
            removal_policy=self.provider_log_group_removal_policy,
        )
        transaction_search_provider = cr.Provider(
            self,
            "TransactionSearchProvider",
            on_event_handler=transaction_search_lambda,
            log_group=transaction_search_log_group,
        )
        # Properties change only with the deployment identity, so the
        # resource re-runs only when that changes: a failing Update during an
        # unrelated deploy could otherwise wedge the stack's rollback.
        transaction_search = CustomResource(
            self,
            "TransactionSearch",
            service_token=transaction_search_provider.service_token,
            properties={
                "Region": region,
                "AccountId": account,
                "Partition": partition,
                "ProjectName": self.config.get_project_name(),
            },
        )
        transaction_search.node.add_dependency(transaction_search_log_group)
        self.transaction_search_resource = transaction_search

        from gco.stacks.nag_suppressions import acknowledge_nag_findings

        acknowledge_nag_findings(
            transaction_search_lambda,
            [
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "The Transaction Search handler reads and switches the X-Ray "
                        "trace segment destination, writes the X-Ray -> CloudWatch Logs "
                        "resource policy and starts Application Signals discovery; none "
                        "of these APIs, nor the X-Ray writes of Lambda active tracing, "
                        "support resource-level permissions."
                    ),
                    "appliesTo": ["Resource::*"],
                },
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "Log-group creation and retention are scoped to the two "
                        "Transaction Search log groups of this Region; the ':*' suffix "
                        "covers their log streams, and the CloudTrail grant is scoped to "
                        "Application Signals' service-linked channels in this Region."
                    ),
                    "appliesTo": [
                        *(f"Resource::{arn}" for arn in span_log_group_arns),
                        f"Resource::{application_signals_channel_arn}",
                    ],
                },
            ],
        )
        function_logical_id = self.get_logical_id(
            cast(lambda_.CfnFunction, transaction_search_lambda.node.default_child)
        )
        acknowledge_nag_findings(
            transaction_search_provider,
            [
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "The cr.Provider framework role invokes the Transaction Search "
                        "handler through the standard '<lambda-arn>:*' version "
                        "qualifier, which cannot be narrowed at synth time."
                    ),
                    "appliesTo": [f"Resource::<{function_logical_id}.Arn>:*"],
                },
            ],
        )

    def _create_drift_detection(self) -> None:
        """Create CloudFormation drift detection on a daily schedule.

        Creates:
        - SNS topic (KMS-encrypted) for drift alerts
        - Lambda function that initiates drift detection on this stack, polls
          until detection completes, and publishes to SNS if drift is found
        - EventBridge rule on a daily schedule (configurable via cdk.json
          ``drift_detection.schedule_hours``) that invokes the Lambda

        Operators can disable drift detection entirely by setting
        ``drift_detection.enabled`` to ``false`` in cdk.json. When disabled,
        no resources are created.
        """
        drift_config = self.node.try_get_context("drift_detection") or {}
        if not read_block_flag(drift_config, "drift_detection.enabled", default=True):
            return

        schedule_hours = int(drift_config.get("schedule_hours", 24))

        # KMS key for SNS topic encryption. SNS with AWS-managed keys doesn't
        # allow CloudFormation/Lambda to publish, so we use a customer-managed
        # key we can grant publish access on.
        drift_topic_key = kms.Key(
            self,
            "DriftDetectionTopicKey",
            description="KMS key for GCO drift detection SNS topic",
            enable_key_rotation=True,
            removal_policy=RemovalPolicy.DESTROY,
        )

        self.drift_detection_topic = sns.Topic(
            self,
            "DriftDetectionTopic",
            display_name="GCO CloudFormation Drift Alerts",
            master_key=drift_topic_key,
        )

        # IAM role for the drift detection Lambda
        drift_lambda_role = iam.Role(
            self,
            "DriftDetectionLambdaRole",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name(
                    "service-role/AWSLambdaBasicExecutionRole"
                ),
            ],
        )

        # The documented drift-detection permissions ("Considerations when
        # detecting drift"): the stack-level actions on this stack's own ARN,
        # and the two actions without resource-level permissions on "*".
        # CloudFormation also reads every resource with these credentials;
        # those reads are attached once the stack's resources exist, below.
        drift_lambda_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=[
                    "cloudformation:DetectStackDrift",
                    "cloudformation:DetectStackResourceDrift",
                    "cloudformation:DescribeStackResourceDrifts",
                    "cloudformation:DescribeStackResource",
                    "cloudformation:DescribeStackResources",
                ],
                resources=[self.stack_id],
            )
        )
        drift_lambda_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=[
                    "cloudformation:DescribeStackDriftDetectionStatus",
                    "cloudformation:BatchDescribeTypeConfigurations",
                ],
                resources=["*"],
            )
        )

        self.drift_detection_topic.grant_publish(drift_lambda_role)

        # Lambda function — one per stack; stack name is baked into env vars
        drift_lambda = lambda_.Function(
            self,
            "DriftDetectionFunction",
            runtime=getattr(lambda_.Runtime, LAMBDA_PYTHON_RUNTIME),
            handler="handler.lambda_handler",
            code=lambda_source_code("lambda/drift-detection"),
            timeout=Duration.minutes(14),  # Leave headroom under Lambda 15-min cap
            memory_size=256,
            role=drift_lambda_role,
            environment={
                "STACK_NAME": self.stack_name,
                "SNS_TOPIC_ARN": self.drift_detection_topic.topic_arn,
                "REGION": self.deployment_region,
            },
            tracing=lambda_.Tracing.ACTIVE,
        )

        # Dead-letter queue for EventBridge → Lambda target failures.
        # Captures events that fail to reach the Lambda (e.g. due to
        # throttling or permission issues) so operators can retry or
        # investigate. Required by Serverless-EventBusDLQ cdk-nag rule.
        drift_rule_dlq = sqs.Queue(
            self,
            "DriftDetectionRuleDlq",
            retention_period=Duration.days(14),
            enforce_ssl=True,
            encryption=sqs.QueueEncryption.SQS_MANAGED,
            removal_policy=RemovalPolicy.DESTROY,
        )

        # DLQs themselves are terminal — they don't need their own DLQ.
        # Suppress the circular AwsSolutions-SQS3 nag finding.
        from gco.stacks.nag_suppressions import acknowledge_nag_findings

        acknowledge_nag_findings(
            drift_rule_dlq,
            [
                {
                    "id": "AwsSolutions-SQS3",
                    "reason": (
                        "This queue IS the dead-letter queue for the "
                        "DriftDetectionSchedule EventBridge rule. A DLQ for a "
                        "DLQ is circular; if events fail to reach this queue "
                        "they are captured by EventBridge's own retry metrics "
                        "(CloudWatch FailedInvocations)."
                    ),
                },
            ],
        )

        # EventBridge rule — daily schedule by default
        events.Rule(
            self,
            "DriftDetectionSchedule",
            description=(f"Daily CloudFormation drift detection for {self.stack_name}"),
            schedule=events.Schedule.rate(Duration.hours(schedule_hours)),
            targets=[
                events_targets.LambdaFunction(
                    drift_lambda,
                    dead_letter_queue=drift_rule_dlq,
                    retry_attempts=2,
                )
            ],
        )

        # Outputs for operators to subscribe to the topic
        CfnOutput(
            self,
            "DriftDetectionTopicArn",
            value=self.drift_detection_topic.topic_arn,
            description=(
                f"SNS topic ARN for CloudFormation drift alerts in "
                f"{self.deployment_region}. Subscribe an endpoint (email, "
                f"Slack, PagerDuty) to receive drift notifications."
            ),
        )

        # cdk-nag suppressions for this component
        from gco.stacks.nag_suppressions import acknowledge_nag_findings

        acknowledge_nag_findings(
            drift_lambda_role,
            [
                {
                    "id": "AwsSolutions-IAM4",
                    "reason": (
                        "AWSLambdaBasicExecutionRole provides standard "
                        "CloudWatch Logs permissions required for Lambda "
                        "logging. This is the AWS-recommended managed policy."
                    ),
                },
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "cloudformation:DescribeStackDriftDetectionStatus and "
                        "BatchDescribeTypeConfigurations support no resource-level "
                        "permissions; every other CloudFormation action is on this "
                        "stack's own ARN. The X-Ray writes CDK adds for active "
                        "tracing need Resource:*. The ``kms:GenerateDataKey*`` "
                        "action wildcard is the AWS-recommended grant for publishing "
                        "to the KMS-encrypted drift-detection SNS topic."
                    ),
                    "appliesTo": [
                        "Resource::*",
                        "Action::kms:GenerateDataKey*",
                    ],
                },
            ],
        )
        self._grant_drift_detection_reads(drift_lambda_role)

    def _grant_drift_detection_reads(self, role: iam.IRole) -> None:
        """Attach the reads CloudFormation makes for every resource it checks.

        Runs after the stack's other resources exist (drift detection is
        built last but for the MCP role and outputs), walks them, and grants
        the read-handler permissions of each resource type present
        (``gco/stacks/drift_read_permissions.py``). Bucket, parameter and
        function reads name this stack's own resources; the remaining
        Describe/Get/List calls support no resource-level permissions (or
        cover every resource of their type, like ``ec2:Describe*``) and are
        read-only configuration reads.

        A separate policy rather than the role's default one: the drift
        Lambda depends on its role's default policy, and this policy names
        that Lambda's own ARN.
        """
        from gco.stacks.drift_read_permissions import drift_read_actions, scoped_statements
        from gco.stacks.nag_suppressions import acknowledge_nag_findings

        cfn_resources = [c for c in self.node.find_all() if isinstance(c, CfnResource)]

        def _arns(resource_type: str) -> list[str]:
            return [
                Token.as_string(c.get_att("Arn"))
                for c in cfn_resources
                if c.cfn_resource_type == resource_type
            ]

        def _parameter_arn(parameter: CfnResource) -> str:
            scope = parameter.node.scope
            if isinstance(scope, ssm.StringParameter):
                return str(scope.parameter_arn)
            # The one L1 parameter, the EKS construct's kubectl-ready barrier,
            # has no Name: CloudFormation generates one without a leading slash.
            return (
                f"arn:{self.partition}:ssm:{self.region}:{self.account}:parameter/{parameter.ref}"
            )

        parameter_arns = [
            _parameter_arn(c) for c in cfn_resources if c.cfn_resource_type == "AWS::SSM::Parameter"
        ]
        actions = drift_read_actions(c.cfn_resource_type for c in cfn_resources)
        statements = [
            iam.PolicyStatement(actions=statement_actions, resources=statement_resources)
            for statement_actions, statement_resources in scoped_statements(
                actions,
                function_arns=_arns("AWS::Lambda::Function"),
                bucket_arns=_arns("AWS::S3::Bucket"),
                parameter_arns=parameter_arns,
            )
        ]
        read_policy = iam.Policy(
            self, "DriftDetectionReadPolicy", roles=[role], statements=statements
        )
        acknowledge_nag_findings(
            read_policy,
            [
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "Read-only Describe/Get/List calls CloudFormation makes, with the "
                        "drift Lambda's credentials, to compare each resource type in "
                        "this stack with its template (the types' registry read "
                        "handlers). They support no resource-level permissions or are "
                        "account-wide by nature. Bucket, parameter and function reads "
                        "name this stack's own resources, and no secret value, KMS "
                        "decrypt or role pass is granted."
                    ),
                    "appliesTo": ["Resource::*"],
                },
            ],
        )

    def _create_mcp_role(self) -> None:
        """Create the IAM role the MCP server and the processes it starts run as.

        The MCP server exposes GCO CLI tools to LLM agents. With
        ``GCO_MCP_ROLE_ARN`` set to this role (the ``McpServerRoleArn``
        output), the server assumes it at startup and every ``gco`` and
        ``kubectl`` process it starts runs as the role rather than with the
        ambient credentials of whoever launched the server.

        The permissions cover the tools the server registers with no
        ``GCO_ENABLE_*`` flag, as ``gco/stacks/mcp_role_permissions.py``
        derives them: the read-only AWS calls behind those tools,
        ``execute-api:Invoke`` on the GCO APIs, and job submission to the
        regional job queues. No statement lets the role assume or pass a role,
        so CDK's bootstrap roles are out of its reach, and it cannot write a
        stack, an image, a model or a bucket object. An EKS access entry gives
        it read-only Kubernetes access to this Region's cluster.

        The trust policy names the account (``AccountRootPrincipal``), which
        leaves the decision to IAM: a principal in the account can assume the
        role only when its own identity policy allows ``sts:AssumeRole`` on the
        role's ARN, so grant that to the people and hosts that run the server.

        Operators can disable this component entirely by setting
        ``mcp_server.enabled`` to ``false`` in cdk.json.
        """
        if not read_block_flag(
            self.node.try_get_context("mcp_server"), "mcp_server.enabled", default=True
        ):
            return

        from gco.stacks.mcp_role_permissions import (
            MCP_EKS_ACCESS_POLICY,
            MCP_KUBERNETES_GROUP,
            McpRoleScope,
            mcp_server_role_statements,
            wildcard_resources,
        )
        from gco.stacks.nag_suppressions import acknowledge_nag_findings

        project_name = self.config.get_project_name()
        workload_regions = tuple(self.config.get_regions())
        statements = mcp_server_role_statements(
            McpRoleScope(
                partition=self.partition,
                account=self.account,
                project_name=project_name,
                global_region=self.config.get_global_region(),
                api_regions=tuple(
                    sorted({self.config.get_api_gateway_region(), *workload_regions})
                ),
                workload_regions=workload_regions,
                model_bucket_arn=self.model_bucket_arn,
            )
        )

        self.mcp_server_role = iam.Role(
            self,
            "McpServerRole",
            assumed_by=iam.AccountRootPrincipal(),
            description=(
                "Role the GCO MCP server and its gco and kubectl processes run as "
                "(GCO_MCP_ROLE_ARN): read-only AWS access for the default tools, "
                "execute-api:Invoke on the GCO APIs and job queue submission. "
                "No role assumption or stack, image or model writes."
            ),
            max_session_duration=Duration.hours(12),
        )
        for statement in statements:
            self.mcp_server_role.add_to_policy(statement)

        # Read-only Kubernetes access to this Region's cluster for the
        # kubectl-backed default tools: AmazonEKSViewPolicy (no Secrets, exec,
        # port-forward or writes) plus the group 02-rbac.yaml binds to reading
        # nodes and NodePools, which the view policy does not cover.
        eks_l1.CfnAccessEntry(
            self,
            "McpServerAccessEntry",
            cluster_name=self.cluster.cluster_name,
            principal_arn=self.mcp_server_role.role_arn,
            type="STANDARD",
            kubernetes_groups=[MCP_KUBERNETES_GROUP],
            access_policies=[
                eks_l1.CfnAccessEntry.AccessPolicyProperty(
                    policy_arn=(
                        f"arn:{self.partition}:eks::aws:cluster-access-policy/"
                        f"{MCP_EKS_ACCESS_POLICY}"
                    ),
                    access_scope=eks_l1.CfnAccessEntry.AccessScopeProperty(type="cluster"),
                )
            ],
        )

        # Export the role ARN so operators can set GCO_MCP_ROLE_ARN in their
        # MCP server environment.
        CfnOutput(
            self,
            "McpServerRoleArn",
            value=self.mcp_server_role.role_arn,
            description=(
                "IAM role ARN for the GCO MCP server. Set GCO_MCP_ROLE_ARN to "
                "this value when launching the MCP server so it assumes a "
                "least-privilege role instead of ambient credentials."
            ),
            export_name=f"{project_name}-mcp-server-role-arn-{self.deployment_region}",
        )

        acknowledge_nag_findings(
            self.mcp_server_role,
            [
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "Read-only calls without resource-level permissions (EC2 "
                        "capacity and zone describes, Pricing, Cost Explorer, "
                        "CloudWatch metrics, Logs Insights results, ECR repository "
                        "and registry listings, EFS/FSx describes, SageMaker and "
                        "Service Quotas listings) use Resource:*. The other "
                        "wildcards stay inside GCO: <project>-* stacks, clusters and "
                        "Container Insights log groups, /<project>/ parameters, the "
                        "<project>/ ECR repositories, the capacity-history table's "
                        "indexes, the GCO APIs' prod stage paths, and HyperPod, PCS, "
                        "training-plan, Cognito pool and Bedrock model ARNs, whose "
                        "names are generated ids. Nothing lets the role assume or "
                        "pass a role or write a stack, image, model or object."
                    ),
                    "appliesTo": wildcard_resources(statements),
                },
            ],
        )

    def _create_outputs(self) -> None:
        """Create CloudFormation outputs for cluster information"""
        project_name = self.config.get_project_name()

        # Export cluster information
        CfnOutput(
            self,
            "ClusterName",
            value=self.cluster.cluster_name,
            description=f"EKS cluster name for {self.deployment_region}",
            export_name=f"{project_name}-cluster-name-{self.deployment_region}",
        )

        CfnOutput(
            self,
            "AddonDeploymentToken",
            value=self.addon_deployment_token,
            description=(
                "Exact token for the asynchronous Kubernetes and Helm convergence execution"
            ),
        )

        CfnOutput(
            self,
            "ClusterArn",
            value=self.cluster.cluster_arn,
            description=f"EKS cluster ARN for {self.deployment_region}",
            export_name=f"{project_name}-cluster-arn-{self.deployment_region}",
        )

        CfnOutput(
            self,
            "ClusterEndpoint",
            value=self.cluster.cluster_endpoint,
            description=f"EKS cluster endpoint for {self.deployment_region}",
            export_name=f"{project_name}-cluster-endpoint-{self.deployment_region}",
        )

        CfnOutput(
            self,
            "ClusterSecurityGroupId",
            value=self.cluster.cluster_security_group_id,
            description=f"EKS cluster security group ID for {self.deployment_region}",
            export_name=f"{project_name}-cluster-sg-{self.deployment_region}",
        )

        CfnOutput(
            self,
            "VpcId",
            value=self.vpc.vpc_id,
            description=f"VPC ID for {self.deployment_region}",
            export_name=f"{project_name}-vpc-id-{self.deployment_region}",
        )

        # Export public subnet IDs for ALB
        public_subnet_ids = [subnet.subnet_id for subnet in self.vpc.public_subnets]
        CfnOutput(
            self,
            "PublicSubnetIds",
            value=Fn.join(",", public_subnet_ids),
            description=f"Public subnet IDs for ALB in {self.deployment_region}",
            export_name=f"{project_name}-public-subnets-{self.deployment_region}",
        )

        # Note: the ALB is created by the AWS Load Balancer Controller from the
        # gco-system/gco-gateway Gateway API resources; the GA registration
        # Lambda registers its ARN with Global Accelerator

    def get_cluster(self) -> eks.Cluster:
        """Get the EKS cluster"""
        return self.cluster

    def get_vpc(self) -> ec2.Vpc:
        """Get the VPC"""
        return self.vpc
