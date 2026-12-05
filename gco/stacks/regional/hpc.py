"""AWS PCS and SageMaker HyperPod in the regional stack.

The constructs are ``PcsCluster`` (``gco/stacks/pcs_cluster.py``) and
``HyperpodCluster`` (``gco/stacks/hyperpod_cluster.py``); this mixin creates
each one when its block (``pcs``, ``hyperpod``) enables it for the Region and
hands it the stack's network, cluster, roles and storage.
"""

from __future__ import annotations

from gco.hyperpod_config import hyperpod_enabled
from gco.pcs_config import pcs_enabled
from gco.stacks.hyperpod_cluster import HyperpodCluster
from gco.stacks.log_retention import cloudwatch_logs_retention_days
from gco.stacks.pcs_cluster import PcsCluster
from gco.stacks.regional.base import RegionalStackBase


class HpcMixin(RegionalStackBase):
    """The optional AWS PCS and SageMaker HyperPod clusters."""

    def _create_pcs(self) -> None:
        """Deploy the ``pcs`` block for this region (see :mod:`gco.stacks.pcs_cluster`).

        ``self.pcs`` is ``None`` when PCS is off; the manifest replacements
        then carry the always-emitted tokens as empty strings and the API
        pod answers ``backend=pcs`` with the enablement remedy.
        """
        config = self._pcs_config()
        if not pcs_enabled(config):
            self.pcs = None
            return
        self.pcs = PcsCluster(
            self,
            "Pcs",
            config=config,
            project_name=self.config.get_project_name(),
            project_tag=self._project_tag(),
            vpc=self.vpc,
            eks_cluster_security_group=self.cluster.cluster_security_group,
            api_role=self.manifest_processor_role,
            custom_resource_role=self.aws_custom_resource_role,
            efs_file_system=self.efs_file_system,
            efs_security_group=self.efs_security_group,
            fsx_file_system=self.fsx_file_system,
            fsx_security_group=getattr(self, "fsx_security_group", None),
            provider_log_group_removal_policy=self.provider_log_group_removal_policy,
        )

    def _create_hyperpod(self) -> None:
        """Deploy the ``hyperpod`` block for this region (see :mod:`gco.stacks.hyperpod_cluster`).

        ``self.hyperpod`` is ``None`` when HyperPod is off. The cluster is
        ordered after the convergence trigger so the base manifests (the
        ``aws-hyperpod`` namespace, the health-monitoring agent, the RBAC the
        service expects) are applying before the first node boots, and so
        stack deletion removes the cluster before the add-on layer unwinds.
        """
        config = self._hyperpod_config()
        if not hyperpod_enabled(config):
            self.hyperpod = None
            return
        self.hyperpod = HyperpodCluster(
            self,
            "Hyperpod",
            config=config,
            project_name=self.config.get_project_name(),
            project_tag=self._project_tag(),
            region=self.deployment_region,
            vpc=self.vpc,
            # The private subnets EKS accepted for the control plane, recorded by
            # _eks_control_plane_subnets() when the cluster was created.
            subnets=list(self.eks_control_plane_subnets),
            eks_cluster_name=self.cluster.cluster_name,
            eks_cluster_arn=self.cluster.cluster_arn,
            eks_cluster_security_group=self.cluster.cluster_security_group,
            kubernetes_version=self.cluster_config.kubernetes_version,
            network_policy_enforcement=self._network_policy_enforcement(),
            shared_bucket=self.regional_shared_bucket,
            shared_bucket_key=self.regional_shared_kms_key,
            custom_resource_role=self.aws_custom_resource_role,
            log_retention_days=cloudwatch_logs_retention_days(self),
        )
        self.hyperpod.cluster.node.add_dependency(self.converge_trigger)
        # The VPC CNI add-on and the kubectl-applier both write
        # kube-system/amazon-vpc-cni (the network policy switch) with the same
        # value. Converging after the add-on exists makes the applier's
        # rendering the final word on both keys the live validation reads.
        self.converge_trigger.node.add_dependency(self.hyperpod.addons["vpc-cni"])
