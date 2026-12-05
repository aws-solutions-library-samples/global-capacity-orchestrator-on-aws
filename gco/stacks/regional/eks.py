"""The regional EKS Auto Mode cluster.

The control plane gets the private subnets outside the Availability Zones EKS
does not support, and the cluster its OIDC provider, the developer access
entries ``eks_cluster.developer_access`` grants, the AWS-managed EKS
Capabilities (ACK, kro) ``eks_capabilities`` enables, and the cdk.json
``cloudwatch_logs`` retention on its control-plane log group. ``_create_eks_cluster``
then creates, in this order, the EKS add-ons (``eks_addons.py``), the
service-account roles (``service_roles.py``) and the kubectl-applier Lambda
(``manifests.py``).
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any, ClassVar, cast

import aws_cdk.aws_eks_v2 as eks
from aws_cdk import Acknowledgment, Annotations, CfnOutput, RemovalPolicy, Validations
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_eks as eks_l1  # L1 constructs (CfnPodIdentityAssociation)
from aws_cdk import aws_iam as iam
from aws_cdk import aws_kms as kms

from gco.eks_capabilities_config import CAPABILITY_TYPE_API_NAMES, enabled_capability_types
from gco.stacks.constants import EKS_UNSUPPORTED_AZ_IDS
from gco.stacks.log_retention import (
    cloudwatch_logs_retention_days,
    eks_control_plane_log_group_name,
    log_retention_resource,
    retain_log_group,
)
from gco.stacks.regional.base import RegionalStackBase


class EksClusterMixin(RegionalStackBase):
    """The EKS cluster, its OIDC provider, developer access entries and EKS Capabilities."""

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

            from gco.aws_client_config import synth_availability_zone_lookup_config

            ec2_client = boto3.client(
                "ec2",
                region_name=self.deployment_region,
                config=synth_availability_zone_lookup_config(),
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

        # aws-cdk-lib 2.278's bundled CloudFormation resource spec marks
        # AWS::EKS::Cluster EncryptionConfig[].Resources as deprecated, and its
        # built-in "CloudFormation Validate" pack reports that as W9009. The
        # Cluster construct writes Resources: ["secrets"] itself for
        # secrets_encryption_key, and EKS cannot turn a cluster's secrets
        # encryption off once it is on, so a running deployment's template keeps
        # the property. CDK suppresses an acknowledged finding only on the
        # construct the acknowledgment is made on and below it (aws-cdk-lib
        # 2.278 core/lib/private/synthesis-validation.js, findClosestAck,
        # walks the violating resource's construct path up to the root), so
        # this is made on the AWS::EKS::Cluster resource itself: a W9009 on any
        # other resource of the cluster construct (its security groups, node
        # pool role and kubectl barrier parameter) is still reported. The five
        # cdk-nag packs are unaffected.
        Validations.of(cast(eks.CfnCluster, self.cluster.node.default_child)).acknowledge(
            Acknowledgment(
                id="CloudFormation-Validate::W9009",
                reason=(
                    "The EKS Cluster construct writes EncryptionConfig Resources "
                    "['secrets'] for secrets_encryption_key, and a cluster's secrets "
                    "encryption cannot be removed once enabled."
                ),
            )
        )
        # EKS writes the five control-plane log types to a group it creates
        # itself with no retention. Creating that group first, with the
        # cdk.json cloudwatch_logs retention, makes EKS write into it; the
        # cluster depends on it, so CloudFormation deletes the group only
        # after the cluster. On a deployment whose group exists, the
        # LogRetention sets the retention on it.
        control_plane_logs = retain_log_group(
            self,
            "EksControlPlaneLogRetention",
            log_group_name=eks_control_plane_log_group_name(cluster_config.cluster_name),
            retention_days=cloudwatch_logs_retention_days(self),
        )
        cast(eks.CfnCluster, self.cluster.node.default_child).add_resource_dependency(
            log_retention_resource(control_plane_logs)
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
