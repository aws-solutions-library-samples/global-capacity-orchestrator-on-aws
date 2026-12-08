"""The EKS add-ons of the regional cluster.

The Pod Identity Agent, Metrics Server, EFS CSI driver, CloudWatch
Observability and (with FSx for Lustre) FSx CSI driver add-ons, the IRSA roles
the last three run as, the custom resources that attach those roles, the
node tolerations and GPU node affinity the add-ons' DaemonSets schedule with,
and the cdk.json ``cloudwatch_logs`` retention on the Container Insights log
groups the CloudWatch Observability add-on writes.
"""

from __future__ import annotations

from typing import Any, ClassVar, cast

import aws_cdk.aws_eks_v2 as eks
from aws_cdk import CfnResource
from aws_cdk import aws_eks as eks_l1  # L1 constructs (CfnPodIdentityAssociation)
from aws_cdk import aws_fsx as fsx
from aws_cdk import aws_iam as iam
from aws_cdk import custom_resources as cr

from gco.keep_warm import KEEP_WARM_LABEL
from gco.local_zones import LOCAL_ZONE_LABEL
from gco.stacks.constants import (
    EKS_ADDON_CLOUDWATCH_OBSERVABILITY,
    EKS_ADDON_EFS_CSI_DRIVER,
    EKS_ADDON_FSX_CSI_DRIVER,
    EKS_ADDON_METRICS_SERVER,
    EKS_ADDON_POD_IDENTITY_AGENT,
)
from gco.stacks.log_retention import (
    CONTAINER_INSIGHTS_LOG_GROUP_SUFFIXES,
    cloudwatch_logs_retention_days,
    container_insights_log_group_name,
    log_retention_resource,
    retain_log_group,
)
from gco.stacks.regional.base import RegionalStackBase

#: Namespaces whose pods GCO instruments itself (the traced API services in
#: gco-system) or must never mutate (model pods in gco-inference).
#: Application Signals auto-monitor in the CloudWatch Observability add-on
#: injects ADOT auto-instrumentation into matching workloads by default; it
#: would double-instrument the services and rewrite model pods.
_APPLICATION_SIGNALS_EXCLUDED_NAMESPACES = ("gco-system", "gco-inference")


#: Every language the add-on's auto-monitor can instrument (its
#: ``manager.applicationSignals.autoMonitor.exclude`` keys).
_APPLICATION_SIGNALS_LANGUAGES = ("java", "python", "dotnet", "nodejs")


class EksAddonsMixin(RegionalStackBase):
    """The EKS add-ons, their IRSA roles and the role-attaching custom resources."""

    # ── Shared toleration config for EKS add-ons ──────────────────────────
    # All GCO nodepools apply taints (nvidia.com/gpu, aws.amazon.com/neuron,
    # vpc.amazonaws.com/efa, gco.aws/keep-warm on the keep-warm GPU pool, and
    # gco.aws/local-zone on the Local Zone pools of 48-nodepool-local-zones.yaml)
    # that prevent DaemonSet pods from scheduling. Every add-on component that
    # runs as a DaemonSet (storage drivers' node agents, metrics/log agents,
    # node exporters) must tolerate these taints so infrastructure works on
    # every node type.
    #
    # Deployment-shaped add-on components (metrics-server, the CSI
    # *controllers*) must NOT carry these tolerations: a toleration makes
    # EKS Auto Mode consider the tainted accelerator pools for them, and
    # during a deploy's pod surge it will happily launch GPU instances for
    # zero-GPU pods and then consolidation-flap them — live release
    # validation run sched241-350ffc7d caught exactly that (two g4dn.xlarge
    # NodeClaims requesting ``nvidia.com/gpu: "0"``, churned mid-install,
    # failing GPU DaemonSet convergence checks).
    _ADDON_NODE_TOLERATIONS: ClassVar[list[dict[str, str]]] = [
        {"key": "nvidia.com/gpu", "operator": "Exists", "effect": "NoSchedule"},
        {"key": "aws.amazon.com/neuron", "operator": "Exists", "effect": "NoSchedule"},
        {"key": "vpc.amazonaws.com/efa", "operator": "Exists", "effect": "NoSchedule"},
        {"key": KEEP_WARM_LABEL, "operator": "Exists", "effect": "NoSchedule"},
        {"key": LOCAL_ZONE_LABEL, "operator": "Exists", "effect": "NoSchedule"},
    ]

    # Where the CloudWatch add-on's DCGM exporter runs: every node with an
    # NVIDIA GPU. The add-on's own default is an instance-type allowlist frozen
    # at each add-on release, so a GPU family newer than the release (g7 on
    # v7.0.0) got no Container Insights GPU series at all, and KEDA's GPU
    # autoscaling, the CloudWatch GPU widgets and the capacity checks read
    # nothing there. EKS Auto Mode labels every NVIDIA node with its GPU
    # manufacturer whichever NodePool launched it; GCO's own DCGM exporter
    # (manifests/50-dcgm-exporter.yaml) selects on the same label.
    _NVIDIA_GPU_NODE_AFFINITY: ClassVar[dict[str, Any]] = {
        "nodeAffinity": {
            "requiredDuringSchedulingIgnoredDuringExecution": {
                "nodeSelectorTerms": [
                    {
                        "matchExpressions": [
                            {
                                "key": "eks.amazonaws.com/instance-gpu-manufacturer",
                                "operator": "In",
                                "values": ["nvidia"],
                            },
                            {
                                "key": "eks.amazonaws.com/compute-type",
                                "operator": "NotIn",
                                "values": ["fargate"],
                            },
                        ]
                    }
                ]
            }
        }
    }

    def _create_pod_identity_agent_addon(self) -> None:
        """Create EKS Pod Identity Agent add-on.

        On Auto Mode the DaemonSet schedules 0 pods (the agent is built into
        the node runtime), but the add-on registration is still required for
        the control-plane admission webhook that injects Pod Identity tokens.
        """
        eks.Addon(
            self,
            "PodIdentityAgentAddon",
            cluster=self.cluster,  # type: ignore[arg-type]
            addon_name="eks-pod-identity-agent",
            addon_version=EKS_ADDON_POD_IDENTITY_AGENT,
            preserve_on_delete=False,
            configuration_values={
                "tolerations": self._ADDON_NODE_TOLERATIONS,
            },
        )

    def _create_metrics_server_addon(self) -> None:
        """Create Metrics Server add-on for resource metrics.

        The Metrics Server collects resource metrics from kubelets and exposes
        them via the Kubernetes API server. This is required for:
        - Horizontal Pod Autoscaler (HPA)
        - Vertical Pod Autoscaler (VPA)
        - kubectl top commands
        - Resource monitoring dashboards

        Note: Metrics Server doesn't require an IRSA role as it only needs
        in-cluster permissions which are handled by its service account.
        """
        # Deployment-shaped: no accelerator tolerations on purpose (see
        # _ADDON_NODE_TOLERATIONS) — metrics-server runs fine on the default
        # CPU pool and a toleration invites Auto Mode to launch GPU nodes
        # for it during deploy pod surges.
        eks.Addon(
            self,
            "MetricsServerAddon",
            cluster=self.cluster,  # type: ignore[arg-type]
            addon_name="metrics-server",
            addon_version=EKS_ADDON_METRICS_SERVER,
            preserve_on_delete=False,
        )

    def _create_efs_csi_driver_addon(self) -> None:
        """Create EFS CSI Driver add-on for shared storage support.

        The EFS CSI driver enables Kubernetes pods to mount EFS file systems
        as persistent volumes. This is required for the shared storage feature.

        We create a Pod Identity role for the EFS CSI driver and update the add-on
        to use it via a custom resource after the add-on is created.
        """
        # Create IAM role for EFS CSI Driver using IRSA + Pod Identity
        self.efs_csi_role = RegionalStackBase._create_irsa_role(
            self,
            "EfsCsiDriverRole",
            oidc_provider_arn=self.oidc_provider.open_id_connect_provider_arn,
            oidc_issuer_url=self.cluster.cluster_open_id_connect_issuer_url,
            service_account_names=["efs-csi-controller-sa"],
            namespaces=["kube-system"],
        )

        # Add EFS CSI driver permissions
        self.efs_csi_role.add_managed_policy(
            iam.ManagedPolicy.from_aws_managed_policy_name("service-role/AmazonEFSCSIDriverPolicy")
        )

        # Create EFS CSI Driver add-on
        efs_addon = eks.Addon(
            self,
            "EfsCsiDriverAddon",
            cluster=self.cluster,  # type: ignore[arg-type]
            addon_name="aws-efs-csi-driver",
            addon_version=EKS_ADDON_EFS_CSI_DRIVER,
            preserve_on_delete=False,
            configuration_values={
                # DaemonSet node agent must run on every node type; the
                # Deployment-shaped controller deliberately carries no
                # accelerator tolerations (see _ADDON_NODE_TOLERATIONS).
                "node": {
                    "tolerations": self._ADDON_NODE_TOLERATIONS,
                },
            },
        )

        # Append the PassRole statement for the EFS CSI role to the shared
        # AwsCustomResource execution role. See the role's creation in
        # _create_aws_custom_resource_role for the full rationale on why
        # we pre-create + attach up-front instead of letting CDK
        # auto-generate per-CR roles.
        self.aws_custom_resource_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["iam:PassRole"],
                resources=[self.efs_csi_role.role_arn],
            )
        )

        # Update the add-on to use the IRSA role via custom resource
        # This is needed because the eks v2 alpha Addon doesn't support service_account_role directly
        update_addon = cr.AwsCustomResource(
            self,
            "UpdateEfsCsiAddonRole",
            on_create=cr.AwsSdkCall(
                service="EKS",
                action="updateAddon",
                parameters={
                    "clusterName": self.cluster.cluster_name,
                    "addonName": "aws-efs-csi-driver",
                    "serviceAccountRoleArn": self.efs_csi_role.role_arn,
                },
                physical_resource_id=cr.PhysicalResourceId.of(
                    f"{self.cluster.cluster_name}-efs-csi-role-update"
                ),
            ),
            on_update=cr.AwsSdkCall(
                service="EKS",
                action="updateAddon",
                parameters={
                    "clusterName": self.cluster.cluster_name,
                    "addonName": "aws-efs-csi-driver",
                    "serviceAccountRoleArn": self.efs_csi_role.role_arn,
                },
            ),
            role=self.aws_custom_resource_role,
        )

        # Ensure the update happens after the add-on is created. We also
        # depend on the shared execution role so CloudFormation has fully
        # attached + replicated its inline policy before the Lambda fires.
        update_addon.node.add_dependency(efs_addon)
        update_addon.node.add_dependency(self.efs_csi_role)
        update_addon.node.add_dependency(self.aws_custom_resource_role)

        # Expose the update-addon resource so _apply_kubernetes_manifests can
        # make the kubectl Lambda wait for the IRSA annotation patch to land
        # before it tries to rollout-restart the efs-csi-controller. Without
        # this ordering, the restart could fire before EKS has re-attached
        # the role ARN, leaving the new pods just as credential-less as the
        # old ones and causing every EFS CreateAccessPoint to fail with a
        # 401 from IMDS.
        self._efs_csi_addon_role_update = update_addon

    def _create_cloudwatch_observability_addon(self) -> None:
        """Create CloudWatch Observability add-on for Container Insights.

        The CloudWatch Observability add-on enables Container Insights metrics
        for the EKS cluster, providing visibility into:
        - Cluster CPU and memory utilization
        - Node-level metrics
        - Pod and container metrics
        - Application logs (optional)

        These metrics are used by the monitoring dashboard to display
        cluster health and resource utilization.
        """

        # Create IAM role for CloudWatch agent using IRSA + Pod Identity
        self.cloudwatch_role = RegionalStackBase._create_irsa_role(
            self,
            "CloudWatchObservabilityRole",
            oidc_provider_arn=self.oidc_provider.open_id_connect_provider_arn,
            oidc_issuer_url=self.cluster.cluster_open_id_connect_issuer_url,
            service_account_names=["cloudwatch-agent"],
            namespaces=["amazon-cloudwatch"],
        )

        # Add CloudWatch agent permissions
        self.cloudwatch_role.add_managed_policy(
            iam.ManagedPolicy.from_aws_managed_policy_name("CloudWatchAgentServerPolicy")
        )
        self.cloudwatch_role.add_managed_policy(
            iam.ManagedPolicy.from_aws_managed_policy_name("AWSXrayWriteOnlyAccess")
        )

        # Create CloudWatch Observability add-on
        cw_addon = eks.Addon(
            self,
            "CloudWatchObservabilityAddon",
            cluster=self.cluster,  # type: ignore[arg-type]
            addon_name="amazon-cloudwatch-observability",
            addon_version=EKS_ADDON_CLOUDWATCH_OBSERVABILITY,
            preserve_on_delete=False,
            configuration_values={
                "tolerations": self._ADDON_NODE_TOLERATIONS,
                # Enable Container Insights with application log collection
                # Logs are sent to /aws/containerinsights/{cluster}/application
                "containerLogs": {
                    "enabled": True,
                },
                "dcgmExporter": {"affinity": self._NVIDIA_GPU_NODE_AFFINITY},
                # Application Signals auto-monitor injects ADOT
                # auto-instrumentation into matching workloads. The GCO API
                # services already export their own OpenTelemetry spans and
                # model pods must run exactly as rendered, so both GCO
                # namespaces are excluded for every supported language
                # (schema path verified against this add-on version).
                "manager": {
                    "applicationSignals": {
                        "autoMonitor": {
                            "exclude": {
                                language: {
                                    "namespaces": list(_APPLICATION_SIGNALS_EXCLUDED_NAMESPACES)
                                }
                                for language in _APPLICATION_SIGNALS_LANGUAGES
                            },
                        },
                    },
                },
            },
        )

        # Fluent Bit and the CloudWatch agent create the cluster's Container
        # Insights groups with no retention. Creating them first, with the
        # cdk.json cloudwatch_logs retention, makes the add-on write into
        # them; the add-on depends on them, so CloudFormation deletes them
        # only after the add-on.
        retention_days = cloudwatch_logs_retention_days(self)
        addon_resource = cast(CfnResource, cw_addon.node.default_child)
        for suffix in CONTAINER_INSIGHTS_LOG_GROUP_SUFFIXES:
            container_insights_logs = retain_log_group(
                self,
                f"ContainerInsights{suffix.capitalize()}LogRetention",
                log_group_name=container_insights_log_group_name(
                    self.cluster_config.cluster_name, suffix
                ),
                retention_days=retention_days,
            )
            addon_resource.add_resource_dependency(log_retention_resource(container_insights_logs))

        # Append the PassRole statement for the CloudWatch Observability
        # role to the shared AwsCustomResource execution role. See
        # _create_aws_custom_resource_role for the full rationale.
        self.aws_custom_resource_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["iam:PassRole"],
                resources=[self.cloudwatch_role.role_arn],
            )
        )

        # Update the add-on to use the IRSA role via custom resource
        update_cw_addon = cr.AwsCustomResource(
            self,
            "UpdateCloudWatchAddonRole",
            on_create=cr.AwsSdkCall(
                service="EKS",
                action="updateAddon",
                parameters={
                    "clusterName": self.cluster.cluster_name,
                    "addonName": "amazon-cloudwatch-observability",
                    "serviceAccountRoleArn": self.cloudwatch_role.role_arn,
                },
                physical_resource_id=cr.PhysicalResourceId.of(
                    f"{self.cluster.cluster_name}-cw-obs-role-update"
                ),
            ),
            on_update=cr.AwsSdkCall(
                service="EKS",
                action="updateAddon",
                parameters={
                    "clusterName": self.cluster.cluster_name,
                    "addonName": "amazon-cloudwatch-observability",
                    "serviceAccountRoleArn": self.cloudwatch_role.role_arn,
                },
            ),
            role=self.aws_custom_resource_role,
        )

        # Ensure the update happens after the add-on is created. Depend on
        # the shared execution role so CFN has fully attached + replicated
        # its inline policy before the Lambda fires. No CR→CR dependency
        # chain needed anymore — the race it was serializing against is
        # eliminated by pre-creating the role.
        update_cw_addon.node.add_dependency(cw_addon)
        update_cw_addon.node.add_dependency(self.cloudwatch_role)
        update_cw_addon.node.add_dependency(self.aws_custom_resource_role)

        # Expose the update-addon resource so _apply_kubernetes_manifests can
        # make the kubectl Lambda wait for the IRSA annotation patch to land
        # before it rollout-restarts the cloudwatch-agent DaemonSet. See the
        # EFS CSI equivalent for the full rationale — same race, same fix.
        self._cloudwatch_addon_role_update = update_cw_addon

    def _create_fsx_csi_driver_addon(self, file_system: fsx.CfnFileSystem) -> None:
        """Create FSx CSI Driver add-on for Kubernetes integration.

        The FSx CSI driver enables Kubernetes pods to mount FSx for Lustre
        file systems as persistent volumes; ``file_system`` is the one it mounts.
        """
        # Create IAM role for FSx CSI Driver using IRSA + Pod Identity
        self.fsx_csi_role = RegionalStackBase._create_irsa_role(
            self,
            "FsxCsiDriverRole",
            oidc_provider_arn=self.oidc_provider.open_id_connect_provider_arn,
            oidc_issuer_url=self.cluster.cluster_open_id_connect_issuer_url,
            service_account_names=["fsx-csi-controller-sa"],
            namespaces=["kube-system"],
        )

        # The PersistentVolumes in 21-storage-fsx.yaml provision this file
        # system statically, so the driver's controller never creates, resizes,
        # tags or deletes one (and fsx-sc carries none of the parameters dynamic
        # provisioning needs); the node plugin mounts with the Lustre client
        # and calls no AWS API. What is left is DescribeFileSystems on this file
        # system, which the controller's ValidateVolumeCapabilities calls. The
        # driver calls no FSx volume (OpenZFS/ONTAP) or EC2 API.
        self.fsx_csi_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["fsx:DescribeFileSystems"],
                resources=[
                    f"arn:{self.partition}:fsx:{self.deployment_region}:{self.account}:"
                    f"file-system/{file_system.ref}"
                ],
            )
        )

        # Create FSx CSI Driver add-on
        fsx_addon = eks.Addon(
            self,
            "FsxCsiDriverAddon",
            cluster=self.cluster,  # type: ignore[arg-type]
            addon_name="aws-fsx-csi-driver",
            addon_version=EKS_ADDON_FSX_CSI_DRIVER,
            preserve_on_delete=False,
            configuration_values={
                # DaemonSet node agent must run on every node type; the
                # Deployment-shaped controller deliberately carries no
                # accelerator tolerations (see _ADDON_NODE_TOLERATIONS).
                "node": {
                    "tolerations": self._ADDON_NODE_TOLERATIONS,
                },
            },
        )

        # Append the PassRole statement for the FSx CSI role to the shared
        # AwsCustomResource execution role. See
        # _create_aws_custom_resource_role for the full rationale.
        self.aws_custom_resource_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["iam:PassRole"],
                resources=[self.fsx_csi_role.role_arn],
            )
        )

        # Update the add-on to use the IRSA role
        update_fsx_addon = cr.AwsCustomResource(
            self,
            "UpdateFsxCsiAddonRole",
            on_create=cr.AwsSdkCall(
                service="EKS",
                action="updateAddon",
                parameters={
                    "clusterName": self.cluster.cluster_name,
                    "addonName": "aws-fsx-csi-driver",
                    "serviceAccountRoleArn": self.fsx_csi_role.role_arn,
                },
                physical_resource_id=cr.PhysicalResourceId.of(
                    f"{self.cluster.cluster_name}-fsx-csi-role-update"
                ),
            ),
            on_update=cr.AwsSdkCall(
                service="EKS",
                action="updateAddon",
                parameters={
                    "clusterName": self.cluster.cluster_name,
                    "addonName": "aws-fsx-csi-driver",
                    "serviceAccountRoleArn": self.fsx_csi_role.role_arn,
                },
            ),
            role=self.aws_custom_resource_role,
        )

        update_fsx_addon.node.add_dependency(fsx_addon)
        update_fsx_addon.node.add_dependency(self.fsx_csi_role)
        update_fsx_addon.node.add_dependency(self.aws_custom_resource_role)

        # Expose the update-addon resource so _apply_kubernetes_manifests can
        # make the kubectl Lambda wait for the IRSA annotation patch to land
        # before it rollout-restarts the fsx-csi-controller. See the EFS CSI
        # equivalent for the full rationale — same race, same fix, same
        # symptom (PVCs stuck Pending with "no EC2 IMDS role found").
        self._fsx_csi_addon_role_update = update_fsx_addon

        # Create Pod Identity Association for FSx CSI driver
        eks_l1.CfnPodIdentityAssociation(
            self,
            "PodIdentity-fsx-csi",
            cluster_name=self.cluster.cluster_name,
            namespace="kube-system",
            service_account="fsx-csi-controller-sa",
            role_arn=self.fsx_csi_role.role_arn,
        )
