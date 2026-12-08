"""The base class of every part of the regional stack.

``GCORegionalStack`` (``gco/stacks/regional_stack.py``) is one mixin per
concern, each in a module of this package, on top of
:class:`RegionalStackBase`. The base holds what the parts share:

* the instance attributes one part sets and another reads, declared with their
  types and grouped under the method that sets them;
* the configuration readers (``_tracing_config``, ``_pcs_config``,
  ``_cost_monitoring_active`` and the rest), which several parts consult;
* ``_create_irsa_role``, which every service-account role is built with;
* under ``TYPE_CHECKING``, the methods one part calls on another, so that
  each mixin type-checks without the others.

Every part creates its constructs on ``self``, the stack, with the construct
ids they always had. A construct's path, and so its CloudFormation logical ID,
therefore does not depend on the module that defines it. Keep it that way: a
construct moved under a new parent gets a new logical ID, and CloudFormation
replaces the resource (see "CDK Logical IDs" in CONTRIBUTING.md).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import aws_cdk.aws_eks_v2 as eks
from aws_cdk import CfnJson, CustomResource, Fn, RemovalPolicy, Stack
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_ecr_assets as ecr_assets
from aws_cdk import aws_efs as efs
from aws_cdk import aws_fsx as fsx
from aws_cdk import aws_iam as iam
from aws_cdk import aws_kms as kms
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_secretsmanager as secretsmanager
from aws_cdk import aws_sqs as sqs
from aws_cdk import custom_resources as cr

from gco.argocd_config import validate_argocd_config
from gco.config.config_loader import (
    TRACING_CONTEXT_KEY,
    TRACING_OVERRIDES_CONTEXT_KEY,
    ConfigLoader,
    resolve_tracing_config,
)
from gco.eks_capabilities_config import normalize_eks_capabilities_config
from gco.gateway_health_check_config import (
    GATEWAY_HEALTH_CHECK_CONTEXT_KEY,
    validate_gateway_health_check_config,
)
from gco.hyperpod_config import hyperpod_enabled, validate_hyperpod_config
from gco.keep_warm import KEEP_WARM_CONTEXT_KEY, validate_keep_warm_config
from gco.local_zones import (
    LOCAL_ZONES_CONTEXT_KEY,
    local_zones_for_region,
    validate_local_zones_config,
)
from gco.pcs_config import validate_pcs_config
from gco.slurm_config import validate_slurm_config
from gco.stacks.constants import cost_report_ssm_parameter_prefix
from gco.stacks.pcs_cluster import PcsCluster

if TYPE_CHECKING:
    from aws_cdk import aws_elasticache as elasticache
    from aws_cdk import aws_rds as rds

    from gco.models.cluster_models import ClusterConfig
    from gco.stacks.regional.bucket_identities import PersistentBucketIdentity, SharedBucketIdentity


class RegionalStackBase(Stack):
    """The state, configuration readers and IRSA helper the regional stack's parts share."""

    # GCORegionalStack.__init__
    config: ConfigLoader
    deployment_region: str
    auth_secret_arn: str
    disable_efs_automatic_backups: bool
    provider_log_group_removal_policy: RemovalPolicy
    global_accelerator_enabled: bool
    cluster_config: ClusterConfig
    vpc: ec2.Vpc
    nat_gateway_provider: ec2.NatProvider
    vpc_gateway_endpoints: dict[str, ec2.GatewayVpcEndpoint]
    local_zone_subnets: dict[str, ec2.PrivateSubnet]
    backend_tls_certificate_arn: str
    cluster_shared_identity: SharedBucketIdentity
    persistent_bucket_identity: PersistentBucketIdentity | None
    helm_installer_provider_log_group: logs.LogGroup
    # _create_sqs_queue
    job_dlq: sqs.Queue
    job_queue: sqs.Queue
    # _create_container_images; the queue-processor and cost-monitor images
    # exist only while their features are on.
    health_monitor_image: ecr_assets.DockerImageAsset
    manifest_processor_image: ecr_assets.DockerImageAsset
    inference_proxy_image: ecr_assets.DockerImageAsset
    inference_monitor_image: ecr_assets.DockerImageAsset
    queue_processor_enabled: bool
    queue_processor_image: ecr_assets.DockerImageAsset
    cost_monitor_image: ecr_assets.DockerImageAsset
    # _create_aws_custom_resource_role
    aws_custom_resource_role: iam.Role
    # _create_eks_cluster and _eks_control_plane_subnets
    cluster: eks.Cluster
    oidc_provider: eks.OidcProviderNative
    eks_control_plane_subnets: list[ec2.ISubnet]
    # _create_efs_csi_driver_addon and _create_cloudwatch_observability_addon
    efs_csi_role: iam.Role
    cloudwatch_role: iam.Role
    # _create_service_account_role and the role methods it calls; the
    # cost-monitor role exists only with cost monitoring.
    service_account_role: iam.Role
    inference_monitor_role: iam.Role
    manifest_processor_role: iam.Role
    inference_proxy_role: iam.Role
    health_monitor_role: iam.Role
    cost_monitor_role: iam.Role
    aws_load_balancer_controller_role: iam.Role
    aws_load_balancer_controller_policy: iam.Policy
    keda_operator_role: iam.Role
    _pod_identity_associations: list[Any]
    # _grant_model_bucket_read_to_job_role, _create_mlflow_artifact_role and
    # _create_regional_shared_bucket
    model_bucket_arn: str
    mlflow_role: iam.Role
    regional_shared_bucket: s3.Bucket
    regional_shared_kms_key: kms.Key
    # _create_efs and _create_fsx_lustre
    efs_file_system: efs.FileSystem
    efs_security_group: ec2.SecurityGroup
    fsx_file_system: fsx.CfnFileSystem | None
    # _create_pcs
    pcs: PcsCluster | None
    # _create_valkey_cache and _create_aurora_pgvector, while each is enabled
    valkey_cache: elasticache.CfnServerlessCache
    aurora_cluster: rds.DatabaseCluster
    aurora_secret: secretsmanager.ISecret
    # _create_ga_registration_lambda
    endpoint_group_arn: str | None
    ga_registration_lambda: lambda_.Function
    # _create_helm_installer_lambda
    helm_installer_provider: cr.Provider
    # _create_kubectl_lambda and _apply_kubernetes_manifests
    kubectl_lambda: lambda_.Function
    kubectl_lambda_access_entry: eks.AccessEntry
    converge_trigger: CustomResource

    if TYPE_CHECKING:
        # Methods one part calls on another, by the module that defines them;
        # declared here so that each mixin type-checks without the others.

        # custom_resources.py
        def _grant_custom_resource_parameter_read(self, parameter_name: str) -> None:
            """Defined in ``custom_resources.py``."""

        # eks_addons.py
        def _create_pod_identity_agent_addon(self) -> None:
            """Defined in ``eks_addons.py``."""

        def _create_metrics_server_addon(self) -> None:
            """Defined in ``eks_addons.py``."""

        def _create_efs_csi_driver_addon(self) -> None:
            """Defined in ``eks_addons.py``."""

        def _create_cloudwatch_observability_addon(self) -> None:
            """Defined in ``eks_addons.py``."""

        def _create_fsx_csi_driver_addon(self, file_system: fsx.CfnFileSystem) -> None:
            """Defined in ``eks_addons.py``."""

        # service_roles.py
        def _create_service_account_role(self) -> None:
            """Defined in ``service_roles.py``."""

        # helm_values.py
        def _helm_chart_value_overrides_json(self) -> str:
            """Defined in ``helm_values.py``."""

        def _get_enabled_helm_charts(self) -> list[str]:
            """Defined in ``helm_values.py``."""

        # manifests.py
        def _create_kubectl_lambda(self) -> None:
            """Defined in ``manifests.py``."""

        # local_zones.py
        def _local_zone_manifest_replacements(self) -> dict[str, str]:
            """Defined in ``local_zones.py``."""

    @staticmethod
    def _create_irsa_role(
        scope: RegionalStackBase,
        id: str,
        oidc_provider_arn: str,
        oidc_issuer_url: str,
        service_account_names: list[str],
        namespaces: list[str],
        *,
        include_pod_identity: bool = True,
    ) -> iam.Role:
        """Create an OIDC IRSA role, optionally trusted by EKS Pod Identity.

        IRSA is the primary credential mechanism — it works reliably on EKS Auto
        Mode by projecting a service-account token that the AWS SDK exchanges for
        temporary credentials via the OIDC provider. General platform roles retain
        Pod Identity as a secondary path; controller roles can disable it to keep
        their trust policy bound to one exact Kubernetes service account.

        Uses CfnJson to defer OIDC condition key resolution to deploy time,
        because the issuer URL is a CloudFormation token that can't be used
        as a Python dict key at synth time.
        """
        # Strip https:// from issuer URL for the OIDC condition
        issuer = Fn.select(1, Fn.split("//", oidc_issuer_url))

        # Build OIDC conditions using CfnJson to defer token resolution
        # The issuer URL is a CFN token — can't be used as a dict key at synth time
        aud_key = Fn.join("", [issuer, ":aud"])
        sub_key = Fn.join("", [issuer, ":sub"])

        conditions_json = CfnJson(
            scope,
            f"{id}OidcConditions",
            value={
                aud_key: "sts.amazonaws.com",
                sub_key: [
                    f"system:serviceaccount:{ns}:{sa}"
                    for ns in namespaces
                    for sa in service_account_names
                ],
            },
        )

        role = iam.Role(
            scope,
            id,
            assumed_by=iam.FederatedPrincipal(
                federated=oidc_provider_arn,
                conditions={
                    "StringEquals": conditions_json,
                },
                assume_role_action="sts:AssumeRoleWithWebIdentity",
            ),
        )

        if include_pod_identity:
            # Secondary credential path for platform workloads. Dedicated
            # controllers such as LBC deliberately remain OIDC-only.
            assert role.assume_role_policy is not None
            role.assume_role_policy.add_statements(
                iam.PolicyStatement(
                    effect=iam.Effect.ALLOW,
                    principals=[iam.ServicePrincipal("pods.eks.amazonaws.com")],
                    actions=["sts:AssumeRole", "sts:TagSession"],
                )
            )
        return role

    def _eks_capabilities_config(self) -> dict[str, Any]:
        """The normalized ``eks_capabilities`` block, or the all-off defaults.

        Many stack tests build the regional stack with hand-rolled config
        doubles that predate this knob (or with ``MagicMock``), so the accessor
        is optional: a missing method or a non-dict result reads as "every
        capability off", which is also the shipped cdk.json default.
        """
        getter = getattr(self.config, "get_eks_capabilities_config", None)
        raw = getter() if callable(getter) else None
        if not isinstance(raw, dict):
            return normalize_eks_capabilities_config(None)
        return raw

    def _argocd_config(self) -> dict[str, Any]:
        """The validated ``helm.argocd`` block, or the all-default block.

        Same optional-accessor posture as :meth:`_eks_capabilities_config`:
        config doubles without ``get_argocd_config`` (or a ``MagicMock``
        returning a non-dict) read as the shipped default (Argo CD off, no
        GitOps hand-off).
        """
        getter = getattr(self.config, "get_argocd_config", None)
        raw = getter() if callable(getter) else None
        if not isinstance(raw, dict):
            return validate_argocd_config(None)
        return raw

    def _slurm_config(self) -> dict[str, Any]:
        """The validated ``helm.slurm`` block, or the all-default block.

        Same optional-accessor posture as :meth:`_argocd_config`: config
        doubles without ``get_slurm_config`` (or a ``MagicMock`` returning a
        non-dict) read as the shipped default (Slurm off; when forced on by a
        run-scoped override, the shipped partitions).
        """
        getter = getattr(self.config, "get_slurm_config", None)
        raw = getter() if callable(getter) else None
        if not isinstance(raw, dict):
            return validate_slurm_config(None)
        return raw

    def _slurm_fsx_enabled(self) -> bool:
        """Whether this region's cluster has the FSx for Lustre claim Slurm can mount."""
        getter = getattr(self.config, "get_fsx_lustre_config", None)
        fsx = getter(self.deployment_region) if callable(getter) else None
        return bool(fsx.get("enabled")) if isinstance(fsx, dict) else False

    def _pcs_config(self) -> dict[str, Any]:
        """The validated ``pcs`` block for this region, or the all-default block.

        Same optional-accessor posture as :meth:`_slurm_config`: config
        doubles without ``get_pcs_config`` (or a ``MagicMock`` returning a
        non-dict) read as the shipped default (PCS off). The loader applies
        this region's ``pcs_regions`` overlay and the run-scoped
        ``feature_enabled_overrides=pcs`` context.
        """
        getter = getattr(self.config, "get_pcs_config", None)
        raw = getter(self.deployment_region) if callable(getter) else None
        if not isinstance(raw, dict):
            return validate_pcs_config(None)
        return raw

    def _hyperpod_config(self) -> dict[str, Any]:
        """The validated ``hyperpod`` block for this region, or the all-default block.

        Same optional-accessor posture as :meth:`_pcs_config`: config doubles
        without ``get_hyperpod_config`` (or a ``MagicMock`` returning a
        non-dict) read as the shipped default (HyperPod off). The loader
        applies this region's ``hyperpod_regions`` overlay and the run-scoped
        ``feature_enabled_overrides=hyperpod`` context.
        """
        getter = getattr(self.config, "get_hyperpod_config", None)
        raw = getter(self.deployment_region) if callable(getter) else None
        if not isinstance(raw, dict):
            return validate_hyperpod_config(None)
        return raw

    def _hyperpod_active(self) -> bool:
        """Whether this region deploys a SageMaker HyperPod cluster."""
        return hyperpod_enabled(self._hyperpod_config())

    def _network_policy_enforcement(self) -> bool:
        """Whether ``eks_cluster.network_policy_enforcement`` keeps the policy controller on (default on)."""
        return bool(self.config.get_eks_cluster_config().get("network_policy_enforcement", True))

    def _project_tag(self) -> str:
        """The value of every explicit ``Project`` tag: cdk.json ``context.tags.Project``.

        app.py tags the whole app with ``context.tags``, and the cost reports
        filter on that ``Project`` value. The app-level tag overrides an L1
        resource's own ``Project`` tag, but not a tag the app's tagging never
        reaches: the PCS launch templates' tag specifications (the instances
        and volumes PCS launches) and the tags a construct adds itself. Those
        use this value too. ``project_name`` stands in when ``context.tags``
        sets no ``Project``.
        """
        value = self.config.get_tags().get("Project")
        return value if isinstance(value, str) else self.config.get_project_name()

    def _tracing_config(self) -> dict[str, Any]:
        """The validated ``tracing`` block (``enabled``, ``sample_ratio``, ...).

        Same optional-accessor posture as :meth:`_eks_capabilities_config`,
        except that a config double without ``get_tracing_config`` (or a
        ``MagicMock``) resolves this stack's own ``tracing`` /
        ``tracing_overrides`` context through the loader's resolver. An
        absent block yields the shipped defaults (tracing on), so stack tests
        exercise the default deployment's resources.
        """
        getter = getattr(self.config, "get_tracing_config", None)
        raw = getter() if callable(getter) else None
        if isinstance(raw, dict):
            return raw
        return resolve_tracing_config(
            self.node.try_get_context(TRACING_CONTEXT_KEY),
            self.node.try_get_context(TRACING_OVERRIDES_CONTEXT_KEY),
        )

    def _gateway_health_check_config(self) -> dict[str, int]:
        """The validated ``gateway_health_check`` block (ALB target-group probe).

        Same optional-accessor posture as :meth:`_tracing_config`: a config
        double without ``get_gateway_health_check_config`` (or a
        ``MagicMock``) resolves this stack's own ``gateway_health_check``
        context, so an absent block yields the shipped 15 / 5 / 2 / 2 probe.
        """
        getter = getattr(self.config, "get_gateway_health_check_config", None)
        raw = getter() if callable(getter) else None
        if isinstance(raw, dict):
            return raw
        return validate_gateway_health_check_config(
            self.node.try_get_context(GATEWAY_HEALTH_CHECK_CONTEXT_KEY)
        )

    def _gpu_keep_warm_config(self) -> dict[str, Any]:
        """The validated ``gpu_keep_warm`` block (the keep-warm pool's window).

        Same optional-accessor posture as :meth:`_gateway_health_check_config`:
        a config double without ``get_gpu_keep_warm_config`` resolves this
        stack's own context, so an absent block yields the 10-minute default.
        """
        getter = getattr(self.config, "get_gpu_keep_warm_config", None)
        raw = getter() if callable(getter) else None
        if isinstance(raw, dict):
            return raw
        return validate_keep_warm_config(self.node.try_get_context(KEEP_WARM_CONTEXT_KEY))

    def _local_zones(self) -> list[dict[str, str]]:
        """This Region's Local Zones (``{"zone", "cidr"}``) from cdk.json ``local_zones``.

        Same optional-accessor posture as :meth:`_gpu_keep_warm_config`: a
        config double without ``get_local_zones_config`` resolves this
        stack's own context, so an absent block means no Local Zone.
        """
        getter = getattr(self.config, "get_local_zones_config", None)
        raw = getter() if callable(getter) else None
        if not isinstance(raw, dict):
            raw = validate_local_zones_config(self.node.try_get_context(LOCAL_ZONES_CONTEXT_KEY))
        return local_zones_for_region(raw, self.deployment_region)

    def _transaction_search_active(self) -> bool:
        """Whether this region's stack manages CloudWatch Transaction Search."""
        tracing = self._tracing_config()
        return bool(tracing["enabled"]) and bool(tracing["enable_transaction_search"])

    def _cost_report_bucket_parameter_name(self) -> str:
        """SSM parameter (in the monitoring region) publishing the cost bucket name."""
        return f"{cost_report_ssm_parameter_prefix(self.config.get_project_name())}/name"

    def _cost_monitoring_active(self) -> bool:
        """Return whether the per-region cost monitoring pipeline deploys here.

        Delegates to ``ConfigLoader.get_cost_monitoring_enabled``, which is
        already the conjunction of the ``cost_monitoring`` toggle and its
        ``cluster_observability`` data-source dependency — disabling either
        switches OpenCost, the cost-monitor service, and the cost dashboard
        off together.
        """
        return self.config.get_cost_monitoring_enabled()

    def _mlflow_active(self) -> bool:
        """Return whether the MLflow tracking server deploys on this cluster.

        Delegates to ``ConfigLoader.get_mlflow_enabled`` — the conjunction of
        ``cluster_observability.mlflow.enabled`` and observability itself,
        so the chart, its IRSA role, the gated backend PVC, and the value
        overrides all switch together.
        """
        return self.config.get_mlflow_enabled()
