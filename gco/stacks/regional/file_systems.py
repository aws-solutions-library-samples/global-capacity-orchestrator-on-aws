"""The shared file systems of the regional cluster: EFS, and FSx for Lustre when enabled."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from typing import Any

from aws_cdk import CfnOutput, CfnTag, RemovalPolicy
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_efs as efs
from aws_cdk import aws_fsx as fsx
from aws_cdk import aws_iam as iam

from gco.fsx_lustre_config import default_per_unit_storage_throughput
from gco.stacks.regional.base import RegionalStackBase


def data_repository_association_id(file_system_path: str) -> str:
    """The construct id, and so the logical ID, of the association of ``file_system_path``.

    A short hash of the (normalized) directory rather than the entry's place
    in ``data_repository_associations``, so reordering the list in cdk.json
    keeps every logical ID and CloudFormation replaces no association.
    """
    digest = hashlib.sha256(file_system_path.encode("utf-8")).hexdigest()[:10]
    return f"FsxDataRepositoryAssociation{digest}"


class FileSystemsMixin(RegionalStackBase):
    """EFS and the optional FSx for Lustre file system, with their security groups.

    The FSx file system also gets its data repository associations, the
    links from its directories to S3 that cdk.json lists.
    """

    def _create_efs(self) -> None:
        """Create EFS file system for shared storage across jobs.

        Creates an EFS file system with mount targets in each private subnet,
        allowing pods to share data and persist outputs. The EFS is configured
        with:
        - Encryption at rest
        - Automatic backups (disabled only for disposable live validation)
        - General Purpose performance mode (suitable for most workloads)
        - Bursting throughput mode

        Kubernetes resources (StorageClass, PV, PVC) are created via manifests.
        """
        project_name = self.config.get_project_name()

        # Create security group for EFS
        self.efs_security_group = ec2.SecurityGroup(
            self,
            "EfsSecurityGroup",
            vpc=self.vpc,
            description=f"Security group for {project_name} EFS in {self.deployment_region}",
            security_group_name=f"{project_name}-efs-sg-{self.deployment_region}",
            allow_all_outbound=False,  # EFS doesn't need outbound
        )

        # Allow NFS traffic from EKS cluster security group
        self.efs_security_group.add_ingress_rule(
            peer=self.cluster.cluster_security_group,
            connection=ec2.Port.tcp(2049),
            description="Allow NFS from EKS cluster",
        )

        # Create EFS file system
        self.efs_file_system = efs.FileSystem(
            self,
            "GCOEfs",
            vpc=self.vpc,
            file_system_name=f"{project_name}-efs-{self.deployment_region}",
            security_group=self.efs_security_group,
            vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS),
            encrypted=True,
            performance_mode=efs.PerformanceMode.GENERAL_PURPOSE,
            throughput_mode=efs.ThroughputMode.BURSTING,
            removal_policy=RemovalPolicy.DESTROY,  # For dev/test; use RETAIN for production
            enable_automatic_backups=not self.disable_efs_automatic_backups,
        )
        if self.disable_efs_automatic_backups:
            cfn_file_system = self.efs_file_system.node.default_child
            if not isinstance(cfn_file_system, efs.CfnFileSystem):
                raise TypeError("GCOEfs default child must be AWS::EFS::FileSystem")
            cfn_file_system.backup_policy = efs.CfnFileSystem.BackupPolicyProperty(
                status="DISABLED"
            )

        # Add file system policy to allow mounting without IAM authorization
        # This allows any client that can reach the mount target to mount the file system
        self.efs_file_system.add_to_resource_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                principals=[iam.AnyPrincipal()],
                actions=[
                    "elasticfilesystem:ClientMount",
                    "elasticfilesystem:ClientWrite",
                    "elasticfilesystem:ClientRootAccess",
                ],
                conditions={"Bool": {"elasticfilesystem:AccessedViaMountTarget": "true"}},
            )
        )

        # Create access point for the gco-jobs directory
        self.efs_access_point = self.efs_file_system.add_access_point(
            "JobsAccessPoint",
            path="/gco-jobs",
            create_acl=efs.Acl(owner_uid="1000", owner_gid="1000", permissions="755"),
            posix_user=efs.PosixUser(uid="1000", gid="1000"),
        )

        # Output EFS information
        CfnOutput(
            self,
            "EfsFileSystemId",
            value=self.efs_file_system.file_system_id,
            description="EFS File System ID for shared job storage",
        )

        CfnOutput(
            self,
            "EfsAccessPointId",
            value=self.efs_access_point.access_point_id,
            description="EFS Access Point ID for job outputs",
        )

    def _create_fsx_lustre(self) -> None:
        """Create FSx for Lustre file system for high-performance storage.

        FSx for Lustre provides high-performance parallel file system storage
        ideal for ML training workloads that require high throughput and low latency.

        This is optional and controlled by the fsx_lustre.enabled config setting.

        Supported deployment types:
        - SCRATCH_1: Temporary storage, no data replication
        - SCRATCH_2: Temporary storage with better burst performance
        - PERSISTENT_1: Persistent storage with data replication
        - PERSISTENT_2: Latest persistent storage with higher throughput
        """
        fsx_config = self.config.get_fsx_lustre_config(self.deployment_region)

        if not fsx_config.get("enabled", False):
            self.fsx_file_system = None
            return

        project_name = self.config.get_project_name()

        # Create security group for FSx
        self.fsx_security_group = ec2.SecurityGroup(
            self,
            "FsxSecurityGroup",
            vpc=self.vpc,
            description=f"Security group for {project_name} FSx Lustre in {self.deployment_region}",
            security_group_name=f"{project_name}-fsx-sg-{self.deployment_region}",
            allow_all_outbound=False,
        )

        # Allow Lustre traffic from EKS cluster security group
        # Lustre uses ports 988 (control) and 1021-1023 (data)
        self.fsx_security_group.add_ingress_rule(
            peer=self.cluster.cluster_security_group,
            connection=ec2.Port.tcp(988),
            description="Allow Lustre control traffic from EKS cluster",
        )
        self.fsx_security_group.add_ingress_rule(
            peer=self.cluster.cluster_security_group,
            connection=ec2.Port.tcp_range(1021, 1023),
            description="Allow Lustre data traffic from EKS cluster",
        )

        # Allow self-referencing traffic for FSx Lustre internal communication
        # FSx Lustre nodes need to communicate with each other on port 988
        self.fsx_security_group.add_ingress_rule(
            peer=self.fsx_security_group,
            connection=ec2.Port.tcp(988),
            description="Allow Lustre internal traffic on port 988",
        )
        self.fsx_security_group.add_ingress_rule(
            peer=self.fsx_security_group,
            connection=ec2.Port.tcp_range(1021, 1023),
            description="Allow Lustre internal traffic on ports 1021-1023",
        )

        # Get deployment type
        deployment_type = fsx_config.get("deployment_type", "SCRATCH_2")
        storage_capacity = fsx_config.get("storage_capacity_gib", 1200)

        # Build Lustre configuration based on deployment type
        lustre_config = {
            "deploymentType": deployment_type,
            "dataCompressionType": fsx_config.get("data_compression_type", "LZ4"),
        }

        # Add throughput for PERSISTENT types. The loader resolves it per type
        # (PERSISTENT_1 200, PERSISTENT_2 250); a config double without the
        # key gets the same per-type default, never PERSISTENT_1's 200 for
        # PERSISTENT_2, which FSx rejects.
        if deployment_type.startswith("PERSISTENT"):
            throughput = fsx_config.get("per_unit_storage_throughput")
            lustre_config["perUnitStorageThroughput"] = (
                throughput
                if throughput is not None
                else default_per_unit_storage_throughput(deployment_type)
            )

        # Add S3 import/export if configured
        import_path = fsx_config.get("import_path")
        export_path = fsx_config.get("export_path")

        if import_path:
            lustre_config["importPath"] = import_path
            lustre_config["autoImportPolicy"] = fsx_config.get(
                "auto_import_policy", "NEW_CHANGED_DELETED"
            )

        if export_path:
            lustre_config["exportPath"] = export_path

        # Get file system type version (default to 2.15 for kernel 6.x compatibility)
        # IMPORTANT: Lustre 2.10 is NOT compatible with kernel 6.x (AL2023, Bottlerocket 1.19+)
        # See: https://docs.aws.amazon.com/fsx/latest/LustreGuide/lustre-client-matrix.html
        file_system_type_version = fsx_config.get("file_system_type_version", "2.15")

        # Create FSx for Lustre file system
        self.fsx_file_system = fsx.CfnFileSystem(
            self,
            "GCOFsxLustre",
            file_system_type="LUSTRE",
            file_system_type_version=file_system_type_version,
            storage_capacity=storage_capacity,
            subnet_ids=[self.vpc.private_subnets[0].subnet_id],
            security_group_ids=[self.fsx_security_group.security_group_id],
            lustre_configuration=lustre_config,
            tags=[
                {"key": "Name", "value": f"{project_name}-fsx-{self.deployment_region}"},
                {"key": "Project", "value": self._project_tag()},
            ],
        )

        # Ensure FSx file system waits for security group ingress rules to be created
        # This prevents "security group does not permit Lustre LNET traffic" errors
        self.fsx_file_system.node.add_dependency(self.fsx_security_group)

        # Link the directories cdk.json lists to S3 (the only S3 link a
        # PERSISTENT_2 file system takes).
        self._create_fsx_data_repository_associations(
            self.fsx_file_system, fsx_config.get("data_repository_associations") or []
        )

        # Create FSx CSI Driver add-on for Kubernetes integration
        self._create_fsx_csi_driver_addon(self.fsx_file_system)

        # Output FSx information
        CfnOutput(
            self,
            "FsxFileSystemId",
            value=self.fsx_file_system.ref,
            description="FSx for Lustre File System ID",
        )

        CfnOutput(
            self,
            "FsxDnsName",
            value=self.fsx_file_system.attr_dns_name,
            description="FSx for Lustre DNS Name",
        )

        CfnOutput(
            self,
            "FsxMountName",
            value=self.fsx_file_system.attr_lustre_mount_name,
            description="FSx for Lustre Mount Name",
        )

    def _create_fsx_data_repository_associations(
        self, file_system: fsx.CfnFileSystem, associations: Sequence[Mapping[str, Any]]
    ) -> None:
        """One ``AWS::FSx::DataRepositoryAssociation`` per ``data_repository_associations`` entry.

        The entries come validated and normalized from the loader
        (``gco.fsx_data_repository_associations.resolve_data_repository_associations``). An
        empty event list leaves its policy out, which FSx reads as that
        automatic import or export being off, and an association with
        neither has no ``S3`` property. The tags mirror the file system's
        ``Project`` tag.
        See https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/aws-resource-fsx-datarepositoryassociation.html
        """
        for association in associations:
            auto_import = list(association["auto_import"])
            auto_export = list(association["auto_export"])
            s3 = fsx.CfnDataRepositoryAssociation.S3Property(
                auto_import_policy=(
                    fsx.CfnDataRepositoryAssociation.AutoImportPolicyProperty(events=auto_import)
                    if auto_import
                    else None
                ),
                auto_export_policy=(
                    fsx.CfnDataRepositoryAssociation.AutoExportPolicyProperty(events=auto_export)
                    if auto_export
                    else None
                ),
            )
            fsx.CfnDataRepositoryAssociation(
                self,
                data_repository_association_id(association["file_system_path"]),
                file_system_id=file_system.ref,
                file_system_path=association["file_system_path"],
                data_repository_path=association["data_repository_path"],
                batch_import_meta_data_on_create=association["batch_import_metadata_on_create"],
                imported_file_chunk_size=association["imported_file_chunk_size_mib"],
                s3=s3 if auto_import or auto_export else None,
                tags=[CfnTag(key="Project", value=self._project_tag())],
            )
