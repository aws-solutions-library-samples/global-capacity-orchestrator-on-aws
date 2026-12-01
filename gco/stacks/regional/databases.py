"""The optional data services of the regional stack.

An ElastiCache Serverless Valkey cache (``valkey``) and an Aurora Serverless
v2 PostgreSQL cluster with pgvector (``aurora_pgvector``), both in the VPC's
private subnets.
"""

from __future__ import annotations

from typing import cast

from aws_cdk import Acknowledgment, CfnOutput, CfnTag, Duration, RemovalPolicy, Validations
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_logs as logs
from aws_cdk import aws_secretsmanager as secretsmanager
from aws_cdk import aws_ssm as ssm

from gco.stacks.constants import AURORA_POSTGRES_VERSION, VALKEY_MAJOR_ENGINE_VERSION
from gco.stacks.regional.base import RegionalStackBase


class DatabasesMixin(RegionalStackBase):
    """The optional Valkey cache and Aurora PostgreSQL cluster."""

    def _create_valkey_cache(self) -> None:
        """Create an ElastiCache Serverless Valkey cache for K/V caching.

        Provides a low-latency key-value store that inference endpoints and
        jobs can use for prompt caching, session state, feature stores, or
        any shared state across pods.  Valkey Serverless auto-scales and
        requires no node management.

        The cache is placed in the VPC private subnets. Its security group
        admits the Valkey port (6379) from the VPC CIDR rather than from the
        cluster security group; pods take VPC addresses, so every pod can
        reach it.
        """
        valkey_config = self.config.get_valkey_config()
        if not valkey_config.get("enabled", False):
            return

        from aws_cdk import aws_elasticache as elasticache

        # Security group for Valkey: 6379 from the VPC CIDR (pods have VPC
        # addresses), no egress.
        valkey_sg = ec2.SecurityGroup(
            self,
            "ValkeySG",
            vpc=self.vpc,
            description="Security group for Valkey Serverless cache",
            allow_all_outbound=False,
        )
        valkey_sg.add_ingress_rule(
            ec2.Peer.ipv4(self.vpc.vpc_cidr_block),
            ec2.Port.tcp(6379),
            "Allow Valkey access from VPC",
        )

        # The Valkey SG ingress allows 6379 from the VPC CIDR (an ``Fn::GetAtt``
        # token cdk-nag can't resolve), so the SG-ingress rules throw. Scope the
        # acknowledgment to the Valkey SG construct itself.
        from gco.stacks.nag_suppressions import acknowledge_security_group_cidr_findings

        acknowledge_security_group_cidr_findings(
            valkey_sg,
            reason=(
                "The Valkey Serverless cache security group allows the Valkey "
                "port (6379) from the VPC CIDR only, referenced via an "
                "``Fn::GetAtt`` token that cdk-nag cannot resolve at synth "
                "time. Ingress is restricted to intra-VPC traffic from the "
                "job pods that use the cache."
            ),
        )

        # ElastiCache Serverless accepts only 2-3 subnets ("Serverless Cache
        # should have total subnetIds between 2 and 3" — caught live by the
        # example-job validation run ex241-2913b044 in us-east-1, where the
        # VPC's span-every-AZ layout yields six private subnets). CDK orders
        # ``vpc.private_subnets`` deterministically by AZ, so taking the
        # first three keeps the selection stable across deploys; the cache
        # is reachable from every subnet regardless (routing, not placement).
        private_subnet_ids = [s.subnet_id for s in self.vpc.private_subnets[:3]]

        self.valkey_cache = elasticache.CfnServerlessCache(
            self,
            "ValkeyCache",
            engine="valkey",
            serverless_cache_name=f"{self.config.get_project_name()}-{self.deployment_region}",
            description=f"GCO K/V cache for {self.deployment_region}",
            major_engine_version=VALKEY_MAJOR_ENGINE_VERSION,
            security_group_ids=[valkey_sg.security_group_id],
            subnet_ids=private_subnet_ids,
            cache_usage_limits=elasticache.CfnServerlessCache.CacheUsageLimitsProperty(
                data_storage=elasticache.CfnServerlessCache.DataStorageProperty(
                    maximum=valkey_config.get("max_data_storage_gb", 5),
                    minimum=1,
                    unit="GB",
                ),
                ecpu_per_second=elasticache.CfnServerlessCache.ECPUPerSecondProperty(
                    maximum=valkey_config.get("max_ecpu_per_second", 5000),
                    minimum=1000,
                ),
            ),
            snapshot_retention_limit=valkey_config.get("snapshot_retention_limit", 1),
            tags=[
                CfnTag(key="Project", value=self._project_tag()),
                CfnTag(key="gco:project", value=self.config.get_project_name()),
                CfnTag(key="Region", value=self.deployment_region),
            ],
        )

        CfnOutput(
            self,
            "ValkeyEndpoint",
            value=self.valkey_cache.attr_endpoint_address,
            description="Valkey Serverless cache endpoint",
        )
        CfnOutput(
            self,
            "ValkeyPort",
            value=self.valkey_cache.attr_endpoint_port,
            description="Valkey Serverless cache port",
        )

        # Store endpoint in SSM for discovery by pods
        ssm.StringParameter(
            self,
            "ValkeyEndpointParam",
            parameter_name=f"/{self.config.get_project_name()}/valkey-endpoint-{self.deployment_region}",
            string_value=self.valkey_cache.attr_endpoint_address,
            description=f"Valkey endpoint for {self.deployment_region}",
        )

    def _create_aurora_pgvector(self) -> None:
        """Create an Aurora Serverless v2 PostgreSQL cluster with pgvector.

        Provides a fully managed vector database that inference endpoints and
        jobs can use for RAG (retrieval-augmented generation), semantic search,
        embedding storage, and similarity queries. Aurora Serverless v2
        auto-scales capacity and requires no instance management.

        The cluster is placed in the VPC private subnets and accessible from
        any pod via the cluster security group. Credentials are stored in
        Secrets Manager and the endpoint is published to SSM + a K8s ConfigMap
        for automatic discovery.

        See: https://aws.amazon.com/blogs/database/accelerate-generative-ai-workloads-on-amazon-aurora-with-optimized-reads-and-pgvector/
        """
        aurora_config = self.config.get_aurora_pgvector_config()
        if not aurora_config.get("enabled", False):
            return

        from aws_cdk import aws_rds as rds

        project_name = self.config.get_project_name()

        # Security group for Aurora (allow PostgreSQL access from EKS cluster only)
        aurora_sg = ec2.SecurityGroup(
            self,
            "AuroraPgvectorSG",
            vpc=self.vpc,
            description="Security group for Aurora Serverless v2 pgvector",
            allow_all_outbound=False,
        )
        aurora_sg.add_ingress_rule(
            self.cluster.cluster_security_group,
            ec2.Port.tcp(5432),
            "Allow PostgreSQL access from EKS cluster",
        )

        # Subnet group for Aurora (private subnets only)
        subnet_group = rds.SubnetGroup(
            self,
            "AuroraPgvectorSubnetGroup",
            description=f"Subnet group for GCO Aurora pgvector in {self.deployment_region}",
            vpc=self.vpc,
            vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS),
        )

        # RDS creates the exported postgresql log group itself, outside
        # CloudFormation, and never deletes it — live example-job validation
        # run ex241-edf33111-r2 found it as the only post-teardown residue.
        # Pre-creating the group under the exact name RDS uses
        # (/aws/rds/cluster/<cluster-identifier>/<export>) hands its whole
        # lifecycle to this stack; RDS then writes into the existing group.
        aurora_log_group = logs.LogGroup(
            self,
            "AuroraPgvectorPostgresqlLogs",
            log_group_name=(
                f"/aws/rds/cluster/{project_name}-pgvector-{self.deployment_region}/postgresql"
            ),
            retention=logs.RetentionDays.ONE_MONTH,
            removal_policy=RemovalPolicy.DESTROY,
        )

        # Aurora Serverless v2 cluster with PostgreSQL 16 + pgvector
        self.aurora_cluster = rds.DatabaseCluster(
            self,
            "AuroraPgvectorCluster",
            engine=rds.DatabaseClusterEngine.aurora_postgres(
                # ``of()`` rather than a ``VER_X_Y`` enum member: the pin in
                # constants.py is a plain version string so an Aurora minor
                # bump never has to wait for an aws-cdk-lib enum release.
                version=rds.AuroraPostgresEngineVersion.of(
                    AURORA_POSTGRES_VERSION,
                    AURORA_POSTGRES_VERSION.split(".", 1)[0],
                ),
            ),
            serverless_v2_min_capacity=aurora_config.get("min_acu", 0),
            serverless_v2_max_capacity=aurora_config.get("max_acu", 16),
            writer=rds.ClusterInstance.serverless_v2(
                "Writer",
                auto_minor_version_upgrade=True,
            ),
            readers=[
                rds.ClusterInstance.serverless_v2(
                    "Reader",
                    auto_minor_version_upgrade=True,
                    scale_with_writer=True,
                ),
            ],
            vpc=self.vpc,
            vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS),
            subnet_group=subnet_group,
            security_groups=[aurora_sg],
            default_database_name="gco_vectors",
            backup=rds.BackupProps(
                retention=Duration.days(aurora_config.get("backup_retention_days", 7)),
            ),
            deletion_protection=aurora_config.get("deletion_protection", False),
            removal_policy=RemovalPolicy.DESTROY,
            storage_encrypted=True,
            iam_authentication=True,
            cloudwatch_logs_exports=["postgresql"],
            monitoring_interval=Duration.seconds(60),
            cluster_identifier=f"{project_name}-pgvector-{self.deployment_region}",
        )
        self.aurora_secret = cast(secretsmanager.ISecret, self.aurora_cluster.secret)
        # The group must exist before the cluster starts exporting, and must
        # outlive it on delete (reverse order) so late writes cannot recreate
        # an unowned group.
        self.aurora_cluster.node.add_dependency(aurora_log_group)

        # aws-cdk-lib >= 2.262 ships a built-in "CloudFormation Validate"
        # pack whose W9008 wants StorageEncrypted on every CfnDBInstance. The
        # cluster above sets storage_encrypted=True, and Aurora cluster
        # members inherit the cluster's storage encryption — the
        # instance-level property is not applicable to Aurora members, so the
        # finding cannot be satisfied at the instance. ``Validations.acknowledge``
        # is the API that feeds the validation report's suppression pass
        # (``Annotations.acknowledge_warning`` only silences the console
        # annotation). CDK suppresses an acknowledged finding only on the
        # construct the acknowledgment is made on and below it (aws-cdk-lib
        # 2.278 core/lib/private/synthesis-validation.js, findClosestAck,
        # walks the violating resource's construct path up to the root), so
        # this covers the Aurora cluster's own member instances, and a W9008
        # on any other DBInstance is still reported. The five cdk-nag packs'
        # RDS storage-encryption rules are scoped the same way.
        Validations.of(self.aurora_cluster).acknowledge(
            Acknowledgment(
                id="CloudFormation-Validate::W9008",
                reason=(
                    "Aurora cluster members inherit the cluster's "
                    "storage_encrypted=True; StorageEncrypted is not applicable "
                    "on Aurora member DBInstances."
                ),
            )
        )

        # E9006 checks EngineVersion against the enum embedded in the CDK's
        # bundled CloudFormation resource spec, which lags new Aurora minor
        # releases (at 17.10's release the spec listed 17.9 and even 18.3,
        # but not 17.10). The pin in constants.py is validated against the
        # authoritative source instead: the monthly dependency scan compares
        # it with live ``rds describe-db-engine-versions`` output, and the
        # live release validation deploys it for real. Like W9008 above, the
        # acknowledgment covers this cluster's subtree only; the compensating
        # controls are those live checks, which a stale spec enum cannot see.
        Validations.of(self.aurora_cluster).acknowledge(
            Acknowledgment(
                id="CloudFormation-Validate::E9006",
                reason=(
                    "EngineVersion is validated against live RDS (monthly "
                    "dependency scan + live release validation); the CDK's "
                    "embedded CloudFormation spec enum lags new Aurora minors."
                ),
            )
        )

        # Construct-level cdk-nag suppressions for Aurora pgvector
        from gco.stacks.nag_suppressions import NagSuppression, acknowledge_nag_findings

        acknowledge_nag_findings(
            self.aurora_cluster,
            [
                NagSuppression(
                    id="AwsSolutions-RDS10",
                    reason=(
                        "Deletion protection is intentionally disabled for dev/test deployments. "
                        "Production deployments should set aurora_pgvector.deletion_protection=true "
                        "in cdk.json."
                    ),
                ),
                NagSuppression(
                    id="AwsSolutions-SMG4",
                    reason=(
                        "Aurora manages credential rotation via the RDS integration with Secrets "
                        "Manager. Manual Secrets Manager rotation is not required. "
                        "See: https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/rds-secrets-manager.html"
                    ),
                ),
                NagSuppression(
                    id="HIPAA.Security-RDSInstanceDeletionProtectionEnabled",
                    reason=(
                        "Deletion protection is intentionally disabled for dev/test deployments. "
                        "Production deployments should set aurora_pgvector.deletion_protection=true "
                        "in cdk.json."
                    ),
                ),
                NagSuppression(
                    id="NIST.800.53.R5-RDSInstanceDeletionProtectionEnabled",
                    reason=(
                        "Deletion protection is intentionally disabled for dev/test deployments. "
                        "Production deployments should set aurora_pgvector.deletion_protection=true "
                        "in cdk.json."
                    ),
                ),
                NagSuppression(
                    id="PCI.DSS.321-SecretsManagerUsingKMSKey",
                    reason=(
                        "Aurora Serverless v2 credentials in Secrets Manager are encrypted with "
                        "AWS-managed keys by default. Customer-managed KMS can be enabled if "
                        "required for PCI compliance."
                    ),
                ),
            ],
        )

        # Outputs
        CfnOutput(
            self,
            "AuroraPgvectorEndpoint",
            value=self.aurora_cluster.cluster_endpoint.hostname,
            description="Aurora pgvector cluster writer endpoint",
        )
        CfnOutput(
            self,
            "AuroraPgvectorReaderEndpoint",
            value=self.aurora_cluster.cluster_read_endpoint.hostname,
            description="Aurora pgvector cluster reader endpoint",
        )
        CfnOutput(
            self,
            "AuroraPgvectorPort",
            value=str(self.aurora_cluster.cluster_endpoint.port),
            description="Aurora pgvector cluster port",
        )
        CfnOutput(
            self,
            "AuroraPgvectorSecretArn",
            value=self.aurora_secret.secret_arn,
            description="Aurora pgvector credentials secret ARN",
        )

        # Store endpoint in SSM for discovery by pods and external tools
        ssm.StringParameter(
            self,
            "AuroraPgvectorEndpointParam",
            parameter_name=f"/{project_name}/aurora-pgvector-endpoint-{self.deployment_region}",
            string_value=self.aurora_cluster.cluster_endpoint.hostname,
            description=f"Aurora pgvector endpoint for {self.deployment_region}",
        )

        # Grant the ServiceAccountRole read access to the Aurora secret
        # so pods can retrieve credentials via the ConfigMap + Secrets Manager.
        self.aurora_secret.grant_read(self.service_account_role)
